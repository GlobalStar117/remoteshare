"""RemoteShare signalling relay — the rendezvous.

(Named relay.py, NOT signal.py — a file called signal.py shadows Python's
stdlib `signal` module and breaks asyncio.)

Run this on a machine both the browser and the host can reach (e.g. your
public-IP box). It:
  * serves the viewer web page at  http://<this-ip>:8080/
  * relays the WebRTC offer/answer between the browser and the host over /ws

    python relay.py --port 8080

Then:
  * host:    python webrtc_host.py --signal ws://<this-ip>:8080/ws
  * browser: open http://<this-ip>:8080/

This is a thin relay: one browser paired with one host at a time. The actual
audio/video flows peer-to-peer (WebRTC), not through this server.
"""
import argparse
import pathlib

from aiohttp import web, WSMsgType

HERE = pathlib.Path(__file__).parent
PEERS = {"host": None, "viewer": None}


async def index(request):
    return web.FileResponse(HERE / "viewer.html")


async def ws_handler(request):
    role = request.query.get("role", "viewer")
    role = "host" if role == "host" else "viewer"
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)

    old = PEERS.get(role)
    if old is not None and not old.closed:
        await old.close()
    PEERS[role] = ws
    print("[relay] %s connected" % role)

    other_role = "viewer" if role == "host" else "host"
    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                target = PEERS.get(other_role)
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
    args = p.parse_args()

    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/ws", ws_handler)
    print("[relay] http://%s:%d/   (open this in a browser)" % (args.host, args.port))
    print("[relay] host connects to  ws://<this-ip>:%d/ws" % args.port)
    web.run_app(app, host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
