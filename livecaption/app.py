"""LiveCaption - fast, accurate live captions with speaker recognition.

    python app.py                      # caption what this PC is playing (Windows) / the mic
    python app.py --source mic         # caption the default microphone
    python app.py --list-sources       # show capturable devices
    python app.py --console            # terminal only, no UI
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
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

log = logging.getLogger("livecaption")


def parse_args(argv=None):
    from speakers import DEFAULT_MODEL

    p = argparse.ArgumentParser(description="Live captions with speaker recognition (Whisper + WeSpeaker).")
    p.add_argument("--source", default="system" if sys.platform == "win32" else "mic",
                   help="system | mic | part of a device name | mic:N | loopback:N | path to an audio/video file")
    p.add_argument("--list-sources", action="store_true", help="list audio sources and exit")
    p.add_argument("--model", default="large-v3-turbo", help="Whisper model (large-v3-turbo, large-v3, medium, small, distil-large-v3, ...)")
    p.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"])
    p.add_argument("--compute-type", default="auto", help="float16 | int8_float16 | int8 | ... (auto = float16 on GPU, int8 on CPU)")
    p.add_argument("--language", default="auto", help="auto, or a language code like en / es / hi / ja")
    p.add_argument("--hints", default="", help="names / jargon to bias recognition, e.g. \"Kubernetes, Priya, OKRs\"")
    p.add_argument("--threshold", type=float, default=0.5, help="speaker match threshold 0-1 (higher = splits voices more readily)")
    p.add_argument("--silence-ms", type=int, default=450, help="pause that ends a caption line")
    p.add_argument("--partial-interval", type=float, default=0.15, help="min seconds between live partial refreshes")
    p.add_argument("--no-context", dest="context", action="store_false", help="don't feed recent captions to Whisper as context")
    p.add_argument("--speaker-model", default=os.path.join(HERE, "models", DEFAULT_MODEL))
    p.add_argument("--voices", default=os.path.join(HERE, "voices.json"), help="where named voiceprints are stored")
    p.add_argument("--file-speed", type=float, default=1.0, help="playback speed for file sources")
    p.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 to view captions from other devices on your LAN")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--open", default="app", choices=["app", "browser", "none"], help="how to open the UI")
    p.add_argument("--console", action="store_true", help="terminal captions only (no web UI)")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def setup_logging(verbose: bool):
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, format="%(asctime)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    for noisy in ("faster_whisper", "httpx", "httpx2", "huggingface_hub", "aiohttp.access", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# ============================================================================ console mode

PALETTE_ANSI = [39, 208, 41, 205, 220, 45, 141, 203, 118, 214]


def run_console(cfg):
    from engine import CaptionEngine

    if sys.platform == "win32":
        os.system("")  # enable ANSI escapes in classic consoles
    try:
        sys.stdout.reconfigure(errors="replace")  # never crash on characters the console can't show
    except Exception:
        pass
    done = threading.Event()
    engine: CaptionEngine | None = None

    def fmt(t):
        return f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{int(t % 60):02d}"

    def emit(ev):
        t = ev["type"]
        if t == "partial":
            text = ev["text"]
            if len(text) > 110:
                text = "…" + text[-109:]
            sys.stdout.write("\r\x1b[2K\x1b[2m… " + text + "\x1b[0m")
            sys.stdout.flush()
        elif t == "final":
            spk = engine.bank.speakers.get(ev["speaker"])
            label, color = (spk.label, PALETTE_ANSI[spk.color]) if spk else ("?", 37)
            sys.stdout.write(f"\r\x1b[2K\x1b[90m[{fmt(ev['start'])}]\x1b[0m \x1b[1;38;5;{color}m{label}:\x1b[0m {ev['text']}\n")
            sys.stdout.flush()
        elif t == "drop":
            sys.stdout.write("\r\x1b[2K")
        elif t == "status" and ev["status"] in ("listening", "error"):
            log.info("%s %s %s", ev["status"], ev.get("source_name", ""), ev.get("message", ""))
            if ev["status"] == "error":
                done.set()

    engine = CaptionEngine(cfg, emit)
    if cfg.source.startswith("file:") or os.path.exists(cfg.source):
        _watch_file_end(engine, done)
    engine.start()
    try:
        while not done.wait(0.2):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        engine.shutdown()


def _watch_file_end(engine, done: threading.Event):
    """For file sources: exit once the file is played and every caption is out."""
    def watch():
        while engine._capture is None or not hasattr(engine._capture, "_thread"):
            time.sleep(0.2)
            if done.is_set():
                return
        engine._capture._thread.join()
        time.sleep(1.0)
        while not engine.idle():
            time.sleep(0.1)
        done.set()

    threading.Thread(target=watch, daemon=True).start()


# ============================================================================ web mode


class Hub:
    """Fan-out of engine events to every connected UI (each client gets an ordered queue)."""

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self.clients: dict = {}

    def emit(self, ev: dict):  # called from any thread
        msg = json.dumps(ev, ensure_ascii=False)
        try:
            self.loop.call_soon_threadsafe(self._fanout, msg)
        except RuntimeError:  # loop already closed during shutdown
            pass

    def _fanout(self, msg: str):
        for q in self.clients.values():
            if q.qsize() < 2000:
                q.put_nowait(msg)


def find_app_browser() -> str | None:
    cands = []
    if sys.platform == "win32":
        pf, pf86, lad = os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", ""), os.environ.get("LOCALAPPDATA", "")
        cands = [
            os.path.join(pf, r"Google\Chrome\Application\chrome.exe"),
            os.path.join(pf86, r"Google\Chrome\Application\chrome.exe"),
            os.path.join(lad, r"Google\Chrome\Application\chrome.exe"),
            os.path.join(pf86, r"Microsoft\Edge\Application\msedge.exe"),
            os.path.join(pf, r"Microsoft\Edge\Application\msedge.exe"),
        ]
    elif sys.platform == "darwin":
        cands = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                 "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"]
    else:
        cands = [shutil.which(n) or "" for n in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge")]
    return next((c for c in cands if c and os.path.exists(c)), None)


def open_ui(url: str, mode: str):
    if mode == "none":
        return
    if mode == "app":
        exe = find_app_browser()
        if exe:
            try:
                subprocess.Popen([exe, f"--app={url}", "--window-size=1180,780"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            except Exception:
                pass
    webbrowser.open(url)


async def run_web(cfg):
    from aiohttp import WSMsgType, web

    from engine import CaptionEngine

    loop = asyncio.get_running_loop()
    hub = Hub(loop)
    engine = CaptionEngine(cfg, hub.emit)
    cmd_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cmd")  # commands run in order
    index_path = os.path.join(HERE, "static", "index.html")
    local_hosts = {f"127.0.0.1:{cfg.port}", f"localhost:{cfg.port}", f"[::1]:{cfg.port}"}
    lan = cfg.host not in ("127.0.0.1", "localhost", "::1")

    def allowed(request) -> bool:
        # Block other websites (and DNS-rebinding) from reading your captions.
        if not lan and request.host not in local_hosts:
            return False
        origin = request.headers.get("Origin")
        return origin is None or urlparse(origin).netloc == request.host

    async def index(request):
        if not allowed(request):
            raise web.HTTPForbidden()
        return web.FileResponse(index_path, headers={"Cache-Control": "no-store"})

    async def ws_handler(request):
        if not allowed(request):
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 20)
        await ws.prepare(request)
        q: asyncio.Queue = asyncio.Queue()
        hub.clients[ws] = q
        await ws.send_str(json.dumps(engine.hello(), ensure_ascii=False))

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
                    loop.run_in_executor(cmd_pool, _safe_command, engine, msg)
        finally:
            hub.clients.pop(ws, None)
            task.cancel()
        return ws

    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/ws", ws_handler)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, cfg.host, cfg.port)
    try:
        await site.start()
    except OSError as e:
        log.error("can't listen on %s:%d (%s) - is LiveCaption already running? try --port", cfg.host, cfg.port, e)
        return
    url = f"http://{'127.0.0.1' if cfg.host in ('0.0.0.0', '::') else cfg.host}:{cfg.port}/"
    log.info("LiveCaption UI: %s   (captions-only view: %s?view=captions)", url, url)
    open_ui(url, cfg.open)
    engine.start()
    try:
        await asyncio.Event().wait()
    finally:
        engine.shutdown()
        await runner.cleanup()


def _safe_command(engine, msg):
    try:
        engine.command(msg)
    except Exception:
        log.exception("command %r failed", msg.get("type"))


def main():
    cfg = parse_args()
    setup_logging(cfg.verbose)
    if cfg.list_sources:
        from audio import list_sources

        for s in list_sources():
            print(f"{s['id']:14s} {'*' if s['default'] else ' '} {s['kind']:6s} {s['name']}")
        print("\n* = default.  Use --source system | mic | <id> | <part of name> | <file>")
        return
    if cfg.console:
        run_console(cfg)
        return
    try:
        asyncio.run(run_web(cfg))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
