"""RemoteCam tests: protocol, sign-in, and a full sender -> receiver stream on localhost (no camera or OBS needed).

    .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("REMOTECAM_HOME", tempfile.mkdtemp(prefix="remotecam-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402

from remotecam import audio as A  # noqa: E402
from remotecam import protocol as P  # noqa: E402
from remotecam import sender as S  # noqa: E402
from remotecam.receiver import H264Decoder, Receiver, VirtualCamera, to_rgb  # noqa: E402
from remotecam.util import parse_server, test_pattern  # noqa: E402

SALT = bytes(range(16))
PASSWORD = "abcd-efgh-jkmn"


class FakeSink:
    """Stands in for pyvirtualcam.Camera and keeps the frames it is given."""

    device = "Fake Camera"

    def __init__(self, width, height, fps):
        self.fps = fps
        self.frames = []

    def send(self, frame):
        self.frames.append(frame)
        del self.frames[:-5]

    def sleep_until_next_frame(self):
        time.sleep(1 / self.fps)

    def close(self):
        pass


async def _pair(server_password, client_password, locked=False):
    key = P.derive_key(server_password, SALT, P.ITERATIONS)
    result = {}
    done = asyncio.Event()

    async def handle(reader, writer):
        try:
            result["server"] = await P.server_handshake(reader, writer, SALT, P.ITERATIONS, key, locked=locked,
                                                        fail_delay=0)
        except Exception as e:
            result["server"] = e
        done.set()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        client = await P.client_handshake(reader, writer, client_password)
    except Exception as e:
        client = e
    await done.wait()
    return server, client, result["server"]


class ProtocolTest(unittest.TestCase):
    def test_messages_both_ways(self):
        async def run():
            server, client, srv = await _pair(PASSWORD, PASSWORD)
            self.assertIsInstance(client, P.Channel)
            self.assertIsInstance(srv, P.Channel)
            client.send(P.VIDEO, b"\x00\x00\x00\x01frame")
            client.send(P.PING, b"x")
            await client.drain()
            self.assertEqual(await srv.recv(), (P.VIDEO, b"\x00\x00\x00\x01frame"))
            self.assertEqual(await srv.recv(), (P.PING, b"x"))
            srv.send(P.ACK, b"\x00\x00\x00\x01")
            await srv.drain()
            self.assertEqual(await client.recv(), (P.ACK, b"\x00\x00\x00\x01"))
            client.close()
            srv.close()
            server.close()
        asyncio.run(run())

    def test_wrong_password(self):
        async def run():
            server, client, srv = await _pair(PASSWORD, "wrong-password")
            self.assertIsInstance(client, P.AuthError)
            self.assertEqual(client.status, P.BAD_PASSWORD)
            self.assertIsInstance(srv, P.AuthError)
            server.close()
            await asyncio.sleep(0.1)
        asyncio.run(run())

    def test_locked_out_even_with_right_password(self):
        async def run():
            server, client, srv = await _pair(PASSWORD, PASSWORD, locked=True)
            self.assertIsInstance(client, P.AuthError)
            self.assertEqual(client.status, P.LOCKED)
            server.close()
            await asyncio.sleep(0.1)
        asyncio.run(run())

    def test_tampered_message_is_rejected(self):
        async def run():
            server, client, srv = await _pair(PASSWORD, PASSWORD)
            # Write a message with a flipped byte straight to the socket.
            nonce = client._tx_n.to_bytes(12, "big")
            ct = bytearray(client._tx.encrypt(nonce, bytes((P.VIDEO,)) + b"hello", None))
            ct[3] ^= 1
            client.writer.write(len(ct).to_bytes(4, "big") + bytes(ct))
            await client.drain()
            with self.assertRaises(P.ProtocolError):
                await srv.recv()
            client.close()
            srv.close()
            server.close()
            await asyncio.sleep(0.1)  # let the sockets finish closing before the loop ends
        asyncio.run(run())

    def test_weak_iterations_refused(self):
        async def run():
            async def fake_server(reader, writer):
                await reader.readexactly(len(P.MAGIC) + 16)
                writer.write(P.MAGIC + SALT + (1).to_bytes(4, "big") + bytes(16))
                await writer.drain()
                await asyncio.sleep(1)
                writer.close()
            server = await asyncio.start_server(fake_server, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            with self.assertRaises(P.ProtocolError):
                await P.client_handshake(reader, writer, PASSWORD)
            writer.close()
            server.close()
        asyncio.run(run())


class HelpersTest(unittest.TestCase):
    def test_parse_server(self):
        self.assertEqual(parse_server("vps.example.com", 8790), ("vps.example.com", 8790))
        self.assertEqual(parse_server("203.0.113.5:9000", 8790), ("203.0.113.5", 9000))
        self.assertEqual(parse_server("[2001:db8::1]:9000", 8790), ("2001:db8::1", 9000))
        self.assertEqual(parse_server("http://vps.example.com/", 8790), ("vps.example.com", 8790))

    def test_fit_frame_crops_instead_of_stretching(self):
        img = np.zeros((480, 640, 3), np.uint8)  # 4:3
        img[:60] = 255  # a band at the top that a 16:9 crop must cut off
        out = S.fit_frame(img, 1280, 720)
        self.assertEqual(out.shape, (720, 1280, 3))
        self.assertLess(out[:10].mean(), 1)

    def test_encode_decode_round_trip_every_mode(self):
        for mode in S.MODES:
            for pix_fmt in ("yuv420p", "nv12"):
                with self.subTest(mode=mode, pix_fmt=pix_fmt):
                    enc = S.H264Encoder("cpu", 640, 360, 30, 1500, mode)
                    dec = H264Decoder(640, 360, pix_fmt)
                    out = None
                    for i in range(10):
                        rgb = test_pattern(640, 360, i / 30)
                        packets = enc.encode(np.ascontiguousarray(rgb[:, :, ::-1]), i * 33)
                        self.assertEqual(len(packets), 1, "the encoder held a frame back")
                        out = dec.decode(packets[0])
                        self.assertIsNotNone(out, "the decoder held a frame back")
                    self.assertEqual(out.size, 640 * 360 * 3 // 2)
                    back = to_rgb(out, 640, 360, pix_fmt)
                    self.assertLess(np.abs(back[:60].astype(int) - rgb[:60].astype(int)).mean(), 12)

    def test_decoder_scales_a_smaller_picture_up(self):
        enc = S.H264Encoder("cpu", 320, 180, 30, 800, "balanced")
        dec = H264Decoder(640, 360, "nv12")
        rgb = test_pattern(320, 180, 0)
        out = dec.decode(enc.encode(np.ascontiguousarray(rgb[:, :, ::-1]), 0)[0])
        self.assertEqual(out.size, 640 * 360 * 3 // 2)

    def test_encoder_choice(self):
        self.assertEqual(S.pick_encoder("cpu", 640, 360, 30, 1500, "balanced"), "cpu")
        self.assertIn(S.pick_encoder("auto", 640, 360, 30, 1500, "fastest"), S.ENCODERS)
        self.assertEqual(S.send_size(1280, 720, 0.5), (640, 360))
        self.assertEqual(S.send_size(1280, 720, 0.75), (960, 540))
        self.assertEqual(S.send_size(1280, 720, 1.0), (1280, 720))

    def test_new_picture_reaches_the_camera_without_waiting_for_a_tick(self):
        sink = FakeSink(640, 360, 2)  # a 2 fps camera: a fixed clock would make a picture wait up to 500 ms
        vcam = VirtualCamera(640, 360, 2, sink=lambda w, h, fps: sink)
        vcam.start()
        time.sleep(0.3)
        img = np.full(640 * 360 * 3 // 2, 77, np.uint8)
        t = time.perf_counter()
        vcam.show(img)
        while not any(f is img for f in sink.frames) and time.perf_counter() - t < 1:
            time.sleep(0.001)
        took = time.perf_counter() - t
        vcam.stop()
        self.assertLess(took, 0.05)


class SourceChoiceTest(unittest.TestCase):
    NAMES = ["USB Camera 2", "USB Camera", "Unity Video Capture", "OBS Virtual Camera"]

    def setUp(self):
        self._names = S.camera_names
        S.camera_names = lambda: list(self.NAMES)

    def tearDown(self):
        S.camera_names = self._names

    def test_default_skips_virtual_cameras(self):
        self.assertEqual(S.resolve_camera(None), (0, "USB Camera 2"))

    def test_exact_name_wins_over_partial(self):
        self.assertEqual(S.resolve_camera("USB Camera"), (1, "USB Camera"))
        self.assertEqual(S.resolve_camera("obs virtual camera"), (3, "OBS Virtual Camera"))
        self.assertEqual(S.resolve_camera("unity"), (2, "Unity Video Capture"))

    def test_menu_returns_the_chosen_source(self):
        answers = iter(["9", "x", "4"])  # out of range, not a number, then OBS Virtual Camera
        chosen = S.choose_source("USB Camera", ask=lambda prompt: next(answers))
        self.assertEqual(chosen, "OBS Virtual Camera")
        self.assertEqual(S.resolve_camera(chosen), (3, "OBS Virtual Camera"))

    def test_menu_enter_keeps_current_and_offers_test_pattern(self):
        self.assertEqual(S.choose_source("USB Camera", ask=lambda prompt: ""), "USB Camera")
        self.assertEqual(S.choose_source(None, ask=lambda prompt: "5"), "test")


class SoundTest(unittest.TestCase):
    MICS = [("Microphone (USB Camera)", False), ("Microphone (2- USB Audio Device)", True),
            ("CABLE Output (VB-Audio Virtual Cable)", False)]
    OUTS = [("Speakers (Realtek(R) Audio)", True), ("CABLE Input (VB-Audio Virtual Cable)", False)]

    def setUp(self):
        self._devices = A.devices
        A.devices = lambda kind: list(self.MICS if kind == "in" else self.OUTS)

    def tearDown(self):
        A.devices = self._devices

    def test_opus_round_trip(self):
        enc, dec = A.OpusEncoder(64), A.OpusDecoder(A.OpusEncoder(64).extradata)
        t = np.arange(48000)
        tone = (np.sin(2 * np.pi * 440 * t / 48000) * 12000).astype(np.int16)
        out = []
        for i in range(100):
            packets = enc.encode(tone[i * 480:(i + 1) * 480])
            self.assertEqual(len(packets), 1, "the encoder held sound back")
            self.assertLess(len(packets[0]), 200)
            pcm = dec.decode(packets[0])
            self.assertIsNotNone(pcm, "the decoder held sound back")
            out.append(pcm)
        out = np.concatenate(out).astype(float)
        ref = tone[:len(out)].astype(float)
        self.assertGreater(np.corrcoef(out[2000:], ref[2000:])[0, 1], 0.99)

    def test_choosing_the_sound_source(self):
        self.assertEqual(A.resolve_audio(None), ("mic", "Microphone (2- USB Audio Device)",
                                                 "Microphone (2- USB Audio Device)"))
        self.assertEqual(A.resolve_audio("usb camera")[1], "Microphone (USB Camera)")
        self.assertEqual(A.resolve_audio("0")[1], "Microphone (USB Camera)")
        self.assertEqual(A.resolve_audio("off")[0], "off")
        self.assertEqual(A.resolve_audio("test")[0], "test")
        with self.assertRaises(SystemExit):
            A.resolve_audio("nothing like this")
        # Menu: 1 Windows default, 2-4 the microphones, 5 test tone, 6 no sound.
        answers = iter(["7", "4"])
        self.assertEqual(A.choose_audio("default", ask=lambda p: next(answers)),
                         "CABLE Output (VB-Audio Virtual Cable)")
        self.assertEqual(A.choose_audio("Microphone (USB Camera)", ask=lambda p: ""), "Microphone (USB Camera)")
        self.assertEqual(A.choose_audio(None, ask=lambda p: "6"), "off")

    def test_virtual_cable_and_its_microphone(self):
        self.assertEqual(A.find_cable(), "CABLE Input (VB-Audio Virtual Cable)")
        self.assertEqual(A.cable_microphone("CABLE Input (VB-Audio Virtual Cable)"),
                         "CABLE Output (VB-Audio Virtual Cable)")
        self.assertEqual(A.find_cable("realtek"), "Speakers (Realtek(R) Audio)")
        self.assertFalse(A.default_output_is("CABLE Input (VB-Audio Virtual Cable)"))
        self.OUTS = [("Speakers (Realtek(R) Audio)", True)]
        with self.assertRaises(A.AudioError):
            A.find_cable()


class StartMenuTest(unittest.TestCase):
    """send asks for the video source, then the sound source, at every start; the answers are remembered."""

    def run_send(self, argv, answers):
        import builtins
        import io
        from contextlib import redirect_stdout
        from remotecam import __main__ as M
        from remotecam import util
        asked = []
        answers = iter(answers)

        async def no_connection(sender):
            return 0

        saved = (builtins.input, sys.stdin, S.camera_names, A.devices, S.Sender.run, util.CONF_DIR)

        class Console(io.StringIO):
            def isatty(self):
                return True

        home = Path(tempfile.mkdtemp(prefix="remotecam-menu-"))
        try:
            builtins.input = lambda prompt="": (asked.append(prompt), next(answers))[1]
            sys.stdin = Console()
            S.camera_names = lambda: ["USB Camera", "OBS Virtual Camera"]
            A.devices = lambda kind: [("Microphone (USB Camera)", True), ("CABLE Output (VB-Audio Virtual Cable)",
                                                                           False)]
            S.Sender.run = no_connection
            util.CONF_DIR = home
            out = io.StringIO()
            with redirect_stdout(out):
                M.main(["send", "127.0.0.1:9", "--password", PASSWORD] + argv)
            path = home / "sender.json"  # saved by the menus (a connection would save it too)
            conf = json.loads(path.read_text("utf-8")) if path.exists() else {}
            return out.getvalue(), asked, conf
        finally:
            builtins.input, sys.stdin, S.camera_names, A.devices, S.Sender.run, util.CONF_DIR = saved

    def test_video_then_sound_menu(self):
        text, asked, conf = self.run_send([], ["2", "3"])  # OBS Virtual Camera, then the VB-CABLE microphone
        self.assertEqual(len(asked), 2)
        self.assertLess(text.index("Video sources"), text.index("Sound sources"))
        self.assertEqual((conf["camera"], conf["audio"]), ("OBS Virtual Camera", "CABLE Output (VB-Audio Virtual Cable)"))
        self.assertIn("OBS Virtual Camera + CABLE Output (VB-Audio Virtual Cable) -> 127.0.0.1:9", text)

    def test_given_source_skips_its_menu(self):
        text, asked, conf = self.run_send(["--camera", "test"], ["5"])  # only the sound menu: 5 = no sound
        self.assertNotIn("Video sources", text)
        self.assertEqual((conf["camera"], conf["audio"]), ("test", "off"))
        text, asked, conf = self.run_send(["--no-choose"], [])
        self.assertEqual(asked, [])


def _play(arrivals, seconds, floor_ms=25, drift=0.0):
    """Feed a Playout 10 ms chunks (numbered, so order and gaps show) that arrive at the given times, pull 10 ms
    every 10 ms of the receiver's clock (sender clock = receiver clock * (1 + drift)) and return what it did."""
    pl = A.Playout(floor_ms=floor_ms)
    pl.reset(now=0.0)
    levels, out, i = [], [], 0
    for step in range(int(seconds * 100)):
        now = step / 100
        while i < len(arrivals) and arrivals[i] <= now:
            pl.push(np.full(480, i % 1000 + 1, np.int16))
            i += 1
        out.append(pl.pull(480, now=now))
        levels.append(pl.level_ms)
    return pl, np.array(levels), np.concatenate(out)


class PlayoutTest(unittest.TestCase):
    def test_steady_sound_passes_through_untouched(self):
        pl, levels, out = _play([k / 100 for k in range(1000)], 9)
        self.assertEqual(pl.underruns, 0)
        pulls = out.reshape(-1, 480)  # what each pull returned
        chunks = pulls[pulls.any(axis=1)][1:]  # the first one fades in
        self.assertTrue((chunks == chunks[:, :1]).all(), "sound was stretched although nothing called for it")
        self.assertTrue((np.diff(chunks[:, 0]) == 1).all(), "chunks were lost or reordered")
        self.assertLess(abs(levels[200:].mean() - 25), 6)

    def test_jitter_grows_the_cushion_then_it_shrinks_again(self):
        rng = np.random.default_rng(1)
        late = rng.exponential(0.012, 3000)  # mostly a few ms late, sometimes much more
        late[500:510] += 0.12  # one bad moment: 120 ms extra
        arrivals = np.maximum.accumulate(np.arange(3000) / 100 + late)
        pl, levels, out = _play(list(arrivals), 30)
        self.assertLessEqual(pl.underruns, 6)
        self.assertLess(levels[-500:].mean(), 120, "the delay stayed high after the network calmed down")

    def test_clock_drift_doesnt_pile_up_or_run_dry(self):
        for drift in (0.003, -0.003):  # 0.3%: far worse than real sound cards
            with self.subTest(drift=drift):
                arrivals = [k / 100 / (1 + drift) for k in range(13000)]
                pl, levels, out = _play(arrivals, 120, drift=drift)
                self.assertLessEqual(pl.underruns, 1)
                self.assertLess(levels[-3000:].max(), 85)

    def test_a_stall_then_a_burst_comes_back_down(self):
        arrivals = [k / 100 if k < 500 or k >= 540 else 5.4 for k in range(2000)]
        pl, levels, out = _play(arrivals, 20)
        self.assertGreater(levels[540:560].max(), 80)
        self.assertLess(levels[-300:].mean(), 75)


@unittest.skipUnless(sys.platform == "win32", "Windows sound check")
class SoundCheckTest(unittest.TestCase):
    """fix-audio.bat on a VPS: each usual reason for 'no virtual microphone' gets its own answer."""

    RUNNING = [{"name": "AudioEndpointBuilder", "status": "Running", "start": "Automatic"},
               {"name": "Audiosrv", "status": "Running", "start": "Automatic"}]
    CABLE_OK = [{"name": "VB-Audio Virtual Cable", "status": "OK", "code": 0, "present": True}]
    ENDPOINTS = [{"name": "CABLE Input (VB-Audio Virtual Cable)", "status": "OK", "present": True},
                 {"name": "CABLE Output (VB-Audio Virtual Cable)", "status": "OK", "present": True}]

    def check(self, state, session_in=(), session_out=(), rdp=False, admin=False, fix=False):
        import io
        from contextlib import redirect_stdout
        from remotecam import check as C
        saved = (C._sound_state, C._is_admin, C._fix_services, A.devices, A.in_remote_desktop)
        fixed = []
        try:
            C._sound_state = lambda: {"services": self.RUNNING if fixed else [], "devices": [], "endpoints": [],
                                      "store": 0, **({} if fixed else state)}
            C._is_admin = lambda: admin
            C._fix_services = lambda services: (fixed.append(1), (True, []))[1]
            A.devices = lambda kind: [(n, False) for n in (session_in if kind == "in" else session_out)]
            A.in_remote_desktop = lambda: rdp
            C._results.clear()
            out = io.StringIO()
            with redirect_stdout(out):
                code = C.run_sound(fix)
            return out.getvalue(), code, bool(fixed)
        finally:
            C._sound_state, C._is_admin, C._fix_services, A.devices, A.in_remote_desktop = saved

    def test_services_off(self):
        off = [{"name": "Audiosrv", "status": "Stopped", "start": "Disabled"}]
        text, code, fixed = self.check({"services": off})
        self.assertIn("[FAIL] The Windows Audio services are off: Audiosrv (Stopped, Disabled)", text)
        self.assertIn("Run fix-audio.bat", text)
        self.assertFalse(fixed)
        text, code, fixed = self.check({"services": off}, admin=True, fix=True)
        self.assertTrue(fixed)
        self.assertIn("[ OK ] Turned the Windows Audio services on", text)

    def test_driver_not_installed(self):
        text, code, _ = self.check({"services": self.RUNNING})
        self.assertIn("[FAIL] The VB-CABLE driver isn't installed", text)
        self.assertIn("unzip ALL of it", text)
        self.assertEqual(code, 1)

    def test_driver_error_code(self):
        bad = [{"name": "VB-Audio Virtual Cable", "status": "Error", "code": 52, "present": True}]
        text, _, _ = self.check({"services": self.RUNNING, "devices": bad})
        self.assertIn("Windows can't verify its driver's signature (code 52)", text)

    def test_remote_desktop_hides_the_cable(self):
        text, _, _ = self.check({"services": self.RUNNING, "devices": self.CABLE_OK, "endpoints": self.ENDPOINTS},
                                session_in=["Remote Audio"], session_out=["Remote Audio"], rdp=True)
        self.assertIn("[ OK ] The VB-CABLE driver is installed and working", text)
        self.assertIn("Remote Desktop hides them from this session", text)
        self.assertIn("Play on remote computer", text)
        self.assertEqual(text.count("Remote Audio\" as the microphone"), 1, "the same advice twice")

    def test_no_driver_but_remote_desktop_microphone(self):
        text, _, _ = self.check({"services": self.RUNNING}, session_in=["Remote Audio"], rdp=True)
        self.assertIn("[FAIL] The VB-CABLE driver isn't installed", text)
        self.assertIn("[WARN] Without VB-CABLE: Remote Desktop already brings your PC's microphone", text)

    def test_all_good(self):
        text, code, _ = self.check({"services": self.RUNNING, "devices": self.CABLE_OK, "endpoints": self.ENDPOINTS},
                                   session_in=["CABLE Output (VB-Audio Virtual Cable)"],
                                   session_out=["CABLE Input (VB-Audio Virtual Cable)"])
        self.assertIn("This session has the virtual microphone \"CABLE Output (VB-Audio Virtual Cable)\"", text)
        self.assertEqual(code, 0)


class BackgroundTest(unittest.TestCase):
    def test_password_options_are_not_repeated_at_sign_in(self):
        from remotecam.__main__ import _without_password_options as strip
        self.assertEqual(strip(["--size", "1920x1080", "--new-password", "--password", "abc def", "--fps", "24",
                                "--password=xyz", "--show-password"]), ["--size", "1920x1080", "--fps", "24"])

    @unittest.skipUnless(sys.platform == "win32", "Windows process check")
    def test_pid_file_identifies_this_process_only(self):
        from remotecam import background as B
        B._write_pid()
        try:
            self.assertEqual(B.running_pid(), os.getpid())
            info = json.loads(B.PID_FILE.read_text("utf-8"))
            info["started"] += 1  # same PID, different process start: a reused PID must not count
            B.PID_FILE.write_text(json.dumps(info), "utf-8")
            self.assertIsNone(B.running_pid())
        finally:
            B.PID_FILE.unlink(missing_ok=True)
        self.assertIsNone(B._process_started(2 ** 31 - 2))


class _TimedTone(A.ToneSource):
    """The test tone, noting when each beep starts."""

    def __init__(self):
        super().__init__()
        self.onsets = []
        self._was_on = False

    def _deliver(self, mono):
        on = bool(mono.any())
        if on and not self._was_on:
            self.onsets.append(time.perf_counter())
        self._was_on = on
        super()._deliver(mono)


class SoundSink:
    """Stands in for the virtual cable and notes when each beep comes out."""

    device = "Fake Microphone"

    def __init__(self):
        self.onsets, self.samples = [], []
        self._was_on = False

    def __call__(self, pcm):
        on = np.abs(pcm.astype(int)).max() > 2000
        if on and not self._was_on:
            self.onsets.append(time.perf_counter())
        self._was_on = on
        self.samples.append(pcm)
        del self.samples[:-300]


class StreamTest(unittest.TestCase):
    def test_sound_reaches_the_virtual_microphone_with_the_picture(self):
        async def run():
            vcam = VirtualCamera(640, 360, 30, sink=lambda w, h, fps: FakeSink(w, h, fps))
            vcam.start()
            mic = SoundSink()
            out = A.AudioOutput(sink=mic)
            out.start()
            key = P.derive_key(PASSWORD, SALT, P.ITERATIONS)
            receiver = Receiver(vcam, key, SALT, P.ITERATIONS, port=0, bind="127.0.0.1", sound=out)
            port = await receiver.start()
            serve = asyncio.ensure_future(receiver.serve())
            tone = _TimedTone()
            sender = S.Sender("127.0.0.1", port, PASSWORD, S.TestPatternSource(), sound=tone)
            task = asyncio.ensure_future(sender.run())
            await asyncio.sleep(6)
            self.assertIsNotNone(vcam.frame, "no picture reached the virtual camera")
            self.assertGreaterEqual(len(mic.onsets), 3, "no beeps reached the virtual microphone")
            # Each beep that came out matches the beep that went in shortly before it.
            delays = []
            for t_out in mic.onsets[1:]:
                before = [t for t in tone.onsets if t <= t_out]
                delays.append(t_out - before[-1])
            print(f"\n    sound delay on localhost: {', '.join(f'{d * 1000:.0f}' for d in delays)} ms "
                  f"(safety margin 25 ms), underruns {out.playout.underruns}")
            self.assertLess(max(delays), 0.2)
            heard = np.concatenate(mic.samples[-100:]).astype(float)
            spectrum = np.abs(np.fft.rfft(heard))
            self.assertAlmostEqual(np.argmax(spectrum) * 48000 / len(heard), 880, delta=20)

            # The sender leaves: the virtual microphone goes quiet.
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            tone.stop()
            await asyncio.sleep(1.0)
            self.assertFalse(np.concatenate(mic.samples[-20:]).any(), "sound kept playing after the sender left")
            serve.cancel()
            try:
                await serve
            except asyncio.CancelledError:
                pass
            out.stop()
            vcam.stop()
            await asyncio.sleep(0.2)

        asyncio.run(run())

    def test_sender_with_sound_to_a_receiver_without_a_virtual_microphone(self):
        async def run():
            vcam = VirtualCamera(640, 360, 30, sink=lambda w, h, fps: FakeSink(w, h, fps))
            vcam.start()
            key = P.derive_key(PASSWORD, SALT, P.ITERATIONS)
            receiver = Receiver(vcam, key, SALT, P.ITERATIONS, port=0, bind="127.0.0.1")
            port = await receiver.start()
            serve = asyncio.ensure_future(receiver.serve())
            tone = A.ToneSource()
            task = asyncio.ensure_future(S.Sender("127.0.0.1", port, PASSWORD, S.TestPatternSource(),
                                                  sound=tone).run())
            await asyncio.sleep(3)
            self.assertIsNotNone(vcam.frame, "the picture should still work")
            self.assertFalse(tone.running, "the sender shouldn't record sound nobody can hear")
            for t in (task, serve):
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
            vcam.stop()
            await asyncio.sleep(0.2)

        asyncio.run(run())

    def test_sender_to_virtual_camera(self):
        sinks = []

        def make_sink(w, h, fps):
            sinks.append(FakeSink(w, h, fps))
            return sinks[-1]

        async def run():
            vcam = VirtualCamera(640, 360, 30, sink=make_sink)
            vcam.start()
            key = P.derive_key(PASSWORD, SALT, P.ITERATIONS)
            receiver = Receiver(vcam, key, SALT, P.ITERATIONS, port=0, bind="127.0.0.1")
            port = await receiver.start()
            serve = asyncio.ensure_future(receiver.serve())

            source = S.TestPatternSource()
            sender = S.Sender("127.0.0.1", port, PASSWORD, source)
            task = asyncio.ensure_future(sender.run())
            deadline = time.monotonic() + 15
            while vcam.frame is None and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            await asyncio.sleep(1.0)
            self.assertIsNotNone(vcam.frame, "no picture reached the virtual camera")
            self.assertEqual(vcam.frame.size, 640 * 360 * 3 // 2)
            # The top of the test pattern is fixed colour bars: the picture must match them closely.
            expected = test_pattern(640, 360, 0)[:100].astype(int)
            got = to_rgb(vcam.frame, 640, 360, vcam.pix_fmt)[:100].astype(int)
            self.assertLess(np.abs(got - expected).mean(), 12)
            self.assertEqual(sinks[0].frames[-1].size, 640 * 360 * 3 // 2)

            # A second sender (fastest mode, half size) takes over and the first one stops by itself.
            sender2 = S.Sender("127.0.0.1", port, PASSWORD, S.TestPatternSource(), mode="fastest", scale=0.5)
            task2 = asyncio.ensure_future(sender2.run())
            self.assertEqual(await asyncio.wait_for(task, 15), 0)
            self.assertFalse(task2.done())
            await asyncio.sleep(1.5)
            got = to_rgb(vcam.frame, 640, 360, vcam.pix_fmt)[:100].astype(int)
            self.assertLess(np.abs(got - expected).mean(), 15, "the half-size stream wasn't scaled back up")

            # Wrong password: the sender gives up with exit code 2 instead of retrying.
            bad = S.Sender("127.0.0.1", port, "nope-nope-nope", S.TestPatternSource())
            self.assertEqual(await asyncio.wait_for(bad.run(), 15), 2)

            task2.cancel()
            serve.cancel()
            for t in (task2, serve):
                try:
                    await t
                except asyncio.CancelledError:
                    pass
            # Once the sender is gone the camera goes back to black.
            deadline = time.monotonic() + 15
            while vcam.frame is not None and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            self.assertIsNone(vcam.frame)
            vcam.stop()
            await asyncio.sleep(0.2)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
