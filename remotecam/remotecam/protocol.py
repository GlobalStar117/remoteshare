"""Wire protocol between the sender (the computer with the webcam) and the receiver (the VPS).

One TCP connection per sender. The password itself never crosses the wire:

    C -> S   MAGIC | client_nonce(16)
    S -> C   MAGIC | salt(16) | iterations(u32) | server_nonce(16)
    C -> S   HMAC-SHA256(K, "client" | client_nonce | server_nonce)
    S -> C   status(1) | HMAC-SHA256(K, "server" | client_nonce | server_nonce)

    K = PBKDF2-HMAC-SHA256(password, salt, iterations)

Both sides prove they know K, so a stranger can't stream into the receiver and can't pose as it either. After the
handshake every message is AES-256-GCM encrypted, with a fresh key per connection and direction (HKDF over K and both
nonces). The GCM nonce is a message counter, so a message that is replayed, reordered or dropped breaks the connection.

    message = length(u32) | AES-GCM(key, nonce=counter, type(1) | body)
"""
import asyncio
import hashlib
import hmac
import os
import struct

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC = b"RCAM01"
DEFAULT_PORT = 8790
ITERATIONS = 200_000
MIN_ITERATIONS, MAX_ITERATIONS = 100_000, 5_000_000
MAX_MESSAGE = 16 * 1024 * 1024
HANDSHAKE_TIMEOUT = 15

# Message types.
HELLO = 1  # S->C  json: the virtual camera's width, height, fps and device name; "audio": the virtual mic or null
VIDEO = 2  # C->S  seq(u32) | one H.264 access unit (Annex B)
ACK = 3    # S->C  seq(u32): that frame has been decoded and is on the virtual camera
PING = 4   # C->S  keep-alive, echoed back as PONG
PONG = 5
INFO = 6   # C->S  json: which camera the sender uses (for the receiver's log)
BYE = 7    # S->C  json: the receiver is dropping this sender (another sender took over)
AUDIO = 8  # C->S  seq(u32) | one Opus packet: 10 ms of 48 kHz mono sound (set up by INFO's "audio")

# Handshake status byte.
OK, BAD_PASSWORD, LOCKED = 0, 1, 2


class ProtocolError(Exception):
    """The other side isn't RemoteCam, or the stream was corrupted or tampered with."""


class AuthError(Exception):
    """Sign-in failed. status is BAD_PASSWORD, LOCKED, or OK when the server couldn't prove itself."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def derive_key(password, salt, iterations):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)


def _proof(key, label, cn, sn):
    return hmac.new(key, label + cn + sn, hashlib.sha256).digest()


def _session_keys(key, cn, sn):
    def one(info):
        return HKDF(algorithm=hashes.SHA256(), length=32, salt=cn + sn, info=info).derive(key)
    return one(b"remotecam c2s"), one(b"remotecam s2c")


class Channel:
    """An authenticated, encrypted message pipe over an asyncio stream pair."""

    def __init__(self, reader, writer, send_key, recv_key):
        self.reader, self.writer = reader, writer
        self._tx, self._rx = AESGCM(send_key), AESGCM(recv_key)
        self._tx_n = self._rx_n = 0

    def send(self, mtype, body=b""):
        """Queue one message; call drain() to wait until the socket has taken it."""
        nonce = self._tx_n.to_bytes(12, "big")
        self._tx_n += 1
        ct = self._tx.encrypt(nonce, bytes((mtype,)) + body, None)
        self.writer.write(struct.pack(">I", len(ct)) + ct)

    async def drain(self):
        await self.writer.drain()

    async def recv(self):
        (n,) = struct.unpack(">I", await self.reader.readexactly(4))
        if not 17 <= n <= MAX_MESSAGE:
            raise ProtocolError(f"bad message length {n}")
        ct = await self.reader.readexactly(n)
        nonce = self._rx_n.to_bytes(12, "big")
        self._rx_n += 1
        try:
            pt = self._rx.decrypt(nonce, ct, None)
        except InvalidTag:
            raise ProtocolError("a message failed its integrity check") from None
        return pt[0], pt[1:]

    def close(self):
        try:
            self.writer.close()
        except Exception:
            pass


async def server_handshake(reader, writer, salt, iterations, key, locked=False, fail_delay=1.0):
    """Run the receiver's side of the sign-in. Returns a Channel, or raises AuthError / ProtocolError."""
    async def run():
        hello = await reader.readexactly(len(MAGIC) + 16)
        if hello[:len(MAGIC)] != MAGIC:
            raise ProtocolError("not a RemoteCam sender")
        cn = hello[len(MAGIC):]
        sn = os.urandom(16)
        writer.write(MAGIC + salt + struct.pack(">I", iterations) + sn)
        await writer.drain()
        proof = await reader.readexactly(32)
        if locked:
            status = LOCKED
        elif hmac.compare_digest(proof, _proof(key, b"client", cn, sn)):
            status = OK
        else:
            status = BAD_PASSWORD
        if status != OK:
            await asyncio.sleep(fail_delay)  # slows down password guessing
            writer.write(bytes((status,)) + bytes(32))
            await writer.drain()
            raise AuthError(status, "wrong password" if status == BAD_PASSWORD else "locked out")
        writer.write(bytes((OK,)) + _proof(key, b"server", cn, sn))
        await writer.drain()
        c2s, s2c = _session_keys(key, cn, sn)
        return Channel(reader, writer, send_key=s2c, recv_key=c2s)

    return await asyncio.wait_for(run(), HANDSHAKE_TIMEOUT)


async def client_handshake(reader, writer, password, key_cache=None):
    """Run the sender's side of the sign-in. Returns a Channel, or raises AuthError / ProtocolError."""
    async def run():
        cn = os.urandom(16)
        writer.write(MAGIC + cn)
        await writer.drain()
        resp = await reader.readexactly(len(MAGIC) + 16 + 4 + 16)
        if resp[:len(MAGIC)] != MAGIC:
            raise ProtocolError("the server at that address is not a RemoteCam receiver")
        salt = resp[len(MAGIC):len(MAGIC) + 16]
        (iterations,) = struct.unpack(">I", resp[len(MAGIC) + 16:len(MAGIC) + 20])
        sn = resp[len(MAGIC) + 20:]
        if not MIN_ITERATIONS <= iterations <= MAX_ITERATIONS:
            # A fake server could ask for a weak key to make the password easy to crack offline.
            raise ProtocolError(f"the receiver asked for {iterations} key iterations, which is out of range")
        cache_id = (password, salt, iterations)
        key = key_cache.get(cache_id) if key_cache is not None else None
        if key is None:
            key = await asyncio.get_running_loop().run_in_executor(None, derive_key, password, salt, iterations)
            if key_cache is not None:
                key_cache.clear()
                key_cache[cache_id] = key
        writer.write(_proof(key, b"client", cn, sn))
        await writer.drain()
        try:
            resp = await reader.readexactly(33)
        except asyncio.IncompleteReadError:
            raise ProtocolError("the receiver closed the connection during sign-in") from None
        status = resp[0]
        if status == BAD_PASSWORD:
            raise AuthError(status, "wrong password")
        if status == LOCKED:
            raise AuthError(status, "too many wrong passwords from this address; the receiver is ignoring it for a minute")
        if status != OK or not hmac.compare_digest(resp[1:], _proof(key, b"server", cn, sn)):
            raise AuthError(OK, "the receiver could not prove it knows the password")
        c2s, s2c = _session_keys(key, cn, sn)
        return Channel(reader, writer, send_key=c2s, recv_key=s2c)

    return await asyncio.wait_for(run(), HANDSHAKE_TIMEOUT)


def tune_socket(writer, sndbuf=None):
    """No Nagle delay for the small ACKs; optionally a smaller send buffer so data can't pile up in the OS."""
    import socket
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if sndbuf:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, sndbuf)
    except OSError:
        pass
