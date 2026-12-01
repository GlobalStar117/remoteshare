"""Model backends behind one interface.

ClaudeCLI    runs Claude Code headless (`claude -p`) on this machine's Claude login. No API key;
             usage counts against that Claude plan. Meant for personal and development use.
AnthropicAPI calls the Claude API with the official SDK (ANTHROPIC_API_KEY). Use this for a service
             other people call.

Both take a stage's system prompt (a static file, so it caches) and one user prompt, and return text
or schema-validated JSON. Streaming yields text chunks.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import AsyncIterator

from .config import DATA_DIR, Settings, find_claude_cli

log = logging.getLogger("humanwrite.backend")


class BackendError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


@dataclass
class CallResult:
    text: str = ""
    data: dict | None = None
    model: str = ""
    seconds: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0  # API-equivalent cost as reported by the backend

    def usage(self) -> dict:
        return {"model": self.model, "seconds": round(self.seconds, 2), "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens, "cost_usd": round(self.cost_usd, 5)}


@dataclass
class Stream:
    """Async iterator of text chunks; `.result` is filled in once iteration ends."""
    chunks: AsyncIterator[str]
    result: CallResult = field(default_factory=CallResult)

    def __aiter__(self):
        return self.chunks.__aiter__()


class Backend:
    name = "base"

    def __init__(self, settings: Settings):
        self.settings = settings
        self.sem = asyncio.Semaphore(max(1, settings.max_concurrency))

    async def complete(self, stage: str, system_path: str, system_text: str, prompt: str,
                       schema: dict | None = None, effort: str | None = None) -> CallResult:
        raise NotImplementedError

    def stream(self, stage: str, system_path: str, system_text: str, prompt: str,
               effort: str | None = None) -> Stream:
        raise NotImplementedError

    def describe(self) -> dict:
        return {"backend": self.name}


# ============================================================================ Claude Code CLI


class ClaudeCLI(Backend):
    name = "claude-cli"

    def __init__(self, settings: Settings):
        super().__init__(settings)
        self.cli = settings.claude_cli or find_claude_cli()
        if not self.cli or not os.path.isfile(self.cli):
            raise BackendError("Claude Code CLI not found. Install Claude Code, or set claude_cli in "
                               "data/config.json (or HUMANWRITE_CLAUDE_CLI).", 503)
        # an empty working directory: no project CLAUDE.md, settings or memory leak into the calls
        self.workdir = os.path.join(DATA_DIR, "cli-work")
        os.makedirs(self.workdir, exist_ok=True)

    def describe(self) -> dict:
        return {"backend": self.name, "cli": self.cli}

    def _args(self, stage: str, system_path: str, *, schema=None, stream=False, effort=None) -> list[str]:
        st = self.settings.stage(stage)
        args = [self.cli, "-p",
                "--system-prompt-file", system_path,
                "--tools", "",  # a pure writer: no tools
                "--no-session-persistence",
                "--setting-sources", "",
                "--strict-mcp-config",
                "--model", st.model,
                "--effort", effort or st.effort]
        if stream:
            args += ["--output-format", "stream-json", "--verbose", "--include-partial-messages"]
        else:
            args += ["--output-format", "json"]
        if schema is not None:
            args += ["--json-schema", json.dumps(schema, separators=(",", ":"))]
        return args

    def _env(self) -> dict:
        env = dict(os.environ)
        env.setdefault("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
        return env

    @staticmethod
    def _result_from(j: dict, t0: float) -> CallResult:
        if j.get("is_error") or j.get("subtype") not in (None, "success"):
            status = j.get("api_error_status") or 502
            msg = j.get("result") or j.get("subtype") or "Claude CLI call failed"
            raise BackendError(f"Claude: {msg}", 429 if status == 429 else 502)
        if j.get("stop_reason") == "refusal":
            raise BackendError("The model declined this request.", 422)
        u = j.get("usage") or {}
        models = [m for m in (j.get("modelUsage") or {}) if "haiku" not in m] or list(j.get("modelUsage") or {})
        return CallResult(
            text=j.get("result") or "", data=j.get("structured_output"),
            model=models[0] if models else "", seconds=time.time() - t0,
            input_tokens=(u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
            + (u.get("cache_creation_input_tokens") or 0),
            output_tokens=u.get("output_tokens") or 0, cost_usd=j.get("total_cost_usd") or 0.0)

    def _run(self, args: list[str], prompt: str) -> tuple[int, str, str]:
        p = subprocess.run(args, input=prompt.encode("utf-8"), capture_output=True, cwd=self.workdir,
                           env=self._env(), timeout=self.settings.call_timeout_s,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")

    async def complete(self, stage, system_path, system_text, prompt, schema=None, effort=None) -> CallResult:
        async with self.sem:
            t0 = time.time()
            try:
                code, out, err = await asyncio.to_thread(
                    self._run, self._args(stage, system_path, schema=schema, effort=effort), prompt)
            except subprocess.TimeoutExpired:
                raise BackendError(f"{stage}: Claude did not answer within {self.settings.call_timeout_s}s", 504)
            try:
                j = json.loads(out)
            except ValueError:
                raise BackendError(f"{stage}: Claude CLI exited {code}: {(err or out).strip()[:400]}", 502)
            res = self._result_from(j, t0)
            if schema is not None and res.data is None:
                try:
                    res.data = json.loads(res.text)
                except ValueError:
                    raise BackendError(f"{stage}: no structured output returned", 502)
            log.info("%s: %s %.1fs in=%d out=%d", stage, res.model, res.seconds, res.input_tokens, res.output_tokens)
            return res

    def stream(self, stage, system_path, system_text, prompt, effort=None) -> Stream:
        holder = Stream(chunks=None)  # type: ignore[arg-type]

        async def gen():
            loop = asyncio.get_running_loop()
            q: asyncio.Queue = asyncio.Queue()
            DONE = object()
            t0 = time.time()

            def worker():
                try:
                    p = subprocess.Popen(self._args(stage, system_path, stream=True, effort=effort), stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.workdir,
                                         env=self._env(), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    p.stdin.write(prompt.encode("utf-8"))
                    p.stdin.close()
                    for raw in p.stdout:
                        line = raw.decode("utf-8", "replace").strip()
                        if line:
                            loop.call_soon_threadsafe(q.put_nowait, line)
                    p.wait(timeout=self.settings.call_timeout_s)
                    if p.returncode:
                        err = p.stderr.read().decode("utf-8", "replace")[:400]
                        loop.call_soon_threadsafe(q.put_nowait, BackendError(f"{stage}: CLI exited {p.returncode}: {err}"))
                except Exception as e:  # noqa: BLE001
                    loop.call_soon_threadsafe(q.put_nowait, e)
                finally:
                    loop.call_soon_threadsafe(q.put_nowait, DONE)

            async with self.sem:
                threading.Thread(target=worker, daemon=True).start()
                final = None
                while True:
                    item = await q.get()
                    if item is DONE:
                        break
                    if isinstance(item, Exception):
                        raise item if isinstance(item, BackendError) else BackendError(str(item))
                    try:
                        ev = json.loads(item)
                    except ValueError:
                        continue
                    if ev.get("type") == "stream_event" and not ev.get("parent_tool_use_id"):
                        e = ev.get("event") or {}
                        d = e.get("delta") or {}
                        if e.get("type") == "content_block_delta" and d.get("type") == "text_delta":
                            yield d.get("text", "")
                    elif ev.get("type") == "result":
                        final = ev
                if final is None:
                    raise BackendError(f"{stage}: stream ended without a result", 502)
                holder.result = self._result_from(final, t0)

        holder.chunks = gen()
        return holder


# ============================================================================ Anthropic API


class AnthropicAPI(Backend):
    name = "anthropic-api"

    def __init__(self, settings: Settings):
        super().__init__(settings)
        try:
            import anthropic  # noqa: F401
        except ImportError:
            raise BackendError("pip install anthropic to use the anthropic-api backend", 503)
        import anthropic

        self.anthropic = anthropic
        self.client = anthropic.AsyncAnthropic()  # ANTHROPIC_API_KEY / ant auth login

    def _params(self, stage: str, system_text: str, prompt: str, schema=None, effort=None) -> dict:
        st = self.settings.stage(stage)
        model = self.settings.api_model_map.get(st.model, st.model)
        output_config: dict = {"effort": effort or st.effort}
        if schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": schema}
        params = dict(
            model=model, max_tokens=32000,
            system=[{"type": "text", "text": system_text, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": prompt}],
            output_config=output_config,
        )
        # Retry a false-positive refusal on the model Anthropic recommends (Haiku has no server-side fallback).
        if "haiku" not in model:
            params["betas"] = ["server-side-fallback-2026-07-01"]
            params["fallbacks"] = "default"
        return params

    def _errors(self, stage: str, e: Exception) -> BackendError:
        a = self.anthropic
        if isinstance(e, a.RateLimitError):
            return BackendError(f"{stage}: rate limited by the Claude API", 429)
        if isinstance(e, a.APIStatusError):
            return BackendError(f"{stage}: Claude API {e.status_code}: {e.message}", 502)
        if isinstance(e, a.APIConnectionError):
            return BackendError(f"{stage}: cannot reach the Claude API", 502)
        return BackendError(f"{stage}: {e}", 502)

    @staticmethod
    def _to_result(msg, t0: float, schema) -> CallResult:
        if msg.stop_reason == "refusal":
            raise BackendError("The model declined this request.", 422)
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
        u = msg.usage
        res = CallResult(text=text, model=msg.model, seconds=time.time() - t0,
                         input_tokens=(u.input_tokens or 0) + (getattr(u, "cache_read_input_tokens", 0) or 0)
                         + (getattr(u, "cache_creation_input_tokens", 0) or 0),
                         output_tokens=u.output_tokens or 0)
        if schema is not None:
            res.data = json.loads(text)
        return res

    async def complete(self, stage, system_path, system_text, prompt, schema=None, effort=None) -> CallResult:
        async with self.sem:
            t0 = time.time()
            try:
                async with self.client.beta.messages.stream(
                        **self._params(stage, system_text, prompt, schema, effort)) as s:
                    msg = await s.get_final_message()
            except BackendError:
                raise
            except Exception as e:  # noqa: BLE001
                raise self._errors(stage, e)
            return self._to_result(msg, t0, schema)

    def stream(self, stage, system_path, system_text, prompt, effort=None) -> Stream:
        holder = Stream(chunks=None)  # type: ignore[arg-type]

        async def gen():
            async with self.sem:
                t0 = time.time()
                try:
                    async with self.client.beta.messages.stream(
                            **self._params(stage, system_text, prompt, None, effort)) as s:
                        async for t in s.text_stream:
                            yield t
                        msg = await s.get_final_message()
                except BackendError:
                    raise
                except Exception as e:  # noqa: BLE001
                    raise self._errors(stage, e)
                holder.result = self._to_result(msg, t0, None)

        holder.chunks = gen()
        return holder


def make_backend(settings: Settings) -> Backend:
    if settings.backend == "anthropic-api":
        return AnthropicAPI(settings)
    if settings.backend == "claude-cli":
        return ClaudeCLI(settings)
    raise BackendError(f"unknown backend {settings.backend!r} (use claude-cli or anthropic-api)", 503)
