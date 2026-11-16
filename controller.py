"""RemoteShare VIEWER — the remote-control side.

A clean, resizable window showing the remote machine. Move/click/type over the
video area to drive the host. Close the window (or press Esc-free: just click the
red close button) to quit — the mouse is NOT trapped, so you can freely switch
to other apps.

Start this FIRST, then start the host pointing at this machine's IP:
    python controller.py --port 8787

Top status bar shows: connection state, remote resolution, and live FPS.
"""
import argparse
import asyncio
import collections
import concurrent.futures
import os
import threading

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

import numpy as np
import av
import websockets
import pygame

import common

BAR_H = 34  # status-bar height in px

S = {
    "ws": None,
    "frame": None,            # (bytes, (w, h)) latest decoded RGB frame
    "remote": (16, 9),        # remote (w, h) for aspect-correct letterboxing
    "hello": None,
    "win": None,
    "winsize": (900, 560),
    "view": (0, BAR_H, 1, 1),  # (offx, offy, w, h) where the remote image draws
    "pending_move": None,
    "running": True,
    "decoder": None,
    "out": None,
    "port": 8787,
    "fps": 0,
    "sized": False,           # have we sized the window to the host yet?
    "max_width": 1600,
}

_audio_chunks = collections.deque()
_audio_lock = threading.Lock()
_leftover = np.zeros(0, np.int16)
_decode_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)

# palette
C_BG = (14, 15, 18)
C_BAR = (32, 34, 40)
C_TXT = (226, 227, 230)
C_DIM = (148, 150, 156)
C_OK = (63, 185, 80)
C_WAIT = (210, 153, 34)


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


async def handle_conn(ws, *_):
    if S["ws"] is not None:
        await ws.close()
        return
    common.enable_nodelay(ws)
    S["ws"] = ws
    dec = av.CodecContext.create("h264", "r")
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
                S["sized"] = False  # resize window to match host on next frame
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


# ---- window / layout ------------------------------------------------------
def set_window(size):
    S["win"] = pygame.display.set_mode(size, pygame.RESIZABLE)
    S["winsize"] = S["win"].get_size()


def size_to_host():
    """Fit the window to the host's aspect, capped to max_width."""
    rw, rh = S["remote"]
    vw = min(rw, S["max_width"])
    vh = round(vw * rh / rw)
    set_window((vw, vh + BAR_H))
    S["sized"] = True


def compute_view():
    ww, wh = S["winsize"]
    aw, ah = ww, max(1, wh - BAR_H)          # drawable area below the status bar
    rw, rh = S["remote"]
    if rw <= 0 or rh <= 0:
        S["view"] = (0, BAR_H, aw, ah)
        return
    scale = min(aw / rw, ah / rh)
    dw, dh = rw * scale, rh * scale
    S["view"] = ((aw - dw) / 2, BAR_H + (ah - dh) / 2, dw, dh)


# ---- input ----------------------------------------------------------------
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


def in_view(pos):
    offx, offy, dw, dh = S["view"]
    return offx <= pos[0] <= offx + dw and offy <= pos[1] <= offy + dh


def norm(pos):
    offx, offy, dw, dh = S["view"]
    x = min(max((pos[0] - offx) / dw, 0.0), 1.0)
    y = min(max((pos[1] - offy) / dh, 0.0), 1.0)
    return x, y


_BTN = {1: "left", 2: "middle", 3: "right"}


def handle_event(e):
    if e.type == pygame.QUIT:
        S["running"] = False
    elif e.type == pygame.VIDEORESIZE:
        set_window((max(e.w, 320), max(e.h, 240 + BAR_H)))
    elif e.type == pygame.MOUSEMOTION:
        if in_view(e.pos):
            S["pending_move"] = norm(e.pos)        # coalesced; sent once per frame
    elif e.type == pygame.MOUSEBUTTONDOWN and e.button in _BTN and in_view(e.pos):
        x, y = norm(e.pos)
        send_control({"t": "mm", "x": x, "y": y})
        S["pending_move"] = None
        send_control({"t": "md", "b": _BTN[e.button], "x": x, "y": y})
    elif e.type == pygame.MOUSEBUTTONUP and e.button in _BTN and in_view(e.pos):
        x, y = norm(e.pos)
        send_control({"t": "mu", "b": _BTN[e.button], "x": x, "y": y})
    elif e.type == pygame.MOUSEWHEEL and in_view(pygame.mouse.get_pos()):
        send_control({"t": "scroll", "dx": e.x, "dy": e.y})
    elif e.type == pygame.KEYDOWN:
        send_control({"t": "kd", "key": pygame.key.name(e.key)})
    elif e.type == pygame.KEYUP:
        send_control({"t": "ku", "key": pygame.key.name(e.key)})


# ---- render ---------------------------------------------------------------
def draw_bar(win, font):
    ww, _ = S["winsize"]
    pygame.draw.rect(win, C_BAR, (0, 0, ww, BAR_H))
    connected = S["ws"] is not None and S["frame"] is not None
    pygame.draw.circle(win, C_OK if connected else C_WAIT, (16, BAR_H // 2), 6)
    if S["ws"] is None:
        status = "Waiting for host on port %d…" % S["port"]
    elif S["frame"] is None:
        status = "Connecting…"
    else:
        status = "Connected    %d × %d" % S["remote"]
    win.blit(font.render(status, True, C_TXT), (30, BAR_H // 2 - 9))
    right = ("%d fps     " % S["fps"] if connected else "") + "close window to quit"
    rs = font.render(right, True, C_DIM)
    win.blit(rs, (ww - rs.get_width() - 12, BAR_H // 2 - 9))


async def pump():
    clock = pygame.time.Clock()
    font = pygame.font.SysFont(None, 22)
    big = pygame.font.SysFont(None, 30)
    disp_frames = 0
    t_fps = pygame.time.get_ticks()
    while S["running"]:
        if S["ws"] is not None and not S["sized"] and S["frame"] is not None:
            size_to_host()
        compute_view()
        for e in pygame.event.get():
            handle_event(e)
        pm = S["pending_move"]
        if pm is not None and S["ws"] is not None:
            send_control({"t": "mm", "x": pm[0], "y": pm[1]})
            S["pending_move"] = None

        win = S["win"]
        win.fill(C_BG)
        frame = S["frame"]
        if frame is not None:
            buf, size = frame
            surf = pygame.image.frombuffer(buf, size, "RGB")
            offx, offy, dw, dh = S["view"]
            if (int(dw), int(dh)) != size:
                surf = pygame.transform.scale(surf, (int(dw), int(dh)))
            win.blit(surf, (int(offx), int(offy)))
        else:
            ww, wh = S["winsize"]
            line1 = "Waiting for the host to connect" if S["ws"] is None else "Connecting…"
            line2 = "Run the host with:  --host <this machine's IP>  --port %d" % S["port"]
            s1 = big.render(line1, True, C_TXT)
            s2 = font.render(line2, True, C_DIM)
            win.blit(s1, (ww // 2 - s1.get_width() // 2, wh // 2 - 20))
            win.blit(s2, (ww // 2 - s2.get_width() // 2, wh // 2 + 14))

        draw_bar(win, font)
        pygame.display.flip()

        disp_frames += 1
        now = pygame.time.get_ticks()
        if now - t_fps >= 1000:
            S["fps"] = round(disp_frames * 1000 / (now - t_fps))
            disp_frames = 0
            t_fps = now
        await asyncio.sleep(0)
        clock.tick(120)
    S["running"] = False


async def main(args):
    S["port"] = args.port
    S["max_width"] = args.max_width
    pygame.init()
    pygame.display.set_caption("RemoteShare")
    set_window(S["winsize"])
    async with websockets.serve(handle_conn, args.host, args.port,
                                max_size=None, ping_interval=20, compression=None):
        print("[viewer] listening on %s:%d — start the host now" % (args.host, args.port))
        await pump()
    pygame.quit()


def parse():
    p = argparse.ArgumentParser(description="RemoteShare viewer (windowed remote control)")
    p.add_argument("--host", default="0.0.0.0", help="interface to listen on")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--max-width", type=int, default=1600,
                   help="initial window width cap in px (you can resize freely)")
    return p.parse_args()


if __name__ == "__main__":
    try:
        asyncio.run(main(parse()))
    except KeyboardInterrupt:
        pass
