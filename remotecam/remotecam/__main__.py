"""Command line: `python -m remotecam receive` on the VPS, `python -m remotecam send <vps>` on your computer."""
import argparse
import asyncio
import getpass
import os
import sys

from . import __version__
from . import protocol as P
from .util import gen_password, load_conf, local_address, log, parse_server, parse_size, save_conf


def _parser():
    ap = argparse.ArgumentParser(
        prog="remotecam",
        description="Use the webcam of this computer as a camera device on another computer, for example a VPS "
                    "you join meetings from.")
    ap.add_argument("--version", action="version", version=f"remotecam {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("receive", help="on the VPS: create the virtual camera and wait for the sender")
    r.add_argument("--port", type=int, default=P.DEFAULT_PORT, help=f"TCP port to listen on (default {P.DEFAULT_PORT})")
    r.add_argument("--bind", default=None, help="listen only on this address (default: all)")
    r.add_argument("--size", default="1280x720", help="the virtual camera's picture size (default 1280x720)")
    r.add_argument("--fps", type=int, default=30, help="the virtual camera's frame rate (default 30)")
    r.add_argument("--backend", help="pyvirtualcam backend: obs or unitycapture (Windows), v4l2loopback (Linux)")
    r.add_argument("--device", help="which virtual camera device, e.g. /dev/video10 on Linux")
    r.add_argument("--test", action="store_true", help="show a test pattern while no sender is connected")
    r.add_argument("--audio-device",
                   help="the playback device to play the sound into (default: VB-CABLE's \"CABLE Input\")")
    r.add_argument("--no-audio", action="store_true", help="picture only: don't open a virtual microphone")
    r.add_argument("--password", help="set your own password (12+ characters) and keep it")
    r.add_argument("--new-password", action="store_true", help="make a new random password")
    r.add_argument("--show-password", action="store_true", help="print the password and exit")
    r.add_argument("--background", action="store_true", help=argparse.SUPPRESS)  # set by `background start`

    b = sub.add_parser("background", help="on the VPS: run the receiver with no window, and at every sign-in",
                       description="start: run the receiver hidden (receiver options pass through, plus "
                                   "--no-autostart to skip starting at sign-in); stop: stop it and remove it from "
                                   "sign-in; status: show whether it runs, the password and the last log lines.")
    b.add_argument("action", choices=["start", "stop", "status"])
    b.add_argument("options", nargs=argparse.REMAINDER, help="receiver options for start, e.g. --size 1920x1080")

    s = sub.add_parser("send", help="on your computer: stream its webcam to the receiver")
    s.add_argument("server", nargs="?", help="the VPS address, with :port if it isn't the default")
    s.add_argument("--password", help="the receiver's password (remembered after the first connection)")
    s.add_argument("--camera", help="camera number or part of its name (see --list); 'test' sends a test pattern")
    s.add_argument("--audio", help="microphone number or part of its name (see --list); 'default' (Windows' "
                                   "default microphone), 'test' (a beep every second) or 'off'")
    s.add_argument("--mode", choices=["fastest", "balanced", "quality"],
                   help="fastest: lowest delay; balanced (default); quality: sharper picture, a little more delay")
    s.add_argument("--encoder", choices=["auto", "nvidia", "intel", "amd", "cpu"],
                   help="video encoder (default auto: the graphics card's, if it has one, else the CPU)")
    s.add_argument("--scale", type=float,
                   help="send a smaller picture, e.g. 0.75 or 0.5, for a slow upload (the VPS scales it back up)")
    s.add_argument("--bitrate", type=int, help="most kbit/s to send (default: about 2500 for 720p at 30 fps)")
    s.add_argument("--audio-bitrate", type=int, help="kbit/s for the sound (default 48 / 64 / 96 by mode)")
    s.add_argument("--mirror", action=argparse.BooleanOptionalAction, default=None,
                   help="flip the picture left to right (--no-mirror turns it off again)")
    s.add_argument("--choose", action=argparse.BooleanOptionalAction, default=None,
                   help="pick the video and sound sources from menus (remembered). The menus show at every start "
                        "unless --camera / --audio are given; --no-choose skips them")
    s.add_argument("--list", action="store_true", help="list the cameras and microphones, and exit")
    s.add_argument("--forget", action="store_true", help="forget the saved address and password, then exit")

    c = sub.add_parser("check", help="on the VPS: find out why a meeting app doesn't show the camera")
    c.add_argument("--port", type=int, default=P.DEFAULT_PORT, help="the receiver's port")
    c.add_argument("--sound", action="store_true",
                   help="only the sound, in depth: why is there no virtual microphone (fix-audio.bat)")
    c.add_argument("--fix", action="store_true",
                   help="with --sound, as administrator: turn the Windows Audio services on")
    return ap


def _receiver_conf(args):
    """The receiver's saved settings, after applying --password / --new-password (a new password gets a new salt)."""
    conf = load_conf("receiver")
    changed = False
    if args.password:
        pw = args.password.strip()
        if len(pw) < 12:
            print("Note: a password shorter than 12 characters is easy to guess.")
        conf["password"], changed = pw, True
    elif args.new_password or not conf.get("password"):
        conf["password"], changed = gen_password(), True
    if changed or not conf.get("salt"):
        conf["salt"] = os.urandom(16).hex()  # a new password gets a new salt
        conf["iterations"] = P.ITERATIONS
        path = save_conf("receiver", conf)
        if args.password or args.new_password:
            print(f"Password saved in {path}")
    return conf


def _without_password_options(options):
    """Receiver options minus the one-time password ones, which must not be repeated at every sign-in."""
    out, skip = [], False
    for o in options:
        if skip:
            skip = False
        elif o in ("--new-password", "--show-password"):
            pass
        elif o == "--password":
            skip = True
        elif not o.startswith("--password="):
            out.append(o)
    return out


def _receive(args):
    conf = _receiver_conf(args)
    if args.show_password:
        print(conf["password"])
        return 0
    if not args.background and sys.platform == "win32":
        from .background import running_pid
        if running_pid():
            print("The receiver is already running in the background (no window), so there is nothing to start.\n"
                  "See it with receive-background-status.bat; stop it with receive-background-stop.bat.")
            return 1
    if args.background:
        from .background import supervise
        return supervise(lambda: _receive_once(args, conf))
    return _receive_once(args, conf)


def _receive_once(args, conf):
    from .receiver import Receiver, VirtualCamera, camera_help

    width, height = parse_size(args.size)
    if not 1 <= args.fps <= 60:
        raise SystemExit("--fps must be between 1 and 60")
    password, salt = conf["password"], bytes.fromhex(conf["salt"])
    iterations = int(conf.get("iterations", P.ITERATIONS))
    key = P.derive_key(password, salt, iterations)

    vcam = VirtualCamera(width, height, args.fps, backend=args.backend, device=args.device, test=args.test)
    try:
        vcam.start()
    except Exception as e:
        print(f"\nCould not open a virtual camera: {e}\n")
        if "already in use" not in str(e):
            print(camera_help(args.backend))
        return 1

    sound, sound_problem, no_sound_reason = None, "off (--no-audio)", "it was started with --no-audio"
    if not args.no_audio:
        from .audio import AudioError, AudioOutput
        sound = AudioOutput(args.audio_device)
        try:
            sound.start()
        except AudioError as e:
            sound, sound_problem = None, "none, so the sender's sound can't be used here"
            no_sound_reason = "it has no virtual audio cable" if "cable" in str(e) else f"its sound failed: {e}"
            print(f"\nNo virtual microphone: {e}\nThe camera works without it.", flush=True)

    receiver = Receiver(vcam, key, salt, iterations, port=args.port, bind=args.bind, sound=sound,
                        no_sound_reason=no_sound_reason)

    async def run():
        try:
            port = await receiver.start()
        except OSError as e:
            print(f"Could not listen on port {args.port}: {e}")
            return 1
        addr = local_address() or "this server's address"
        mic = sound.microphone if sound else sound_problem
        print(f"\nRemoteCam receiver {__version__} is running.\n"
              f"  Virtual camera:      {vcam.device}, {width}x{height} at {args.fps} fps\n"
              f"  Virtual microphone:  {mic}\n"
              f"  Port:                {port} (TCP)\n"
              f"  Password:            {password}\n\n"
              f"On the computer with the webcam, run:\n"
              f"  send.bat <this server's public address{'' if port == P.DEFAULT_PORT else f':{port}'}>"
              f" --password {password}\n"
              f"(this machine's own address is {addr}; on most VPSs that is also the public one)\n\n"
              f"In Zoom, Teams, Meet or any other app on this machine, choose the camera \"{vcam.device}\""
              + (f" and the microphone \"{sound.microphone}\"" if sound else "") + ".\n"
              + ("Stop it with receive-background-stop.bat.\n" if args.background else "Press Ctrl+C to stop.\n"),
              flush=True)
        if sound:
            from .audio import PRIVACY_FIX, default_output_is, microphone_blocked
            blocked = microphone_blocked()
            if blocked:
                print(f"Note: Windows doesn't let programs use microphones here ({'; '.join(blocked)}: off), so the\n"
                      f"meeting can't hear \"{sound.microphone}\". {PRIVACY_FIX}\n", flush=True)
            if default_output_is(sound.device):
                print(f"Note: \"{sound.device}\" is also Windows' default speaker here, so the meeting's own sound\n"
                      f"would go into the microphone too. In the meeting's settings choose another speaker, or in\n"
                      f"Windows' sound settings make another output device the default.\n", flush=True)
        if args.background:
            log(f"Ready: \"{vcam.device}\" {width}x{height}, waiting for the sender on port {port}.")
        await receiver.serve()

    try:
        return asyncio.run(run()) or 0
    except KeyboardInterrupt:
        return 0
    finally:
        vcam.stop()
        if sound:
            sound.stop()
        print("\nStopped.")


def _send(args):
    from . import sender as S

    from . import audio as A

    if args.list:
        print("Cameras:")
        S.list_cameras()
        print("Microphones:")
        A.list_microphones()
        return 0
    conf = load_conf("sender")
    if args.forget:
        save_conf("sender", {})
        print("Forgot the saved receiver address, password and options.")
        return 0

    interactive = sys.stdin.isatty()
    server = args.server or conf.get("server")
    if not server:
        if not interactive:
            raise SystemExit("Give the receiver's address: remotecam send <vps-address>")
        server = input("Address of the VPS running the receiver: ").strip()
    host, port = parse_server(server, P.DEFAULT_PORT)
    same_server = conf.get("server") and parse_server(conf["server"], P.DEFAULT_PORT) == (host, port)
    password = args.password or (conf.get("password") if same_server else None)
    if not password:
        if not interactive:
            raise SystemExit("Give the receiver's password with --password")
        password = getpass.getpass("Receiver password (shown in the receiver's window): ")
    password = password.strip()

    # Options given on the command line win; otherwise the ones saved last time; otherwise the defaults.
    def pick(name, default):
        value = getattr(args, name)
        return value if value is not None else conf.get(name, default)

    camera_spec, audio_spec = pick("camera", None), pick("audio", "default")
    if args.choose and not interactive:
        raise SystemExit("--choose needs a console window to ask in.")
    # The menus show at every start (Enter keeps the last choice), unless the source was given or --no-choose.
    ask_video = interactive and args.choose is not False and (args.choose or args.camera is None)
    ask_audio = interactive and args.choose is not False and (args.choose or args.audio is None)
    if ask_video:
        camera_spec = S.choose_source(camera_spec)
    if ask_audio:
        audio_spec = A.choose_audio(audio_spec)
    if ask_video or ask_audio:
        conf.update(camera=camera_spec, audio=audio_spec)
        save_conf("sender", conf)  # remembered even if the first connection fails
        print()
    mode, encoder, scale = pick("mode", "balanced"), pick("encoder", "auto"), float(pick("scale", 1.0))
    bitrate, mirror = pick("bitrate", None), bool(pick("mirror", False))
    audio_bitrate = pick("audio_bitrate", None)
    if not 0.25 <= scale <= 1:
        raise SystemExit("--scale must be between 0.25 and 1")
    if bitrate is not None and not 100 <= bitrate <= 50000:
        raise SystemExit("--bitrate is in kbit/s, between 100 and 50000")
    if audio_bitrate is not None and not 16 <= audio_bitrate <= 256:
        raise SystemExit("--audio-bitrate is in kbit/s, between 16 and 256")
    index, label = S.resolve_camera(camera_spec)
    camera = S.TestPatternSource() if index == "test" else S.CameraSource(index, label)
    audio_kind, audio_name, audio_label = A.resolve_audio(audio_spec)
    sound = A.make_source(audio_kind, audio_name)
    if audio_kind == "mic" and A.microphone_blocked():
        print(f"Note: Windows doesn't let programs use microphones on this computer "
              f"({'; '.join(A.microphone_blocked())}: off).\n{A.PRIVACY_FIX}\n", flush=True)

    def remember():
        save_conf("sender", {"server": f"{host}:{port}" if ":" not in host else f"[{host}]:{port}",
                             "password": password, "camera": camera_spec, "audio": audio_spec, "mode": mode,
                             "encoder": encoder, "scale": scale, "bitrate": bitrate, "audio_bitrate": audio_bitrate,
                             "mirror": mirror})

    print(f"RemoteCam sender {__version__}: {label} + {audio_label} -> {host}:{port}, mode {mode}. "
          f"Press Ctrl+C to stop.", flush=True)
    sender = S.Sender(host, port, password, camera, kbps=bitrate, mode=mode, encoder=encoder, scale=scale,
                      mirror=mirror, on_connected=remember, sound=sound, sound_kbps=audio_bitrate)
    try:
        return asyncio.run(sender.run())
    except KeyboardInterrupt:
        return 0
    finally:
        camera.stop()
        if sound:
            sound.stop()
        print("\nStopped.")


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        if args.cmd == "check":
            from .check import run, run_sound
            return run_sound(args.fix) if args.sound else run(args.port)
        if args.cmd == "background":
            from . import background
            if args.action == "start":
                options = [o for o in args.options if o != "--no-autostart"]
                # Parse now, so a mistyped option shows here rather than in the hidden process. Password options
                # apply once, now; the rest go to the receiver (and to the sign-in shortcut).
                _receiver_conf(_parser().parse_args(["receive", *options]))
                return background.start(_without_password_options(options),
                                        autostart="--no-autostart" not in args.options)
            return background.stop() if args.action == "stop" else background.status()
        return _receive(args) if args.cmd == "receive" else _send(args)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
