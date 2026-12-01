"""HTTP API: native /v1/humanize, OpenAI-compatible /v1/chat/completions, voices, analysis, playground."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from typing import Any, AsyncIterator
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from . import __version__
from . import config as cfgmod
from .backends import BackendError, make_backend
from .pipeline import LEVELS, REGISTERS, Options, Pipeline
from .voices import VoiceStore

log = logging.getLogger("humanwrite.server")
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
MODEL_LEVELS = {"humanwrite": "standard", "humanwrite-light": "light", "humanwrite-deep": "deep"}
KEEPALIVE_S = 10


# ============================================================================ request models


class HumanizeRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    text: str = Field(..., description="Text to rewrite.")
    level: str = Field("standard", description="light | standard | deep")
    register_: str = Field("auto", alias="register",
                           description="auto | casual | professional | academic | technical | creative | reference")
    voice_id: str | None = Field(None, description="Write in a saved voice (see /v1/voices).")
    formatting: str = Field("auto", description="auto | preserve (keep headings/lists) | prose")
    context: str = Field("", description="Optional: audience, purpose, or where the text will appear.")
    stream: bool = Field(False, description="Server-sent events: stage, delta, done.")
    report: bool = Field(True, description="Include the analysis report.")


class AnalyzeRequest(BaseModel):
    text: str
    deep: bool = Field(False, description="Also run the model-based audit (slower).")


class VoiceRequest(BaseModel):
    name: str
    samples: list[str] = Field(..., description="Writing samples by one person; 500+ words in total works best.")
    notes: str = ""


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")
    role: str
    content: Any = None


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")  # accepts (and ignores) temperature, top_p, max_tokens, ...
    model: str = "humanwrite"
    messages: list[ChatMessage]
    stream: bool = False
    humanwrite: dict | None = Field(None, description="{level, register, voice_id, formatting, context, report}")


def _content_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # OpenAI content parts
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") in ("text", "input_text"))
    return str(content)


# ============================================================================ app


def create_app(settings: cfgmod.Settings | None = None) -> FastAPI:
    settings = settings or cfgmod.load()
    app = FastAPI(title="HumanWrite API", version=__version__,
                  description="A writer agent that returns natural, human-sounding text. "
                              "Native endpoint: /v1/humanize. OpenAI-compatible: /v1/chat/completions.")
    state: dict[str, Any] = {"settings": settings, "pipeline": None, "error": None}
    voices = VoiceStore(os.path.join(cfgmod.DATA_DIR, "voices"))
    try:
        backend = make_backend(settings)
        state["pipeline"] = Pipeline(settings, backend, voices)
        state["backend"] = backend.describe()
    except BackendError as e:
        state["error"] = str(e)
        log.error("backend unavailable: %s", e)

    def pipeline() -> Pipeline:
        if state["pipeline"] is None:
            raise HTTPException(503, state["error"] or "backend unavailable")
        return state["pipeline"]

    def auth(request: Request):
        keys = settings.api_keys
        h = request.headers.get("authorization", "")
        key = h[7:].strip() if h.lower().startswith("bearer ") else request.headers.get("x-api-key", "").strip()
        if key and key in keys:
            return
        # the bundled playground: a same-origin browser request on this machine
        host = request.client.host if request.client else ""
        loopback = host in ("127.0.0.1", "::1", "localhost")
        origin = request.headers.get("origin")
        same_origin = (origin and urlparse(origin).netloc == request.headers.get("host")) or \
            (not origin and request.headers.get("sec-fetch-site") == "same-origin")
        if loopback and (same_origin or not keys):
            return
        raise HTTPException(401, "missing or invalid API key (Authorization: Bearer <key>)")

    # ---------------------------------------------------------------- errors in OpenAI shape
    @app.exception_handler(HTTPException)
    async def http_error(_req, exc: HTTPException):
        kind = {400: "invalid_request_error", 401: "authentication_error", 404: "not_found_error",
                429: "rate_limit_error"}.get(exc.status_code, "api_error")
        return JSONResponse({"error": {"message": str(exc.detail), "type": kind, "code": exc.status_code}},
                            status_code=exc.status_code)

    def fail(e: Exception):
        if isinstance(e, BackendError):
            raise HTTPException(e.status, str(e))
        if isinstance(e, KeyError):
            raise HTTPException(404, f"not found: {e}")
        if isinstance(e, ValueError):
            raise HTTPException(400, str(e))
        log.exception("request failed")
        raise HTTPException(500, f"{type(e).__name__}: {e}")

    # ---------------------------------------------------------------- pages / meta
    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(os.path.join(STATIC, "index.html"), headers={"Cache-Control": "no-store"})

    @app.get("/health")
    async def health():
        ok = state["pipeline"] is not None
        return {"status": "ok" if ok else "error", "version": __version__, "error": state["error"],
                **(state.get("backend") or {}), "levels": LEVELS, "registers": REGISTERS,
                "stages": {k: vars(v) for k, v in settings.stages.items()}}

    @app.get("/v1/models", dependencies=[Depends(auth)])
    async def models():
        return {"object": "list", "data": [
            {"id": m, "object": "model", "created": 0, "owned_by": "humanwrite", "level": lvl}
            for m, lvl in MODEL_LEVELS.items()]}

    # ---------------------------------------------------------------- humanize
    @app.post("/v1/humanize", dependencies=[Depends(auth)])
    async def humanize(req: HumanizeRequest):
        opts = Options(level=req.level, register=req.register_, voice_id=req.voice_id,
                       formatting=req.formatting, context=req.context)
        p = pipeline()
        if req.stream:
            async def events():
                async for ev in _with_keepalive(p.humanize_stream(req.text, opts)):
                    if ev is None:
                        yield ": keepalive\n\n"
                    elif isinstance(ev, Exception):
                        yield _sse({"type": "error", "message": str(ev),
                                    "status": getattr(ev, "status", 500)}, event="error")
                    else:
                        if ev["type"] == "done" and not req.report:
                            ev.pop("report", None)
                        yield _sse(ev, event=ev["type"])
            return StreamingResponse(events(), media_type="text/event-stream", headers=_sse_headers())
        try:
            res = await p.humanize(req.text, opts)
        except Exception as e:  # noqa: BLE001
            fail(e)
        return {"text": res["text"], **({"report": res["report"]} if req.report else {})}

    @app.post("/v1/analyze", dependencies=[Depends(auth)])
    async def analyze(req: AnalyzeRequest):
        try:
            return await pipeline().analyze(req.text, deep=req.deep)
        except Exception as e:  # noqa: BLE001
            fail(e)

    # ---------------------------------------------------------------- voices
    @app.get("/v1/voices", dependencies=[Depends(auth)])
    async def list_voices():
        return {"data": voices.list()}

    @app.post("/v1/voices", dependencies=[Depends(auth)])
    async def create_voice(req: VoiceRequest):
        try:
            return await pipeline().create_voice(req.name, req.samples, req.notes)
        except Exception as e:  # noqa: BLE001
            fail(e)

    @app.get("/v1/voices/{vid}", dependencies=[Depends(auth)])
    async def get_voice(vid: str):
        try:
            v = voices.get(vid)
        except KeyError:
            raise HTTPException(404, "voice not found")
        v.pop("samples", None)
        return v

    @app.delete("/v1/voices/{vid}", dependencies=[Depends(auth)])
    async def delete_voice(vid: str):
        try:
            voices.delete(vid)
        except (KeyError, OSError):
            raise HTTPException(404, "voice not found")
        return {"deleted": vid}

    # ---------------------------------------------------------------- OpenAI-compatible chat
    @app.post("/v1/chat/completions", dependencies=[Depends(auth)])
    async def chat_completions(req: ChatRequest):
        hw = req.humanwrite or {}
        level = hw.get("level") or MODEL_LEVELS.get(req.model, "standard")
        opts = Options(level=level, register=hw.get("register", "auto"), voice_id=hw.get("voice_id"),
                       formatting=hw.get("formatting", "auto"), context=hw.get("context", ""))
        want_report = hw.get("report", True)
        messages = [{"role": m.role, "content": _content_text(m.content)} for m in req.messages]
        p = pipeline()
        cid, created = f"chatcmpl-{uuid.uuid4().hex[:24]}", int(time.time())

        def chunk(delta: dict, finish=None, extra=None) -> str:
            body = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": req.model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            if extra:
                body.update(extra)
            return _sse(body)

        if req.stream:
            async def events():
                yield chunk({"role": "assistant"})
                async for ev in _with_keepalive(p.chat_stream(messages, opts)):
                    if ev is None:
                        yield ": keepalive\n\n"
                    elif isinstance(ev, Exception):
                        yield _sse({"error": {"message": str(ev), "type": "api_error",
                                              "code": getattr(ev, "status", 500)}})
                        break
                    elif ev["type"] == "stage":
                        yield f": stage {ev['stage']}\n\n"
                    elif ev["type"] == "delta":
                        yield chunk({"content": ev["text"]})
                    elif ev["type"] == "done":
                        yield chunk({}, "stop", {"humanwrite": ev["report"]} if want_report else None)
                yield "data: [DONE]\n\n"
            return StreamingResponse(events(), media_type="text/event-stream", headers=_sse_headers())

        try:
            res = await p.chat(messages, opts)
        except Exception as e:  # noqa: BLE001
            fail(e)
        stages = res["report"]["stages"]
        usage = {"prompt_tokens": sum(s["input_tokens"] for s in stages),
                 "completion_tokens": sum(s["output_tokens"] for s in stages)}
        usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
        body = {"id": cid, "object": "chat.completion", "created": created, "model": req.model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": res["text"]},
                             "finish_reason": "stop"}], "usage": usage}
        if want_report:
            body["humanwrite"] = res["report"]
        return body

    return app


def _sse(data: dict, event: str | None = None) -> str:
    head = f"event: {event}\n" if event else ""
    return head + "data: " + json.dumps(data, ensure_ascii=False) + "\n\n"


def _sse_headers() -> dict:
    return {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


async def _with_keepalive(gen: AsyncIterator[dict]) -> AsyncIterator:
    """Yield the generator's events; None every KEEPALIVE_S seconds of silence; an Exception if it fails."""
    q: asyncio.Queue = asyncio.Queue()
    END = object()

    async def pump():
        try:
            async for ev in gen:
                await q.put(ev)
        except Exception as e:  # noqa: BLE001
            await q.put(e)
        finally:
            await q.put(END)

    task = asyncio.create_task(pump())
    try:
        while True:
            try:
                item = await asyncio.wait_for(q.get(), KEEPALIVE_S)
            except asyncio.TimeoutError:
                yield None
                continue
            if item is END:
                break
            yield item
            if isinstance(item, Exception):
                break
    finally:
        task.cancel()
