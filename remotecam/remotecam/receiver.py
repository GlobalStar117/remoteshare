"""Receiver: runs on the VPS. Opens a virtual camera device and shows the sender's stream on it.

Meeting apps (Zoom, Teams, Meet in a browser, ...) see the virtual camera as an ordinary webcam. It is fed at a steady
frame rate whether or not a sender is connected; without one it shows black, or the test pattern with --test.
The sender's sound, if it sends any, is played into a virtual audio cable (audio.py), which meeting apps see as a
microphone.
"""
import asyncio
import json
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor

import av
import numpy as np

from . import __version__
from . import audio as A
from . import protocol as P
from .util import describe, log, status, test_pattern


def camera_help(backend=None):
    """What to install when the virtual camera can't be opened."""
    if sys.platform == "win32":
        if backend == "unitycapture":
            return ("Install the Unity Capture driver (github.com/schellingb/UnityCapture, run Install.bat as "
                    "administrator), or leave out --backend to use OBS.")
        return ("Install OBS Studio from https://obsproject.com. Its installer adds the \"OBS Virtual Camera\" "
                "device; OBS itself never needs to run (on a VPS without a graphics card it may not even start, "
                "which is fine). If OBS is already installed, run its installer again, then try again.\n"
                "Without OBS: install the Unity Capture driver (github.com/schellingb/UnityCapture) and add "
                "--backend unitycapture.")
    if sys.platform == "darwin":
        return ("Install OBS Studio 30 or newer from https://obsproject.com, open it once and click "
                "\"Start Virtual Camera\" so macOS installs the camera extension, then close OBS and try again.")
    return ("Load the v4l2loopback module:\n"
            "    sudo apt install v4l2loopback-dkms      (or your distribution's package)\n"
            "    sudo modprobe v4l2loopback devices=1 exclusive_caps=1 card_label=\"RemoteCam\"\n"
            "exclusive_caps=1 is needed for Chrome and other browsers to list the camera.")


class VirtualCamera:
    """Feeds a virtual camera from a background thread.

    A new picture goes to the device the moment show() gets it, instead of waiting for the next tick of a fixed
    frame clock (that wait cost half a frame, about 17 ms at 30 fps, on average). When nothing new arrives within
    one frame interval the current picture is repeated, because meeting apps expect a camera that never pauses.

    Pictures are kept in the device's own pixel format (NV12 for OBS), so nothing is converted twice.
    """

    def __init__(self, width, height, fps, backend=None, device=None, test=False, sink=None):
        self.width, self.height, self.fps = width, height, fps
        self.backend, self.device_hint, self.test = backend, device, test
        self.device = None
        self.pix_fmt = "yuv420p"  # PyAV name of the format show() expects; set when the device opens
        self.error = None
        self._sink = sink
        self._frame = None
        self._fresh = False
        self._cond = threading.Condition()
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread = None

    @property
    def frame(self):
        return self._frame

    def show(self, img):
        """Put a picture (in self.pix_fmt, as a flat or (h*3/2, w) array) on the camera now. None shows idle."""
        with self._cond:
            self._frame, self._fresh = img, True
            self._cond.notify()

    def clear(self):
        self.show(None)

    def start(self, timeout=20):
        self._thread = threading.Thread(target=self._run, daemon=True, name="virtual-camera")
        self._thread.start()
        if not self._ready.wait(timeout):
            raise RuntimeError("the virtual camera did not start in time")
        if self.error:
            raise self.error

    def stop(self):
        self._stop.set()
        with self._cond:
            self._cond.notify()
        if self._thread:
            self._thread.join(3)

    def _open(self):
        if self._sink:
            cam = self._sink(self.width, self.height, self.fps)
            return cam, getattr(cam, "pix_fmt", "yuv420p")
        import pyvirtualcam
        pf = pyvirtualcam.PixelFormat
        # Always one named backend: if OBS's camera is busy, saying so beats quietly feeding another virtual
        # camera that the meeting app isn't watching.
        backend = self.backend or ("v4l2loopback" if sys.platform.startswith("linux") else "obs")
        kw = dict(backend=backend, device=self.device_hint, print_fps=False)
        try:
            cam = pyvirtualcam.Camera(self.width, self.height, self.fps, fmt=pf.NV12, **kw)
        except RuntimeError as e:
            if backend == "obs" and "could not be started" in str(e):
                raise RuntimeError("OBS Virtual Camera is already in use. Stop it in OBS (Stop Virtual Camera), "
                                   "or close the other RemoteCam receiver, then try again.") from None
            raise
        if cam.native_fmt == pf.NV12:
            return cam, "nv12"  # OBS: frames go in untouched
        cam.close()  # another native format (Unity Capture: RGBA): I420 is the cheapest to hand over
        return pyvirtualcam.Camera(self.width, self.height, self.fps, fmt=pf.I420, **kw), "yuv420p"

    def _idle(self, t):
        if self.test:
            rgb = test_pattern(self.width, self.height, t)
            return av.VideoFrame.from_ndarray(rgb, format="rgb24").reformat(format=self.pix_fmt).to_ndarray()
        if self._black is None:
            self._black = np.full((self.height * 3 // 2, self.width), 128, np.uint8)
            self._black[:self.height] = 16  # video black
        return self._black

    def _run(self):
        try:
            cam, self.pix_fmt = self._open()
        except Exception as e:
            self.error = e
            self._ready.set()
            return
        self.device = cam.device
        self._black = None
        self._ready.set()
        t0 = time.perf_counter()
        interval = 1.0 / self.fps
        try:
            while not self._stop.is_set():
                with self._cond:
                    self._cond.wait_for(lambda: self._fresh or self._stop.is_set(), interval)
                    f, self._fresh = self._frame, False
                if self._stop.is_set():
                    break
                cam.send(self._idle(time.perf_counter() - t0) if f is None else f)
        except Exception as e:
            log(f"The virtual camera stopped: {e}")
        finally:
            cam.close()


class H264Decoder:
    def __init__(self, width, height, pix_fmt="yuv420p"):
        self.width, self.height, self.pix_fmt = width, height, pix_fmt
        self.ctx = av.CodecContext.create("h264", "r")
        self.ctx.options = {"flags": "low_delay"}
        try:
            self.ctx.thread_type = "SLICE"  # frame threading would hold pictures back by several frames
        except Exception:
            pass
        self.errors = 0

    def decode(self, data):
        """One access unit in; the newest picture out, at the camera's size and pixel format, or None."""
        try:
            frames = self.ctx.decode(av.Packet(data))
        except av.error.FFmpegError:
            self.errors += 1
            return None
        if not frames:
            return None
        # A no-op when the sender already sends the camera's size and the format matches.
        return frames[-1].reformat(width=self.width, height=self.height, format=self.pix_fmt).to_ndarray()


def to_rgb(img, width, height, pix_fmt):
    """Turn a picture in the camera's format back into RGB (for tests and checks)."""
    arr = np.asarray(img).reshape(height * 3 // 2, width)
    return av.VideoFrame.from_ndarray(arr, format=pix_fmt).to_ndarray(format="rgb24")


class _Session:
    def __init__(self, ch, ip):
        self.ch, self.ip = ch, ip
        self.replaced = False

    def replace(self):
        self.replaced = True
        try:
            self.ch.send(P.BYE, json.dumps({"reason": "another sender connected to the receiver"}).encode())
        except Exception:
            pass
        self.ch.close()


class Receiver:
    def __init__(self, vcam, key, salt, iterations, port=P.DEFAULT_PORT, bind=None, sound=None,
                 no_sound_reason="it has no virtual audio cable"):
        self.vcam = vcam
        self.sound = sound  # an audio.AudioOutput, or None when this VPS has no virtual microphone
        self.no_sound_reason = no_sound_reason  # told to the sender when sound is None
        self.key, self.salt, self.iterations = key, salt, iterations
        self.port, self.bind = port, bind
        self.current = None
        self._fails = {}
        self._locked_until = {}
        self._pool = ThreadPoolExecutor(1, thread_name_prefix="decode")
        self.server = None

    async def start(self):
        self.server = await asyncio.start_server(self._handle, host=self.bind, port=self.port)
        return self.server.sockets[0].getsockname()[1]

    async def serve(self):
        if self.server is None:
            await self.start()
        async with self.server:
            await self.server.serve_forever()

    def _locked(self, ip):
        return self._locked_until.get(ip, 0) > time.perf_counter()

    def _failed(self, ip):
        now = time.perf_counter()
        q = self._fails.setdefault(ip, deque())
        q.append(now)
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= 5:
            q.clear()
            self._locked_until[ip] = now + 60
            log(f"Too many wrong passwords from {ip}; ignoring it for a minute.")

    async def _handle(self, reader, writer):
        peer = writer.get_extra_info("peername")
        ip = peer[0] if peer else "?"
        P.tune_socket(writer)
        try:
            ch = await P.server_handshake(reader, writer, self.salt, self.iterations, self.key,
                                          locked=self._locked(ip))
        except P.AuthError as e:
            if e.status == P.BAD_PASSWORD:
                log(f"Wrong password from {ip}.")
                self._failed(ip)
            writer.close()
            return
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, OSError, P.ProtocolError):
            writer.close()  # port scanners and stray connections: nothing worth logging
            return

        session = _Session(ch, ip)
        old, self.current = self.current, session
        if old:
            log(f"New sender from {ip}; disconnecting the one from {old.ip}.")
            old.replace()
        try:
            await self._stream(session)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, OSError, P.ProtocolError, ValueError) as e:
            if not session.replaced:
                log(f"Sender {ip} disconnected: {describe(e)}.")
        finally:
            if self.current is session:
                self.current = None
                self.vcam.clear()
                if self.sound:
                    self.sound.playout.reset()  # silence
            ch.close()

    async def _stream(self, s):
        loop = asyncio.get_running_loop()
        ch, vcam = s.ch, self.vcam
        out = self.sound
        audio = {"device": out.device, "microphone": out.microphone} if out else None
        ch.send(P.HELLO, json.dumps({"width": vcam.width, "height": vcam.height, "fps": vcam.fps,
                                     "device": vcam.device, "version": __version__, "audio": audio,
                                     "no_audio": None if out else self.no_sound_reason}).encode())
        await ch.drain()
        log(f"Sender connected from {s.ip}.")
        decoder = H264Decoder(vcam.width, vcam.height, vcam.pix_fmt)
        sound_decoder = None
        rep_start, rep_frames, rep_bytes = time.perf_counter(), 0, 0
        while not s.replaced:
            mtype, body = await asyncio.wait_for(ch.recv(), 10)
            if mtype == P.VIDEO and len(body) > 4:
                img = await loop.run_in_executor(self._pool, decoder.decode, body[4:])
                if s.replaced:
                    break
                if img is not None:
                    vcam.show(img)
                    rep_frames += 1
                rep_bytes += len(body)
                ch.send(P.ACK, body[:4])
                await asyncio.wait_for(ch.drain(), 10)
            elif mtype == P.AUDIO and len(body) > 4:
                if sound_decoder is not None:
                    pcm = sound_decoder.decode(body[4:])  # about 0.05 ms: no need for another thread
                    if pcm is not None and not s.replaced:
                        out.playout.push(pcm)
                rep_bytes += len(body)
            elif mtype == P.PING:
                ch.send(P.PONG, body)
            elif mtype == P.INFO:
                info = json.loads(body)
                size = "x".join(str(v) for v in info.get("size") or ())
                sound = info.get("audio")
                log(f"Sender: {info.get('camera')}, {size} {info.get('mode', '')}, {info.get('encoder', '')}, "
                    f"up to {info.get('kbps')} kbit/s" +
                    (f"; sound from {sound.get('source')}." if sound and out else "; no sound."))
                if sound and out:
                    sound_decoder = A.OpusDecoder(bytes.fromhex(sound.get("extradata") or ""))
                    out.playout.set_floor(int(sound.get("buffer_ms", 25)))
                    out.playout.reset()
            now = time.perf_counter()
            if now - rep_start >= 1:
                span = now - rep_start
                buffered = f"  sound buffer {out.playout.level_ms:3.0f} ms" if sound_decoder else ""
                status(f"Receiving from {s.ip}  {rep_frames / span:4.1f} fps  "
                       f"{rep_bytes * 8 / span / 1e6:4.2f} Mbit/s{buffered}")
                rep_start, rep_frames, rep_bytes = now, 0, 0
