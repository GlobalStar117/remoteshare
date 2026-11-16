"""RemoteShare signalling relay — the rendezvous.

(Named relay.py, NOT signal.py — a file called signal.py shadows Python's
stdlib `signal` module and breaks asyncio.)

Run this on a machine both the browser and the host can reach (e.g. a public
VPS). It:
  * serves the viewer web page at  http://<this-host>:8080/
  * serves the ICE/TURN config at  /config   (one place to set NAT traversal)
  * relays the WebRTC offer/answer between the browser and the host over /ws

    python relay.py --port 8080
    # with your own TURN (for strict NAT):
    python relay.py --port 8080 \
        --turn turn:<ip>:3478 --turn-user USER --turn-pass PASS

Then:
  * host:    python host.py --signal ws://<this-host>:8080/ws
  * browser: open http://<this-host>:8080/

Thin relay: one browser paired with one host at a time. The audio/video itself
flows peer-to-peer (WebRTC), not through this server.
"""
import argparse
import pathlib

from aiohttp import web, WSMsgType

HERE = pathlib.Path(__file__).parent
PEERS = {"host": None, "viewer": None}
ICE = {"iceServers": [{"urls": "stun:stun.l.google.com:19302"}]}


async def index(request):
    return web.FileResponse(HERE / "viewer.html")


async def config(request):
    # Browser and host both read ICE servers from here.
    return web.json_response(ICE)


async def ws_handler(request):
    role = "host" if request.query.get("role") == "host" else "viewer"
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)

    old = PEERS.get(role)
    if old is not None and not old.closed:
        await old.close()
    PEERS[role] = ws
    print("[relay] %s connected" % role)

    other = "viewer" if role == "host" else "host"
    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                target = PEERS.get(other)
                if target is not None and not target.closed:
                    await target.send_str(msg.data)   # relay verbatim
            elif msg.type == WSMsgType.ERROR:
                break
    finally:
        if PEERS.get(role) is ws:
            PEERS[role] = None
        print("[relay] %s disconnected" % role)
    return ws


def main():
    p = argparse.ArgumentParser(description="RemoteShare signalling + page server")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--stun", default="stun:stun.l.google.com:19302")
    p.add_argument("--turn", default=None, help="turn:<ip>:3478 (enables relayed media)")
    p.add_argument("--turn-user", default=None)
    p.add_argument("--turn-pass", default=None)
    p.add_argument("--with-stun", action="store_true",
                   help="also advertise STUN when TURN is set (default: TURN-only, "
                        "because an unreachable STUN server stalls ICE gather ~5s)")
    args = p.parse_args()

    if args.turn:
        # TURN-only by default: TURN already returns the reflexive address, and
        # adding a STUN server that the host can't reach makes aiortc block ~5s
        # gathering before it answers. --with-stun to override.
        servers = [{"urls": args.turn, "username": args.turn_user,
                    "credential": args.turn_pass}]
        if args.with_stun:
            servers.insert(0, {"urls": args.stun})
    else:
        servers = [{"urls": args.stun}]
    ICE["iceServers"] = servers

    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/config", config)
    app.router.add_get("/ws", ws_handler)
    print("[relay] http://%s:%d/   (open this in a browser)" % (args.host, args.port))
    print("[relay] host connects to  ws://<this-host>:%d/ws" % args.port)
    print("[relay] ICE:", servers)
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
