#!/usr/bin/env python3
"""最小限のMinecraft RCONクライアント。

使い方: rcon.py <command...>
接続先は127.0.0.1:$RCON_PORT、パスワードは$SP_WORK_DIR/.rcon-password。
"""

import os
import socket
import struct
import sys

LOGIN = 3
COMMAND = 2


def send(sock, request_id, kind, body):
    payload = struct.pack("<ii", request_id, kind) + body.encode() + b"\x00\x00"
    sock.sendall(struct.pack("<i", len(payload)) + payload)


def recv_exact(sock, size):
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("connection closed")
        data += chunk
    return data


def receive(sock):
    (length,) = struct.unpack("<i", recv_exact(sock, 4))
    payload = recv_exact(sock, length)
    request_id, _kind = struct.unpack("<ii", payload[:8])
    return request_id, payload[8:-2].decode(errors="replace")


def main():
    port = int(os.environ["RCON_PORT"])
    with open(os.path.join(os.environ["SP_WORK_DIR"], ".rcon-password")) as f:
        password = f.read().strip()

    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        send(sock, 1, LOGIN, password)
        request_id, _ = receive(sock)
        if request_id == -1:
            print("rcon authentication failed", file=sys.stderr)
            return 1
        send(sock, 2, COMMAND, " ".join(sys.argv[1:]))
        _, body = receive(sock)
        print(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
