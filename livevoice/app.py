"""LiveVoice - real-time voice conversion (MeanVC2) with a local web UI.

    run.bat                      start + open the UI
    run.bat --list-devices       show audio devices
    run.bat --device cpu         run the model on the CPU
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
log = logging.getLogger("livevoice")


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="LiveVoice: real-time voice conversion with consent-tracked voices.")
    p.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"], help="where the model runs")
    p.add_argument("--models-dir", default=os.path.join(HERE, "models"))
    p.add_argument("--data-dir", default=HERE, help="where voices/, recordings/ and settings.json live")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8770)
    p.add_argument("--open", default="app", choices=["app", "browser", "none"], help="how to open the UI")
    p.add_argument("--list-devices", action="store_true", help="list audio devices and exit")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def setup_logging(verbose: bool):
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S")
    for noisy in ("aiohttp.access", "urllib3", "numba", "matplotlib"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


class Hub:
    """Fan-out of engine events to every connected UI."""

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self.clients: dict = {}

    def emit(self, ev: dict):  # any thread
        msg = json.dumps(ev, ensure_ascii=False)
        try:
            self.loop.call_soon_threadsafe(self._fanout, msg)
        except RuntimeError:
            pass

    def _fanout(self, msg: str):
        for q in self.clients.values():
            if q.qsize() < 500:
                q.put_nowait(msg)


def find_app_browser() -> str | None:
    if sys.platform != "win32":
        return next((shutil.which(n) for n in ("google-chrome", "chromium", "microsoft-edge") if shutil.which(n)), None)
    pf, pf86, lad = (os.environ.get(k, "") for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"))
    cands = [os.path.join(pf, r"Google\Chrome\Application\chrome.exe"),
             os.path.join(pf86, r"Google\Chrome\Application\chrome.exe"),
             os.path.join(lad, r"Google\Chrome\Application\chrome.exe"),
             os.path.join(pf86, r"Microsoft\Edge\Application\msedge.exe"),
             os.path.join(pf, r"Microsoft\Edge\Application\msedge.exe")]
    return next((c for c in cands if c and os.path.exists(c)), None)


def open_ui(url: str, mode: str):
    if mode == "none":
        return
    if mode == "app":
        exe = find_app_browser()
        if exe:
            try:
                subprocess.Popen([exe, f"--app={url}", "--window-size=1240,860"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            except OSError:
                pass
    webbrowser.open(url)


async def run_web(cfg):
    from aiohttp import WSMsgType, web

    import audio
    from engine import LiveEngine, UserError
    from voices import consent_statement

    loop = asyncio.get_running_loop()
    hub = Hub(loop)
    engine = LiveEngine(cfg, hub.emit)
    cmd_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cmd")
    job_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="job")
    static = os.path.join(HERE, "static")
    local_hosts = {f"127.0.0.1:{cfg.port}", f"localhost:{cfg.port}", f"[::1]:{cfg.port}"}
    lan = cfg.host not in ("127.0.0.1", "localhost", "::1")

    def allowed(request) -> bool:
        # Other websites (and DNS rebinding) must not drive your microphone or voices.
        if not lan and request.host not in local_hosts:
            return False
        origin = request.headers.get("Origin")
        return origin is None or urlparse(origin).netloc == request.host

    @web.middleware
    async def guard(request, handler):
        if not allowed(request):
            raise web.HTTPForbidden(text="forbidden")
        try:
            return await handler(request)
        except UserError as e:
            return web.json_response({"error": str(e)}, status=400)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)

    def page(name):
        async def h(_request):
            return web.FileResponse(os.path.join(static, name), headers={"Cache-Control": "no-store"})
        return h

    async def ws_handler(request):
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 20)
        await ws.prepare(request)
        q: asyncio.Queue = asyncio.Queue()
        hub.clients[ws] = q
        await ws.send_str(json.dumps(await loop.run_in_executor(cmd_pool, engine.hello), ensure_ascii=False))

        async def sender():
            while True:
                await ws.send_str(await q.get())

        task = asyncio.create_task(sender())
        try:
            async for m in ws:
                if m.type == WSMsgType.TEXT:
                    try:
                        msg = json.loads(m.data)
                    except ValueError:
                        continue
                    loop.run_in_executor(cmd_pool, _safe_command, engine, hub, msg)
        finally:
            hub.clients.pop(ws, None)
            task.cancel()
        return ws

    async def consent(request):
        return web.json_response({"statement": consent_statement(request.query.get("owner", "").strip() or "[your name]",
                                                                 request.query.get("purpose", ""))})

    async def recording_wav(_request):
        x = engine.take_recording()
        return web.Response(body=audio.wav_bytes(x), content_type="audio/wav", headers={"Cache-Control": "no-store"})

    async def reference_wav(request):
        p = engine.voices.reference_path(request.match_info["vid"])
        if not os.path.isfile(p):
            raise web.HTTPNotFound()
        return web.FileResponse(p, headers={"Cache-Control": "no-store"})

    async def add_voice(request):
        fields, data = {}, None
        if request.content_type.startswith("multipart/"):
            reader = await request.multipart()
            async for part in reader:
                if part.name == "file":
                    data = await part.read(decode=False)
                else:
                    fields[part.name] = (await part.text()).strip()
        elif request.content_type == "application/x-www-form-urlencoded":
            fields = {k: str(v).strip() for k, v in (await request.post()).items()}
        else:
            fields = {k: str(v).strip() for k, v in (await request.json()).items()}
        method = fields.get("method", "")
        if data is not None:
            if method == "recorded":
                raise UserError("Recorded consent needs the statement recorded here, not an uploaded file.")
            if fields.get("confirm") != "1":
                raise UserError("Confirm that you have the voice owner's permission.")
            x = await loop.run_in_executor(job_pool, audio.load_audio, bytes(data))
        else:
            x = engine.take_recording()
            if method != "recorded" and fields.get("confirm") != "1":
                raise UserError("Confirm that you have the voice owner's permission.")
        statement = fields.get("statement", "") if method == "recorded" else ""
        p = await loop.run_in_executor(job_pool, lambda: engine.add_voice(
            audio16k=x, name=fields.get("name", ""), owner=fields.get("owner", ""),
            purpose=fields.get("purpose", ""), method=method, statement=statement, note=fields.get("note", "")))
        return web.json_response(p)

    async def convert(request):
        reader = await request.multipart()
        fields, data = {}, None
        async for part in reader:
            if part.name == "file":
                data = await part.read(decode=False)
            else:
                fields[part.name] = (await part.text()).strip()
        if not data:
            raise UserError("Choose an audio file to convert.")
        x = await loop.run_in_executor(job_pool, audio.load_audio, bytes(data))
        if len(x) > 16000 * 600:
            raise UserError("Files up to 10 minutes, please.")
        y = await loop.run_in_executor(job_pool, engine.convert_file, x, fields.get("voice", ""),
                                       fields.get("mode", "quality"), int(fields.get("steps", "2") or 2))
        return web.Response(body=audio.wav_bytes(y), content_type="audio/wav",
                            headers={"Content-Disposition": 'attachment; filename="converted.wav"'})

    app = web.Application(middlewares=[guard], client_max_size=256 * 1024 * 1024)
    app.router.add_get("/", page("index.html"))
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/api/consent", consent)
    app.router.add_get("/api/recording.wav", recording_wav)
    app.router.add_get(r"/api/voices/{vid:[a-z0-9-]+}/reference.wav", reference_wav)
    app.router.add_post("/api/voices", add_voice)
    app.router.add_post("/api/convert", convert)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, cfg.host, cfg.port)
    try:
        await site.start()
    except OSError as e:
        log.error("can't listen on %s:%d (%s) - is LiveVoice already running? try --port", cfg.host, cfg.port, e)
        return
    url = f"http://{'127.0.0.1' if cfg.host in ('0.0.0.0', '::') else cfg.host}:{cfg.port}/"
    log.info("LiveVoice UI: %s", url)
    open_ui(url, cfg.open)
    try:
        await asyncio.Event().wait()
    finally:
        await loop.run_in_executor(None, engine.shutdown)
        await runner.cleanup()


def _safe_command(engine, hub, msg):
    from engine import UserError

    try:
        engine.command(msg)
    except (UserError, ValueError, KeyError) as e:
        hub.emit({"type": "warning", "message": str(e)})
    except Exception as e:
        log.exception("command %r failed", msg.get("type"))
        hub.emit({"type": "warning", "message": f"{msg.get('type')}: {e}"})


def main():
    cfg = parse_args()
    setup_logging(cfg.verbose)
    if cfg.list_devices:
        import audio

        d = audio.list_devices(all_apis=True)
        for kind in ("inputs", "outputs"):
            print(kind.upper())
            for x in d[kind]:
                print(f"  {'*' if x['default'] else ' '} {x['id']}  ({x['sr']} Hz, {x['channels']} ch)")
        return
    from download_models import missing

    todo = missing() if cfg.models_dir == os.path.join(HERE, "models") else []
    if todo:
        print("Model files missing: " + ", ".join(todo) + "\nRun:  setup.bat   (or: python download_models.py)")
        sys.exit(1)
    try:
        asyncio.run(run_web(cfg))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
