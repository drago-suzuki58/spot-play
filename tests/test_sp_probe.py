import importlib.util
import json
import socket
import struct
import threading
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "sp_probe", Path(__file__).parents[1] / "runner" / "sp_probe.py"
)
sp_probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sp_probe)


def _serve(sock, handler):
    thread = threading.Thread(target=handler, args=(sock,), daemon=True)
    thread.start()
    return sock.getsockname()[1]


def test_mcping():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()

    def handler(sock):
        conn, _ = sock.accept()
        with conn:
            # handshake と status request を読む
            for _ in range(2):
                length = sp_probe.read_varint(conn)
                sp_probe.read_exact(conn, length)
            body = json.dumps({"version": {"name": "x"}, "players": {"max": 20, "online": 3}})
            data = sp_probe.encode_varint(0) + sp_probe.encode_varint(len(body)) + body.encode()
            conn.sendall(sp_probe.encode_varint(len(data)) + data)

    port = _serve(server, handler)
    assert sp_probe.mcping(port) == 3
    server.close()


def _a2s_info(players):
    return (
        b"\xff\xff\xff\xffI\x11"
        + b"name\x00map\x00folder\x00game\x00"
        + struct.pack("<h", 0)
        + bytes([players, 16])
    )


@pytest.mark.parametrize("challenge", [False, True])
def test_a2s(challenge):
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("127.0.0.1", 0))

    def handler(sock):
        data, addr = sock.recvfrom(1400)
        if challenge:
            assert data == sp_probe.A2S_INFO_REQUEST
            sock.sendto(b"\xff\xff\xff\xffA\x01\x02\x03\x04", addr)
            data, addr = sock.recvfrom(1400)
            assert data == sp_probe.A2S_INFO_REQUEST + b"\x01\x02\x03\x04"
        sock.sendto(_a2s_info(5), addr)

    port = _serve(server, handler)
    assert sp_probe.a2s(port) == 5
    server.close()


def test_main_returns_nonzero_when_unreachable(capsys):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    assert sp_probe.main(["mcping", str(port)]) == 1
