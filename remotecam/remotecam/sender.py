"""Sender: runs on the computer that has the webcam. Captures it, encodes H.264 and streams it to the receiver.

Latency stays low on a slow link because nothing is queued: the receiver acknowledges every frame once it is on the
virtual camera, and when acknowledgements fall behind the sender skips the next camera frame instead of sending it
late. If it keeps skipping, it lowers the bitrate, then raises it again once the link has been calm for a while.

Sound (see audio.py) goes over the same connection in 10 ms Opus packets. It is never skipped: at 48-96 kbit/s it is
small next to the picture, which makes room for it.
"""
import asyncio
import json
import struct
import sys
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction

import av
import numpy as np

from . import audio as A
from . import protocol as P
from .util import describe, log, menu, status, test_pattern

MIN_KBPS = 300
SOUND_BUDGET = 0.15  # most queueing (s) the picture may cause while sound shares the connection
_VIRTUAL_HINTS = ("virtual", "obs ", "unity video", "snap camera", "xsplit", "manycam")


class Replaced(Exception):
    """Another sender connected to the receiver and took over its camera."""


def default_kbps(width, height, fps):
    """About 2.5 Mbit/s for 720p30, scaled by pixel rate (less than linearly: bigger pictures compress better)."""
    rate = width * height * fps / (1280 * 720 * 30)
    return int(max(600, min(8000, 2500 * rate ** 0.75)))


# ---------------------------------------------------------------- cameras

def _cv2():
    import cv2  # imported only where a real camera is used
    return cv2


def _capture_api(cv2):
    if sys.platform == "win32":
        return cv2.CAP_DSHOW  # numbers cameras in the same order as camera_names()
    if sys.platform == "darwin":
        return cv2.CAP_AVFOUNDATION
    return cv2.CAP_V4L2


def camera_names():
    """Camera names on Windows, numbered the way OpenCV's DirectShow backend numbers them. [] elsewhere."""
    if sys.platform != "win32":
        return []
    try:
        from pygrabber.dshow_graph import FilterGraph
        return list(FilterGraph().get_input_devices())
    except Exception:
        return []


def _is_virtual(name):
    return any(h in name.lower() + " " for h in _VIRTUAL_HINTS)


def _source_note(name):
    if "obs virtual camera" in name.lower():
        return "virtual: open OBS on this computer and click Start Virtual Camera first"
    return "virtual camera" if _is_virtual(name) else ""


def list_cameras():
    names = camera_names()
    if names:
        for i, n in enumerate(names):
            note = _source_note(n)
            print(f"  {i}: {n}" + (f"   ({note})" if note else ""))
        return
    cv2 = _cv2()
    found = False
    for i in range(6):
        cap = cv2.VideoCapture(i, _capture_api(cv2))
        if cap.isOpened():
            w, h = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            print(f"  {i}: camera {i} ({w}x{h})")
            found = True
        cap.release()
    if not found:
        print("  No camera found.")


def choose_source(current, ask=None):
    """Show the video sources as a numbered menu and return the chosen one (a camera name, a number where names
    aren't available, or 'test'). Enter keeps the current one."""
    names = camera_names()
    if not names and sys.platform == "win32":
        print("No camera found on this computer.")
    entries = [(n, n) for n in names] if names else [(str(i), f"camera {i}") for i in range(6)]
    entries.append(("test", "Test pattern (colour bars, no camera needed)"))
    try:
        _, now = resolve_camera(current)
    except SystemExit:
        now = current or "none"
    picked = menu("Video sources on this computer", [(v, label, _source_note(label)) for v, label in entries], now,
                  ask)
    if picked is None:
        return current
    print(f"Video source: {picked[1].split(' (')[0]}")
    return picked[0]


def resolve_camera(spec):
    """Turn --camera into (what OpenCV opens, a readable name). None picks the first camera that isn't virtual."""
    spec = (spec or "").strip()
    if spec.lower() == "test":
        return "test", "test pattern"
    if spec.startswith("/dev/"):
        return spec, spec
    names = camera_names()
    if not spec:
        for i, n in enumerate(names):
            if not _is_virtual(n):
                return i, n
        return 0, names[0] if names else "camera 0"
    if spec.isdigit():
        i = int(spec)
        return i, names[i] if i < len(names) else f"camera {i}"
    for i, n in enumerate(names):  # the exact name first, so "USB Camera" never picks "USB Camera 2"
        if spec.lower() == n.lower():
            return i, n
    for i, n in enumerate(names):
        if spec.lower() in n.lower():
            return i, n
    if not names:
        raise SystemExit("Can't look up cameras by name here; use a number instead (see --list).")
    raise SystemExit(f"No camera name contains {spec!r}. Cameras: " + ", ".join(names) +
                     "\nRun choose-source.bat to pick one.")


class CameraSource:
    """Keeps the webcam open in a background thread and holds only its newest frame (BGR)."""

    def __init__(self, index, label):
        self.index, self.label = index, label
        self._cond = threading.Condition()
        self._frame, self._seq, self._ts = None, 0, 0.0
        self._want = None
        self._thread = None
        self._stop = threading.Event()

    def start(self, width, height, fps):
        if self._thread and self._thread.is_alive():
            if self._want == (width, height, fps):
                return
            self.stop()
        self._want = (width, height, fps)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(self._stop,), daemon=True, name="camera")
        self._thread.start()

    @property
    def running(self):
        return bool(self._thread and self._thread.is_alive())

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(5)
            self._thread = None
        with self._cond:
            self._frame = None
            self._cond.notify_all()

    def _open(self):
        cv2 = _cv2()
        w, h, fps = self._want
        cap = cv2.VideoCapture(self.index, _capture_api(cv2))
        if not cap.isOpened():
            cap.release()
            cap = cv2.VideoCapture(self.index)
            if not cap.isOpened():
                cap.release()
                return None
        # MJPG lets most USB webcams deliver 720p/1080p at 30 fps; the raw formats often top out at 5-10 fps.
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
        cap.set(cv2.CAP_PROP_FPS, fps)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        return cap

    def _run(self, stop):
        cv2 = _cv2()
        cap, fails, warned = None, 0, False
        while not stop.is_set():
            if cap is None:
                cap = self._open()
                if cap is None:
                    if not warned:
                        if "obs virtual camera" in self.label.lower():
                            log("OBS Virtual Camera gives no picture yet: open OBS on this computer and click "
                                "Start Virtual Camera. Waiting...")
                        else:
                            log(f"Can't open {self.label}. Is another app using it? Retrying...")
                        warned = True
                    stop.wait(2)
                    continue
                w, h = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
                log(f"Camera on: {self.label} ({w}x{h} at {cap.get(cv2.CAP_PROP_FPS):g} fps)")
                warned, fails = False, 0
            ok, img = cap.read()
            if not ok or img is None:
                fails += 1
                if fails >= 50:
                    log(f"{self.label} stopped giving pictures; reopening it.")
                    cap.release()
                    cap = None
                    stop.wait(1)
                else:
                    stop.wait(0.02)
                continue
            fails = 0
            with self._cond:
                self._frame, self._ts = img, time.perf_counter()
                self._seq += 1
                self._cond.notify_all()
        if cap is not None:
            cap.release()
            log("Camera off.")

    def wait_frame(self, after_seq, timeout):
        """Block until there is a frame newer than after_seq. Returns (seq, timestamp, frame) or (after_seq, 0, None)."""
        with self._cond:
            self._cond.wait_for(lambda: self._frame is not None and self._seq != after_seq, timeout)
            if self._frame is None or self._seq == after_seq:
                return after_seq, 0.0, None
            return self._seq, self._ts, self._frame


class TestPatternSource:
    """Stands in for a camera: colour bars with a moving block, for testing without a webcam."""

    label = "test pattern"

    def __init__(self):
        self._want = None
        self._seq = 0
        self._next = 0.0
        self._t0 = time.perf_counter()

    def start(self, width, height, fps):
        self._want = (width, height, fps)

    running = property(lambda self: self._want is not None)

    def stop(self):
        self._want = None

    def wait_frame(self, after_seq, timeout):
        if self._want is None:
            time.sleep(min(timeout, 0.1))
            return after_seq, 0.0, None
        w, h, fps = self._want
        now = time.perf_counter()
        if self._next > now:
            time.sleep(self._next - now)
        now = time.perf_counter()
        self._next = max(self._next + 1.0 / fps, now)
        self._seq += 1
        return self._seq, now, np.ascontiguousarray(test_pattern(w, h, now - self._t0)[:, :, ::-1])


def fit_frame(img, width, height, mirror=False):
    """Centre-crop to the target shape (no stretching), then scale."""
    fh, fw = img.shape[:2]
    if (fw, fh) != (width, height):
        cv2 = _cv2()
        if fw * height > fh * width:  # wider than the target: trim the sides
            nw = fh * width // height
            x = (fw - nw) // 2
            img = img[:, x:x + nw]
        elif fw * height < fh * width:  # taller: trim top and bottom
            nh = fw * height // width
            y = (fh - nh) // 2
            img = img[y:y + nh]
        interp = cv2.INTER_AREA if img.shape[1] > width else cv2.INTER_LINEAR
        img = cv2.resize(np.ascontiguousarray(img), (width, height), interpolation=interp)
    if mirror:
        img = np.ascontiguousarray(img[:, ::-1])
    return img


# ---------------------------------------------------------------- encoding

# Speed modes. budget = how much queueing delay (above the normal round trip) is allowed before frames are
# skipped; kbps = share of the default bitrate (smaller frames cross the network sooner).
MODES = {
    "fastest": {"x264": "ultrafast", "intra_refresh": True, "nvenc": ("p1", "ull"), "qsv": "veryfast",
                "amf": ("ultralowlatency", "speed"), "budget": 0.06, "kbps": 0.8, "vbv": 0.25},
    "balanced": {"x264": "veryfast", "intra_refresh": False, "nvenc": ("p2", "ll"), "qsv": "faster",
                 "amf": ("lowlatency", "balanced"), "budget": 0.15, "kbps": 1.0, "vbv": 0.5},
    "quality": {"x264": "medium", "intra_refresh": False, "nvenc": ("p5", "ll"), "qsv": "medium",
                "amf": ("lowlatency", "quality"), "budget": 0.35, "kbps": 1.6, "vbv": 1.0},
}
ENCODERS = {"nvidia": "h264_nvenc", "intel": "h264_qsv", "amd": "h264_amf", "cpu": "libx264"}
ENCODER_NAMES = {"nvidia": "NVIDIA NVENC", "intel": "Intel Quick Sync", "amd": "AMD AMF", "cpu": "CPU (x264)"}
AUTO_ORDER = ("nvidia", "intel", "amd", "cpu")


def _options(kind, mode, kbps):
    m = MODES[mode]
    if kind == "cpu":
        # zerolatency: no B-frames, no look-ahead, so each frame comes out as soon as it goes in.
        o = {"preset": m["x264"], "tune": "zerolatency"}
        if m["intra_refresh"]:
            o["intra-refresh"] = "1"  # refresh in a moving stripe instead of big keyframes that stall the link
    elif kind == "nvidia":
        preset, tune = m["nvenc"]
        o = {"preset": preset, "tune": tune, "zerolatency": "1", "delay": "0", "rc": "cbr"}
    elif kind == "intel":
        o = {"preset": m["qsv"], "async_depth": "1", "look_ahead": "0"}
    else:
        usage, quality = m["amf"]
        o = {"usage": usage, "quality": quality, "rc": "cbr"}
    o.update({"bf": "0", "maxrate": f"{kbps}k", "bufsize": f"{max(int(kbps * m['vbv']), 100)}k"})
    return o


class H264Encoder:
    def __init__(self, kind, width, height, fps, kbps, mode):
        c = av.CodecContext.create(ENCODERS[kind], "w")
        c.width, c.height = width, height
        self.pix_fmt = c.pix_fmt = "yuv420p" if kind in ("cpu", "nvidia") else "nv12"
        c.framerate = Fraction(fps, 1)
        c.time_base = Fraction(1, 1000)
        c.bit_rate = kbps * 1000
        c.gop_size = fps if MODES[mode]["intra_refresh"] else fps * 2
        c.options = _options(kind, mode, kbps)
        self.ctx, self.kind, self.kbps = c, kind, kbps
        self._last_pts = -1

    def encode(self, bgr, pts_ms):
        pts = max(int(pts_ms), self._last_pts + 1)
        self._last_pts = pts
        frame = av.VideoFrame.from_ndarray(bgr, format="bgr24").reformat(format=self.pix_fmt)
        frame.pts = pts
        frame.time_base = self.ctx.time_base
        return [bytes(p) for p in self.ctx.encode(frame)]


def probe_encoder(kind, width, height, fps, kbps, mode):
    """True when this encoder opens here and returns every frame straight away (no built-in delay)."""
    try:
        enc = H264Encoder(kind, width, height, fps, kbps, mode)
        img = np.zeros((height, width, 3), np.uint8)
        for i in range(3):
            img[:, :, 1] = 40 * i
            if not enc.encode(img, i * 33):
                return False
        return True
    except Exception:
        return False


def pick_encoder(choice, width, height, fps, kbps, mode):
    """The first encoder that works, in the order of AUTO_ORDER (or just the one asked for, then the CPU)."""
    kinds = AUTO_ORDER if choice == "auto" else (choice, "cpu")
    for kind in kinds:
        if kind == "cpu" or probe_encoder(kind, width, height, fps, kbps, mode):
            if choice not in ("auto", kind):
                log(f"{ENCODER_NAMES[choice]} isn't available on this computer; using {ENCODER_NAMES[kind]}.")
            return kind
    return "cpu"


# ---------------------------------------------------------------- streaming

class Stream:
    """One connection's worth of streaming: pacing, congestion control, bitrate adaptation, stats."""

    def __init__(self, ch, camera, size, fps, kbps, mode, encoder, mirror, sound=None, sound_kbps=64):
        self.ch, self.camera = ch, camera
        self.sound = sound  # an audio source, or None for picture only
        self.sound_enc = A.OpusEncoder(sound_kbps) if sound else None
        self.sound_seq = self.sound_dropped = 0
        self.loop = None
        self.closed = False
        self.width, self.height = size
        self.fps = fps
        self.target_kbps = self.kbps = kbps
        self.mode, self.kind, self.mirror = mode, encoder, mirror
        # Sound waits in the same queue as the picture, so with sound on the picture may not queue for long.
        self.budget = min(MODES[mode]["budget"], SOUND_BUDGET) if sound else MODES[mode]["budget"]
        self.inflight = OrderedDict()  # seq -> time sent
        self.rtts = deque()  # (time, rtt)
        self.last_heard = time.perf_counter()
        self.pool = ThreadPoolExecutor(1, thread_name_prefix="encode")
        self.encoder = None
        self.t0 = time.perf_counter()
        self.win_start = self.calm_since = self.t0
        self.win_sent = self.win_skipped = 0
        self.rep_start, self.rep_frames, self.rep_bytes = self.t0, 0, 0
        self.skipped_total = 0

    async def run(self):
        self.loop = asyncio.get_running_loop()
        reader = asyncio.ensure_future(self._read())
        if self.sound:
            self.sound.sink = self._on_sound
            self.sound.start()
        try:
            await self._send_loop(reader)
        finally:
            self.closed = True
            if self.sound and self.sound.sink == self._on_sound:
                self.sound.sink = None
            reader.cancel()
            try:
                await reader
            except BaseException:
                pass
            self.pool.shutdown(wait=False)

    async def _read(self):
        while True:
            mtype, body = await self.ch.recv()
            now = time.perf_counter()
            self.last_heard = now
            if mtype == P.ACK and len(body) >= 4:
                (seq,) = struct.unpack(">I", body[:4])
                sent = None
                while self.inflight and next(iter(self.inflight)) <= seq:
                    s, t = self.inflight.popitem(last=False)
                    if s == seq:
                        sent = t
                if sent is not None:
                    self.rtts.append((now, now - sent))
            elif mtype == P.BYE:
                try:
                    reason = json.loads(body).get("reason", "")
                except ValueError:
                    reason = ""
                raise Replaced(reason or "another sender took over")

    def _on_sound(self, pcm):
        """Called by the sound source's thread with each 10 ms of sound: encode it there, send it from the loop."""
        if self.closed:
            return
        try:
            packets = self.sound_enc.encode(pcm)
            self.loop.call_soon_threadsafe(self._send_sound, packets)
        except RuntimeError:
            pass  # the event loop has already closed

    def _send_sound(self, packets):
        if self.closed:
            return
        transport = self.ch.writer.transport
        if transport is None or transport.is_closing():
            return
        if transport.get_write_buffer_size() > 512 * 1024:
            self.sound_dropped += 1  # the connection is stuck; old sound is worse than none
            return
        for data in packets:
            self.sound_seq = (self.sound_seq + 1) & 0xFFFFFFFF
            self.ch.send(P.AUDIO, struct.pack(">I", self.sound_seq) + data)

    def _base_rtt(self, now):
        while self.rtts and now - self.rtts[0][0] > 30:
            self.rtts.popleft()
        return min(r for _, r in self.rtts) if self.rtts else 0.4

    def _congested(self, now):
        if not self.inflight:
            return False
        if len(self.inflight) >= 60:
            return True
        oldest = next(iter(self.inflight.values()))
        return now - oldest > self._base_rtt(now) + self.budget

    def _encode(self, img, ts):
        if self.encoder is None or self.encoder.kbps != self.kbps:
            self.encoder = H264Encoder(self.kind, self.width, self.height, self.fps, self.kbps, self.mode)
        img = fit_frame(img, self.width, self.height, self.mirror)
        try:
            return self.encoder.encode(img, (ts - self.t0) * 1000)
        except Exception as e:
            if self.kind == "cpu":
                raise
            log(f"{ENCODER_NAMES[self.kind]} failed ({e}); switching to the CPU encoder.")
            self.kind = "cpu"
            self.encoder = H264Encoder("cpu", self.width, self.height, self.fps, self.kbps, self.mode)
            return self.encoder.encode(img, (ts - self.t0) * 1000)

    def _adapt(self, now):
        if now - self.win_start < 2:
            return
        total = self.win_sent + self.win_skipped
        if total and self.win_skipped / total > 0.1:
            self.calm_since = now
            if self.kbps > MIN_KBPS:
                self.kbps = max(MIN_KBPS, int(self.kbps * 0.7))
                log(f"Network is struggling; lowering quality to {self.kbps} kbit/s.")
        elif self.win_skipped:
            self.calm_since = now
        elif self.kbps < self.target_kbps and now - self.calm_since > 8:
            self.kbps = min(self.target_kbps, int(self.kbps * 1.25))
            self.calm_since = now
        self.win_start, self.win_sent, self.win_skipped = now, 0, 0

    def _report(self, now):
        span = now - self.rep_start
        if span < 1:
            return
        fps = self.rep_frames / span
        mbps = self.rep_bytes * 8 / span / 1e6
        rtt = self._base_rtt(now) * 1000 if self.rtts else 0
        sound = ""
        if self.sound:
            db = self.sound.peak_db()
            sound = "  sound silent" if db is None else f"  sound {db:3.0f} dB"
        status(f"Live {self.width}x{self.height} {fps:4.1f} fps {mbps:4.2f} Mbit/s  delay {rtt:3.0f} ms  "
               f"{self.kbps} kbit/s  skipped {self.skipped_total}{sound}")
        self.rep_start, self.rep_frames, self.rep_bytes = now, 0, 0

    async def _send_loop(self, reader):
        loop = asyncio.get_running_loop()
        interval = 1.0 / self.fps
        next_due, cam_seq, seq, last_ping = 0.0, 0, 0, 0.0
        while True:
            if reader.done():
                reader.result()  # re-raises whatever ended the reader
                raise ConnectionError("the receiver closed the connection")
            now = time.perf_counter()
            if now - self.last_heard > 8:
                raise ConnectionError("the receiver stopped answering")
            if now - last_ping > 2:
                self.ch.send(P.PING)
                last_ping = now
                await asyncio.wait_for(self.ch.drain(), 10)

            cam_seq_new, ts, img = await loop.run_in_executor(None, self.camera.wait_frame, cam_seq, 0.5)
            if img is None:
                continue
            cam_seq = cam_seq_new
            now = time.perf_counter()
            if now < next_due - 0.3 * interval:
                continue  # the camera runs faster than the virtual camera: drop the extra frames
            next_due = max(next_due, now - interval) + interval
            if self._congested(now):
                self.win_skipped += 1
                self.skipped_total += 1
                self._adapt(now)
                continue

            packets = await loop.run_in_executor(self.pool, self._encode, img, ts)
            sent_at = time.perf_counter()
            for data in packets:
                seq = (seq + 1) & 0xFFFFFFFF
                self.ch.send(P.VIDEO, struct.pack(">I", seq) + data)
                self.inflight[seq] = sent_at
                self.rep_bytes += len(data)
            self.win_sent += 1
            self.rep_frames += 1
            await asyncio.wait_for(self.ch.drain(), 10)
            self._adapt(sent_at)
            self._report(sent_at)


def send_size(width, height, scale):
    """The picture size to send: the virtual camera's size times scale, rounded to even numbers."""
    if scale >= 1:
        return width, height
    return max(160, round(width * scale / 2) * 2), max(90, round(height * scale / 2) * 2)


class Sender:
    def __init__(self, host, port, password, camera, kbps=None, mode="balanced", encoder="auto", scale=1.0,
                 mirror=False, on_connected=None, sound=None, sound_kbps=None):
        if mode not in MODES:
            raise ValueError(f"mode must be one of {', '.join(MODES)}")
        if encoder != "auto" and encoder not in ENCODERS:
            raise ValueError(f"encoder must be auto or one of {', '.join(ENCODERS)}")
        self.host, self.port, self.password = host, port, password
        self.camera, self.kbps, self.mirror = camera, kbps, mirror
        self.mode, self.encoder, self.scale = mode, encoder, scale
        self.on_connected = on_connected
        self.sound = sound
        self.sound_kbps = sound_kbps or A.MODES[mode]["kbps"]
        self._told_no_sound = False
        self.key_cache = {}
        self.connected = False
        self._picked = {}  # (w, h, fps) -> encoder kind

    async def run(self):
        """Stream until stopped. Reconnects by itself; returns an exit code when it can't go on."""
        backoff, down_since = 1.0, None
        while True:
            self.connected = False
            try:
                await self._session()
            except P.AuthError as e:
                if e.status == P.LOCKED:
                    log(f"Sign-in refused: {e}. Waiting a minute.")
                    await asyncio.sleep(60)
                    continue
                log(f"Sign-in failed: {e}.")
                self._stop_sources()
                return 2
            except Replaced as e:
                log(f"Stopped: {e}.")
                self._stop_sources()
                return 0
            except P.ProtocolError as e:
                log(f"Connection failed: {e}.")
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError) as e:
                if self.connected:
                    log(f"Disconnected: {describe(e)}. Reconnecting...")
                else:
                    log(f"Can't connect to {self.host}:{self.port}: {describe(e)}. Retrying...")
            now = time.perf_counter()
            if self.connected:
                backoff, down_since = 1.0, None
            down_since = down_since or now
            if now - down_since > 20:
                self._stop_sources()  # don't keep the camera light (or the microphone) on while nothing is sent
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 10.0)

    def _stop_sources(self):
        if self.camera.running:
            self.camera.stop()
        if self.sound and self.sound.running:
            self.sound.stop()

    async def _session(self):
        reader, writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), 10)
        P.tune_socket(writer, sndbuf=256 * 1024)
        try:
            ch = await P.client_handshake(reader, writer, self.password, self.key_cache)
            mtype, body = await asyncio.wait_for(ch.recv(), 10)
            if mtype != P.HELLO:
                raise P.ProtocolError("unexpected first message")
            hello = json.loads(body)
            w, h, fps = int(hello["width"]), int(hello["height"]), int(hello["fps"])
            size = send_size(w, h, self.scale)
            kbps = self.kbps or int(default_kbps(*size, fps) * MODES[self.mode]["kbps"])
            key = (size, fps)
            if key not in self._picked:
                self._picked[key] = await asyncio.get_running_loop().run_in_executor(
                    None, pick_encoder, self.encoder, size[0], size[1], fps, kbps, self.mode)
            kind = self._picked[key]
            self.connected = True
            log(f"Connected to {self.host}: camera \"{hello.get('device')}\" {w}x{h} at {fps} fps.")
            log(f"Sending {size[0]}x{size[1]}, mode {self.mode}, encoder {ENCODER_NAMES[kind]}, "
                f"up to {kbps} kbit/s.")
            remote_mic = (hello.get("audio") or {}).get("microphone")
            sound = self.sound if remote_mic else None
            if self.sound and not remote_mic and not self._told_no_sound:
                reason = hello.get("no_audio") or "its receiver is older than version 1.2"
                hint = (" Install VB-CABLE there (check-camera.bat on the VPS says how), then restart the receiver."
                        if "cable" in reason else "")
                log(f"The VPS has no virtual microphone ({reason}), so only the picture is sent.{hint}")
                self._told_no_sound = True
            if self.on_connected:
                self.on_connected()
            stream = Stream(ch, self.camera, size, fps, kbps, self.mode, kind, self.mirror, sound, self.sound_kbps)
            info = {"camera": self.camera.label, "kbps": kbps, "mode": self.mode, "encoder": ENCODER_NAMES[kind],
                    "size": list(size)}
            if sound:
                log(f"Sound: {sound.label} -> \"{remote_mic}\" on the VPS, {self.sound_kbps} kbit/s.")
                info["audio"] = {"source": sound.label, "kbps": self.sound_kbps,
                                 "buffer_ms": A.MODES[self.mode]["buffer_ms"],
                                 "extradata": stream.sound_enc.extradata.hex()}
            ch.send(P.INFO, json.dumps(info).encode())
            self.camera.start(size[0], size[1], fps)
            await stream.run()
        finally:
            writer.close()
