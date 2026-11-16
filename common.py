"""Shared wire protocol for RemoteShare.

One WebSocket binary message == one logical message.
Byte 0 is the type; the rest is the payload.
  VIDEO   -> raw H.264 access-unit bytes (fed straight to the decoder)
  AUDIO   -> raw interleaved int16 PCM
  CONTROL -> UTF-8 JSON (small): mouse / keyboard events, normalized coords
  HELLO   -> UTF-8 JSON: stream parameters sent once at connect
"""
import json

VIDEO = 1
AUDIO = 2
CONTROL = 3
HELLO = 4


def pack(t: int, payload: bytes) -> bytes:
    return bytes([t]) + payload


def pack_json(t: int, obj) -> bytes:
    return bytes([t]) + json.dumps(obj, separators=(",", ":")).encode("utf-8")


def unpack_json(payload: bytes):
    return json.loads(payload.decode("utf-8"))


def enable_nodelay(ws):
    """Turn off Nagle's algorithm so small control packets ship immediately."""
    try:
        import socket
        sock = ws.transport.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass
