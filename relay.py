"""RemoteShare signalling relay: the rendezvous point.

(Named relay.py, NOT signal.py: a file called signal.py shadows Python's
stdlib `signal` module and breaks asyncio.)

Run this on a machine both the browser and the hosts can reach (e.g. a VPS).
It needs only `aiohttp`:
  * serves the viewer web page at  http://<this-host>:8080/
  * serves the ICE/TURN config at  /config
  * relays WebRTC offers/answers between browsers and hosts over /ws

    python relay.py --port 8080
    # with your own TURN server (for strict NAT), static credentials:
    python relay.py --turn turn:<ip>:3478 --turn-user USER --turn-pass PASS
    # ...or coturn's use-auth-secret mode (short-lived credentials):
    python relay.py --turn turn:<ip>:3478 --turn-secret SECRET

Many hosts (each with its own --name) and many browsers can use one relay.
The relay never sees passwords: viewers and hosts authenticate each other
end to end, and the audio/video flows peer-to-peer, not through here.
"""
import argparse
import base64
import hashlib
import hmac
import json
import logging
import pathlib
import secrets
import ssl
import time

from aiohttp import http_exceptions, web, WSMsgType


class _DropScannerNoise(logging.Filter):
    """A public port gets constant junk from internet scanners (HTTP/2 prefaces,
    TLS probes...). Drop the malformed-request tracebacks they trigger; keep
    every real error."""
    def filter(self, record):
        exc = record.exc_info[1] if record.exc_info else None
        return not isinstance(exc, http_exceptions.BadHttpMessage)

HERE = pathlib.Path(__file__).parent
MAX_MSG = 256 * 1024
MAX_VIEWERS = 500
MAX_HOSTS = 100

HOSTS = {}     # name -> {"ws", "id", "os"}
VIEWERS = {}   # viewer id -> ws
ARGS = None


def log(*a):
    print("[relay]", *a, flush=True)


async def send(ws, obj):
    if ws is None or ws.closed:
        return False
    try:
        await ws.send_str(json.dumps(obj))
        return True
    except Exception:  # noqa: BLE001  (peer went away mid-send)
        return False


def host_list():
    return [{"name": n, "os": h["os"]} for n, h in sorted(HOSTS.items(), key=lambda x: x[0].lower())]


async def broadcast_hosts():
    msg = {"type": "hosts", "hosts": host_list()}
    for ws in list(VIEWERS.values()):
        await send(ws, msg)


def parse_msg(msg):
    if msg.type != WSMsgType.TEXT:
        return None
    try:
        data = json.loads(msg.data)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def clean_name(s):
    s = "".join(ch for ch in (s or "") if ch.isprintable()).strip()
    return s[:40]


# ---- HTTP ------------------------------------------------------------------
async def index(request):
    resp = web.FileResponse(HERE / "viewer.html")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


def stun_from_turn(url):
    """A STUN URI on the same host:port as a TURN URI. That host is reachable
    (the TURN server answered), so advertising it never stalls ICE gathering,
    unlike a public STUN the host might not reach. turn[s]:h:p[?..] -> stun:h:p"""
    low = url.lower()
    rest = url[6:] if low.startswith("turns:") else url[5:] if low.startswith("turn:") else None
    return "stun:" + rest.split("?", 1)[0] if rest else None


def ice_config():
    a = ARGS
    has_stun = a.stun and a.stun.lower() != "none"
    if not a.turn:
        # No TURN: STUN is all we can offer, so advertise the public one.
        return {"iceServers": [{"urls": a.stun}] if has_stun else []}
    # With TURN, only add the PUBLIC STUN on request (it may be unreachable and
    # stall gathering); the reachable TURN-host STUN below is added by default.
    ext_stun = [a.stun] if (a.with_stun and has_stun) else []
    if a.turn_secret:
        # coturn "use-auth-secret" (TURN REST API): credentials expire.
        user = "%d:remoteshare" % (int(time.time()) + a.turn_ttl)
        cred = base64.b64encode(hmac.new(a.turn_secret.encode(), user.encode(),
                                         hashlib.sha1).digest()).decode()
    else:
        user, cred = a.turn_user, a.turn_pass

    turn_urls = []
    for u in a.turn:
        turn_urls.append(u)
        # A TCP sibling so a browser on a network that drops UDP can still relay.
        # (aiortc uses only the first TURN url, so this is for the viewer side
        # and is harmless to the host, which ignores the extra entry.)
        if not a.no_turn_tcp and u.lower().startswith("turn:") and "transport=" not in u.lower():
            turn_urls.append(u + ("&" if "?" in u else "?") + "transport=tcp")

    # STUN lets the two sides try a DIRECT path and only relay through TURN when
    # that fails. Default it to the TURN host (reachable), which helps the many
    # NAT types that don't need a relay at all. --no-turn-stun turns it off.
    stun_urls = list(ext_stun)
    if not a.no_turn_stun:
        d = stun_from_turn(a.turn[0])
        if d and d not in stun_urls:
            stun_urls.insert(0, d)

    servers = []
    if stun_urls:
        servers.append({"urls": stun_urls if len(stun_urls) > 1 else stun_urls[0]})
    servers.append({"urls": turn_urls if len(turn_urls) > 1 else turn_urls[0],
                    "username": user, "credential": cred})
    return {"iceServers": servers}


async def config(request):
    resp = web.json_response(ice_config())
    resp.headers["Cache-Control"] = "no-store"
    # The viewer page may be hosted anywhere (own domain, any web server, a
    # local file), so let any page read this. Access control is the per-host
    # password, not the page's origin.
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


async def favicon(request):
    return web.Response(status=204)


async def close_all(app):
    """On Ctrl-C / service stop: close every connection ourselves first, so
    aiohttp doesn't have to cancel the open WebSocket handlers (that produced
    a scary-looking but harmless traceback on exit). Hosts and viewers simply
    reconnect when the relay is back."""
    for ws in [h["ws"] for h in HOSTS.values()] + list(VIEWERS.values()):
        try:
            await ws.close(code=1001, message=b"relay shutting down")
        except Exception:  # noqa: BLE001
            pass


# ---- WebSocket signalling --------------------------------------------------
async def ws_handler(request):
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=MAX_MSG)
    await ws.prepare(request)
    if request.query.get("role") == "host":
        await serve_host(ws, request)
    else:
        await serve_viewer(ws, request)
    return ws


async def serve_host(ws, request):
    q = request.query
    name = clean_name(q.get("name")) or "host"
    hid = (q.get("id") or "")[:128]
    os_ = (q.get("os") or "")[:16]
    cur = HOSTS.get(name)
    if cur is not None and not cur["ws"].closed:
        if not hid or not hmac.compare_digest(cur["id"], hid):
            # A different machine already uses this name: keep the first one.
            await send(ws, {"type": "error", "reason": "name-taken"})
            await ws.close()
            log("refused host \"%s\" from %s: name in use" % (name, request.remote))
            return
        await cur["ws"].close()          # same machine reconnecting
    elif len(HOSTS) >= MAX_HOSTS:
        await ws.close()
        return
    entry = {"ws": ws, "id": hid, "os": os_}
    HOSTS[name] = entry
    log("host \"%s\" online (%s, %s)" % (name, os_ or "?", request.remote))
    await broadcast_hosts()
    try:
        async for msg in ws:
            data = parse_msg(msg)
            if data is None:
                continue
            target = VIEWERS.get(str(data.pop("to", "")))
            if target is not None:
                data["from"] = name
                await send(target, data)
    finally:
        if HOSTS.get(name) is entry:
            del HOSTS[name]
            log("host \"%s\" offline" % name)
            await broadcast_hosts()


async def serve_viewer(ws, request):
    if len(VIEWERS) >= MAX_VIEWERS:
        await ws.close()
        return
    vid = secrets.token_hex(8)
    VIEWERS[vid] = ws
    talked = set()
    log("viewer %s connected (%s)" % (vid[:6], request.remote))
    await send(ws, {"type": "hosts", "hosts": host_list()})
    try:
        async for msg in ws:
            data = parse_msg(msg)
            if data is None:
                continue
            to = str(data.pop("to", ""))
            h = HOSTS.get(to)
            if h is None or h["ws"].closed:
                await send(ws, {"type": "error", "reason": "offline", "from": to})
                continue
            data["from"] = vid
            talked.add(to)
            await send(h["ws"], data)
    finally:
        VIEWERS.pop(vid, None)
        for name in talked:
            h = HOSTS.get(name)
            if h is not None:
                await send(h["ws"], {"type": "bye", "from": vid})
        log("viewer %s disconnected" % vid[:6])


def main():
    global ARGS
    p = argparse.ArgumentParser(description="RemoteShare signalling + page server")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--stun", default="stun:stun.l.google.com:19302")
    p.add_argument("--turn", action="append", default=[],
                   help="turn:<ip>:3478 (repeatable, e.g. also turns:<name>:5349)")
    p.add_argument("--turn-user", default=None)
    p.add_argument("--turn-pass", default=None)
    p.add_argument("--turn-secret", default=None,
                   help="coturn static-auth-secret: hand out expiring credentials")
    p.add_argument("--turn-ttl", type=int, default=24 * 3600)
    p.add_argument("--with-stun", action="store_true",
                   help="also advertise the public --stun server (in addition to the "
                        "reachable STUN derived from the TURN host)")
    p.add_argument("--no-turn-stun", action="store_true",
                   help="do not advertise a STUN server derived from the TURN host "
                        "(by default one is added so direct connections can form)")
    p.add_argument("--no-turn-tcp", action="store_true",
                   help="do not add a TCP sibling for plain turn: URLs")
    p.add_argument("--cert", default=None, help="TLS certificate (PEM) to serve https/wss")
    p.add_argument("--key", default=None, help="TLS private key (PEM)")
    ARGS = p.parse_args()
    logging.getLogger("aiohttp.server").addFilter(_DropScannerNoise())

    ssl_ctx = None
    if ARGS.cert:
        ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_ctx.load_cert_chain(ARGS.cert, ARGS.key)

    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/config", config)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/favicon.ico", favicon)
    app.on_shutdown.append(close_all)
    http, wsp =("https", "wss") if ssl_ctx else ("http", "ws")
    log("%s://%s:%d/   (open this in a browser)" % (http, ARGS.host, ARGS.port))
    log("hosts connect to  %s://<this-host>:%d/ws" % (wsp, ARGS.port))
    shown = ice_config()["iceServers"]
    log("ICE:", [s["urls"] for s in shown])
    web.run_app(app, host=ARGS.host, port=ARGS.port, ssl_context=ssl_ctx, print=None,
                shutdown_timeout=3)
    log("stopped")


if __name__ == "__main__":
    main()
