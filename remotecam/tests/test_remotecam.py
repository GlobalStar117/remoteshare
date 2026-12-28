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


class StreamTest(unittest.TestCase):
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
