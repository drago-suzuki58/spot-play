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


@pytest.fixture
def traffic_file(monkeypatch, tmp_path):
    path = tmp_path / "traffic.json"
    monkeypatch.setattr(sp_probe, "TRAFFIC_FILE", path)
    monkeypatch.setattr(sp_probe.time, "monotonic", lambda: 130)
    return path


def _samples(before=100, after=3940, first=100, last=130):
    return [
        {"time": first, "bytes": {"udp:8211-8212": before}},
        {"time": last, "bytes": {"udp:8211-8212": after}},
    ]


@pytest.mark.parametrize(("received", "expected"), [(100, 0), (3939, 0), (3940, 1), (4000, 1)])
def test_traffic_threshold(traffic_file, received, expected):
    traffic_file.write_text(json.dumps(_samples(after=received)))
    assert sp_probe.traffic("udp", 8211) == expected


@pytest.mark.parametrize(
    "samples",
    [
        [],
        _samples()[:1],
        _samples(after=1),
        _samples(last=0),
        _samples(first=130),
        _samples(first=0),
        _samples(first=1, last=2),
    ],
)
def test_traffic_unknown_is_not_idle(traffic_file, samples):
    traffic_file.write_text(json.dumps(samples))
    assert sp_probe.main(["traffic", "udp", "8211"]) == 1


def test_traffic_missing_or_untracked_port(traffic_file):
    assert sp_probe.main(["traffic", "udp", "8211"]) == 1
    traffic_file.write_text(json.dumps(_samples()))
    assert sp_probe.main(["traffic", "tcp", "8211"]) == 1
    assert sp_probe.main(["traffic", "udp", "9999"]) == 1


def test_traffic_custom_threshold(traffic_file, capsys):
    traffic_file.write_text(json.dumps(_samples()))
    assert sp_probe.main(["traffic", "udp", "8212", "--min-bytes-per-sec", "256"]) == 0
    assert capsys.readouterr().out == "0\n"


@pytest.mark.parametrize("rate", ["0", "-1", "nan", "inf"])
def test_traffic_rejects_invalid_threshold(rate):
    with pytest.raises(SystemExit):
        sp_probe.main(["traffic", "udp", "8211", "--min-bytes-per-sec", rate])


@pytest.mark.parametrize("received", [float("nan"), -1, True, "100"])
def test_traffic_invalid_byte_count_is_unknown(traffic_file, received):
    traffic_file.write_text(json.dumps(_samples(after=received)))
    assert sp_probe.main(["traffic", "udp", "8211"]) == 1
