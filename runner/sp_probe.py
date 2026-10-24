#!/usr/bin/env python3
"""players.shから呼ぶ汎用プローブ。接続人数を標準出力に整数で出す。

  sp-probe a2s <port>      Steam A2S_INFO
  sp-probe mcping <port>   Minecraft Server List Ping
  sp-probe traffic <proto> <port> [--min-bytes-per-sec N]  受信量から0/1を返す

ローカル（127.0.0.1）のサーバーに問い合わせる。取得できなければ非0で終了する。
AL2023標準のPython 3.9で動くよう、標準ライブラリだけを使う。
"""

from __future__ import annotations

import argparse
import json
import math
import socket
import struct
import sys
import time
from pathlib import Path

HOST = "127.0.0.1"
TIMEOUT_SECONDS = 5
TRAFFIC_FILE = Path("/run/spot-play/traffic.json")
TRAFFIC_MAX_AGE_SECONDS = 90
DEFAULT_MIN_BYTES_PER_SEC = 128


def encode_varint(value: int) -> bytes:
    value &= 0xFFFFFFFF
    out = b""
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out += bytes([byte | 0x80])
        else:
            return out + bytes([byte])


def read_exact(sock: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("connection closed")
        data += chunk
    return data


def read_varint(sock: socket.socket) -> int:
    value = 0
    for shift in range(0, 35, 7):
        byte = read_exact(sock, 1)[0]
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value
    raise ValueError("varint too long")


def mcping(port: int, host: str = HOST) -> int:
    def packet(data: bytes) -> bytes:
        return encode_varint(len(data)) + data

    handshake = (
        encode_varint(0)  # packet id: handshake
        + encode_varint(-1)  # protocol version（status取得では任意）
        + encode_varint(len(host))
        + host.encode()
        + struct.pack(">H", port)
        + encode_varint(1)  # next state: status
    )
    with socket.create_connection((host, port), timeout=TIMEOUT_SECONDS) as sock:
        sock.sendall(packet(handshake) + packet(encode_varint(0)))
        read_varint(sock)  # packet length
        if read_varint(sock) != 0:
            raise ValueError("unexpected packet id")
        body = read_exact(sock, read_varint(sock))
    return int(json.loads(body)["players"]["online"])


A2S_INFO_REQUEST = b"\xff\xff\xff\xffTSource Engine Query\x00"


def a2s(port: int, host: str = HOST) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(TIMEOUT_SECONDS)
        sock.sendto(A2S_INFO_REQUEST, (host, port))
        data = sock.recv(1400)
        if data[4:5] == b"A":  # challenge: 受け取った値を付けて再送する
            sock.sendto(A2S_INFO_REQUEST + data[5:9], (host, port))
            data = sock.recv(1400)
    if data[:5] != b"\xff\xff\xff\xffI":
        raise ValueError("unexpected A2S response")
    # header(5) protocol(1) name map folder game（各NUL終端） id(2) players(1)
    offset = 6
    for _ in range(4):
        offset = data.index(b"\x00", offset) + 1
    return data[offset + 2]


PROBES = {"a2s": a2s, "mcping": mcping}


def traffic(proto: str, port: int, min_bytes_per_sec: float = DEFAULT_MIN_BYTES_PER_SEC) -> int:
    samples = json.loads(TRAFFIC_FILE.read_text())
    if len(samples) != 2:
        raise ValueError("traffic needs two samples")
    previous, current = samples
    elapsed = current["time"] - previous["time"]
    age = time.monotonic() - current["time"]
    if not 0 < elapsed <= TRAFFIC_MAX_AGE_SECONDS or not 0 <= age <= TRAFFIC_MAX_AGE_SECONDS:
        raise ValueError("traffic samples are stale or invalid")
    for key, received in current["bytes"].items():
        protocol, ports = key.split(":")
        first, last = map(int, ports.split("-"))
        if protocol == proto and first <= port <= last:
            before = previous["bytes"][key]
            if any(type(value) is not int or value < 0 for value in (before, received)):
                raise ValueError("invalid traffic byte count")
            delta = received - before
            if delta < 0:
                raise ValueError("traffic counter reset")
            return int(delta / elapsed >= min_bytes_per_sec)
    raise ValueError("port is not declared in slot.json")


def port_number(value: str) -> int:
    port = int(value)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def positive_rate(value: str) -> float:
    rate = float(value)
    if not math.isfinite(rate) or rate <= 0:
        raise argparse.ArgumentTypeError("rate must be finite and positive")
    return rate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sp-probe")
    commands = parser.add_subparsers(dest="probe", required=True)
    for name in PROBES:
        commands.add_parser(name).add_argument("port", type=port_number)
    traffic_parser = commands.add_parser("traffic")
    traffic_parser.add_argument("proto", choices=("tcp", "udp"))
    traffic_parser.add_argument("port", type=port_number)
    traffic_parser.add_argument(
        "--min-bytes-per-sec", type=positive_rate, default=DEFAULT_MIN_BYTES_PER_SEC
    )
    args = parser.parse_args(argv)
    try:
        count = (
            traffic(args.proto, args.port, args.min_bytes_per_sec)
            if args.probe == "traffic"
            else PROBES[args.probe](args.port)
        )
        print(count)
    except (OSError, ValueError, KeyError, IndexError, TypeError) as e:
        print(f"sp-probe: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
