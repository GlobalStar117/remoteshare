"""RemoteShare VIEWER — the remote-control side.

Works like a real remote tool: a borderless FULLSCREEN view of the remote
machine that you drive directly. No buttons, no toolbar. Every mouse move,
click, scroll and keystroke is sent straight to the host.

Start this FIRST, then start the host pointing at this machine's IP:
    python controller.py --port 8787          # fullscreen (default)
    python controller.py --port 8787 --windowed

Reserved LOCAL keys (NOT sent to the remote — your only way out, since there
are no buttons):
    F11  -> toggle fullscreen / windowed
    F12  -> disconnect and quit

Everything else goes to the remote, including Cmd/Ctrl shortcuts (Cmd+C, etc.).
macOS reserves a few combos for itself (Cmd+Tab, Spotlight, Mission Control);
those can't be captured by any app without special system entitlements.
"""
import argparse
import asyncio
import collections
import concurrent.futures
import os
import threading

# SDL hints must be set BEFORE pygame imports/inits.
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
os.environ.setdefault("SDL_GRAB_KEYBOARD", "1")  # grab as many keys as the OS allows

import numpy as np
import av
import websockets
import pygame

import common

# ---- shared state ---------------------------------------------------------
S = {
    "ws": None,            # current host connection
    "frame": None,         # (bytes, (w, h)) latest decoded RGB frame
    "remote": (16, 9),     # remote (w, h) for aspect-correct letterboxing
    "hello": None,
    "win": None,
    "winsize": (0, 0),
    "view": (0, 0, 1, 1),  # (offx, offy, w, h) where the remote image is drawn
    "pending_move": None,  # latest mouse pos, coalesced + sent once per frame
    "fullscreen": True,
    "running": True,
    "decoder": None,
    "out": None,
}

_audio_chunks = collections.deque()
_audio_lock = threading.Lock()
_leftover = np.zeros(0, np.int16)
_decode_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
_RESERVED = {"f11", "f12"}  # handled locally, never forwarded


# ---- audio ----------------------------------------------------------------
def audio_callback(outdata, frames, time_info, status):
    global _leftover
    ch = S["hello"]["channels"] if S["hello"] else 2
    need = frames * ch
    with _audio_lock:
        while _leftover.size < need and _audio_chunks:
            _leftover = np.concatenate([_leftover, _audio_chunks.popleft()])
        if _leftover.size >= need:
            out = _leftover[:need]
            _leftover = _leftover[need:]
        else:
            out = np.concatenate([_leftover, np.zeros(need - _leftover.size, np.int16)])
            _leftover = np.zeros(0, np.int16)
    outdata[:] = out.reshape(frames, ch)


def start_audio():
    if not S["hello"] or not S["hello"].get("audio"):
        return
    try:
        import sounddevice as sd
        S["out"] = sd.OutputStream(
            samplerate=S["hello"]["rate"], channels=S["hello"]["channels"],
            dtype="int16", blocksize=S["hello"]["rate"] // 50, callback=audio_callback,
        )
        S["out"].start()
        print("[viewer] audio playback started")
    except Exception as e:  # noqa: BLE001
        print("[viewer] audio unavailable:", e)


# ---- video ----------------------------------------------------------------
def decode(payload):
    dec = S["decoder"]
    if dec is None:
        return None
    try:
        pkt = av.Packet(payload)
        last = None
        for fr in dec.decode(pkt):
            arr = fr.to_ndarray(format="rgb24")
            h, w, _ = arr.shape
            last = (arr.tobytes(), (w, h))
        return last
    except Exception:
        return None


# ---- connection -----------------------------------------------------------
async def handle_conn(ws, *_):
    if S["ws"] is not None:
        await ws.close()
        return
    common.enable_nodelay(ws)
    S["ws"] = ws
    dec = av.CodecContext.create("h264", "r")
    # Low-latency decode: don't buffer frames for frame-threading, and emit
    # each frame as soon as it's ready (smoother, no multi-frame hitch).
    try:
        dec.thread_type = av.codec.context.ThreadType.NONE
    except Exception:
        pass
    try:
        dec.flags |= av.codec.context.Flags.low_delay
    except Exception:
        pass
    S["decoder"] = dec
    print("[viewer] host connected")
    loop = asyncio.get_running_loop()
    try:
        async for msg in ws:
            if not msg:
                continue
            t, payload = msg[0], msg[1:]
            if t == common.HELLO:
                S["hello"] = common.unpack_json(payload)
                S["remote"] = (S["hello"]["w"], S["hello"]["h"])
                start_audio()
            elif t == common.VIDEO:
                res = await loop.run_in_executor(_decode_pool, decode, payload)
                if res:
                    S["frame"] = res
                    S["remote"] = res[1]
            elif t == common.AUDIO:
                with _audio_lock:
                    _audio_chunks.append(np.frombuffer(payload, np.int16))
    except websockets.ConnectionClosed:
        pass
    finally:
        print("[viewer] host disconnected")
        S["ws"] = None
        S["decoder"] = None
        S["frame"] = None
        if S["out"]:
            S["out"].stop(); S["out"].close(); S["out"] = None
        with _audio_lock:
            _audio_chunks.clear()


# ---- window ---------------------------------------------------------------
def apply_mode():
    if S["fullscreen"]:
        win = pygame.display.set_mode((0, 0), pygame.FULLSCREEN)
    else:
        win = pygame.display.set_mode((1280, 720), pygame.RESIZABLE)
    S["win"] = win
    S["winsize"] = win.get_size()
    pygame.display.set_caption("RemoteShare")
    pygame.event.set_grab(True)       # confine + grab input to this window
    pygame.mouse.set_visible(True)    # keep local cursor; remote cursor isn't captured


def compute_view():
    ww, wh = S["winsize"]
    rw, rh = S["remote"]
    if rw <= 0 or rh <= 0 or ww <= 0 or wh <= 0:
        S["view"] = (0, 0, ww or 1, wh or 1)
        return
    scale = min(ww / rw, wh / rh)          # fit, preserve aspect (letterbox)
    dw, dh = rw * scale, rh * scale
    S["view"] = ((ww - dw) / 2, (wh - dh) / 2, dw, dh)


# ---- input -> control -----------------------------------------------------
def send_control(msg):
    ws = S["ws"]
    if ws is None:
        return
    asyncio.create_task(_safe_send(ws, common.pack_json(common.CONTROL, msg)))


async def _safe_send(ws, data):
    try:
        await ws.send(data)
    except Exception:
        pass


def norm(pos):
    offx, offy, dw, dh = S["view"]
    x = min(max((pos[0] - offx) / dw, 0.0), 1.0)
    y = min(max((pos[1] - offy) / dh, 0.0), 1.0)
    return x, y


_BTN = {1: "left", 2: "middle", 3: "right"}


def toggle_fullscreen():
    S["fullscreen"] = not S["fullscreen"]
    apply_mode()


def handle_event(e):
    if e.type == pygame.QUIT:
        S["running"] = False
    elif e.type == pygame.VIDEORESIZE and not S["fullscreen"]:
        S["win"] = pygame.display.set_mode((e.w, e.h), pygame.RESIZABLE)
        S["winsize"] = (e.w, e.h)
        pygame.event.set_grab(True)
    elif e.type == pygame.MOUSEMOTION:
        # Don't send every motion event (that floods the link and makes the
        # cursor jerky) — keep only the latest; pump() sends it once per frame.
        S["pending_move"] = norm(e.pos)
    elif e.type == pygame.MOUSEBUTTONDOWN and e.button in _BTN:
        x, y = norm(e.pos)
        send_control({"t": "mm", "x": x, "y": y})  # land the press at the exact spot
        S["pending_move"] = None
        send_control({"t": "md", "b": _BTN[e.button], "x": x, "y": y})
    elif e.type == pygame.MOUSEBUTTONUP and e.button in _BTN:
        x, y = norm(e.pos)
        send_control({"t": "mu", "b": _BTN[e.button], "x": x, "y": y})
    elif e.type == pygame.MOUSEWHEEL:
        send_control({"t": "scroll", "dx": e.x, "dy": e.y})
    elif e.type == pygame.KEYDOWN:
        name = pygame.key.name(e.key)
        if name in _RESERVED:
            return  # local-only
        send_control({"t": "kd", "key": name})
    elif e.type == pygame.KEYUP:
        name = pygame.key.name(e.key)
        if name == "f12":
            S["running"] = False
            return
        if name == "f11":
            toggle_fullscreen()
            return
        send_control({"t": "ku", "key": name})


# ---- main loop ------------------------------------------------------------
async def pump():
    clock = pygame.time.Clock()
    font = pygame.font.SysFont(None, 30)
    while S["running"]:
        compute_view()
        for e in pygame.event.get():
            handle_event(e)
        # Send the single most-recent mouse position for this frame (smooth,
        # no message flood).
        pm = S["pending_move"]
        if pm is not None and S["ws"] is not None:
            send_control({"t": "mm", "x": pm[0], "y": pm[1]})
            S["pending_move"] = None
        win = S["win"]
        if win is not None:
            win.fill((8, 8, 10))
            frame = S["frame"]
            if frame is not None:
                buf, size = frame
                surf = pygame.image.frombuffer(buf, size, "RGB")
                offx, offy, dw, dh = S["view"]
                target = (int(dw), int(dh))
                if target != size:
                    surf = pygame.transform.scale(surf, target)
                win.blit(surf, (int(offx), int(offy)))
            else:
                msg = "Waiting for host to connect…   (F12 to quit)" if S["ws"] is None \
                    else "Connecting…   (F12 to quit)"
                win.blit(font.render(msg, True, (210, 210, 210)), (28, 28))
            pygame.display.flip()
        await asyncio.sleep(0)
        clock.tick(120)
    S["running"] = False


async def main(args):
    pygame.init()
    S["fullscreen"] = not args.windowed
    apply_mode()
    async with websockets.serve(handle_conn, args.host, args.port,
                                max_size=None, ping_interval=20, compression=None):
        print("[viewer] listening on %s:%d — start the host now" % (args.host, args.port))
        print("[viewer] F11 = toggle fullscreen, F12 = quit")
        await pump()
    pygame.quit()


def parse():
    p = argparse.ArgumentParser(description="RemoteShare viewer (fullscreen remote control)")
    p.add_argument("--host", default="0.0.0.0", help="interface to listen on")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--windowed", action="store_true", help="start windowed instead of fullscreen")
    return p.parse_args()


ARGS = parse()

if __name__ == "__main__":
    try:
        asyncio.run(main(ARGS))
    except KeyboardInterrupt:
        pass
