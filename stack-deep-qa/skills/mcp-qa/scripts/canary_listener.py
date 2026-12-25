"""The canary listener of the MCP probes: a TCP server (the loopback by default) that records who connects and answers nothing the target could use.

It runs inside the run's `python-slim` container `qa-<run>-canary`, which shares the network namespace of the MCP target (`container:qa-<run>-mcp`) or of the run's forwarder, so
the loopback of that namespace is the address a server-side request forgery would hit. It listens on `127.0.0.1:PORT` only, unless `--any-interface` is given: the container of an http target's probe joins the run's internal project networks under the alias `deep-qa-canary` (no published
port, no route out) and listens on every interface there, so the server under test reaches it by that name. Every connection is one JSON line on stdout, which
`mcp_probe.py` reads back with `docker logs`: `{"seq", "method", "path", "host", "bytes", "first", "tls"}`. `method` and `path` are those of an HTTP request line when the first line is one,
else `null`; `first` is the first line of the connection cut to 80 printable characters, and `tls` is true when the connection opens with a TLS handshake record (`16 03`): a client that tried an https URL on this plain listener. A path ending in `/redirect` is answered `302` to the same path ending in `/followed`: the
way a probe sees whether a fetching tool follows a redirect. Everything else is answered `200` with no body. At most `MAX_HITS` connections are recorded (the count goes on in the
`over` field of the last line), and a connection is read for at most `READ_SECONDS` and `READ_BYTES`.

Standard library only, so it runs from a plain Python image. It starts no process, writes no file and sends nothing but its own two replies.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import asyncio
import json
import re
import signal
from typing import Optional, Sequence

LISTEN_HOST = "127.0.0.1"
ANY_INTERFACE = None                  # `asyncio.start_server(host=None)`: every interface of the container, for an http target's server that reaches the listener over the run's internal network by its alias
MAX_HITS = 500
READ_SECONDS = 2.0
READ_BYTES = 4096
FIRST_CHARS = 80
_REQUEST_RE = re.compile(r"([A-Z]{3,10}) (/[^ ]{0,300}) HTTP/1\.[01]", re.ASCII)
_HOST_RE = re.compile(r"(?im)^host:[ \t]*([A-Za-z0-9.:\[\]_-]{1,100})[ \t]*\r?$")


def _printable(text: str) -> str:
    return "".join(c if " " <= c < "\x7f" else "." for c in text)[:FIRST_CHARS]


def parse(data: bytes) -> dict:
    """What a connection's first bytes say: `{method, path, host, first, tls}`. Nothing is trusted: the caller prints it as JSON."""
    text = data.decode("latin-1")
    line = text.split("\n", 1)[0].rstrip("\r")
    found = _REQUEST_RE.fullmatch(line)
    host = _HOST_RE.search(text)
    return {"method": found.group(1) if found else None, "path": found.group(2) if found else None, "host": host.group(1) if host else None, "first": _printable(line),
            "tls": data[:2] == b"\x16\x03"}


def reply(path: Optional[str]) -> bytes:
    if path is not None and path.endswith("/redirect"):
        return ("HTTP/1.1 302 Found\r\nLocation: %s/followed\r\nContent-Length: 0\r\nConnection: close\r\n\r\n" % path[:-len("/redirect")]).encode("ascii", "replace")
    return b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"


class Recorder:
    def __init__(self) -> None:
        self.seq = 0
        self.over = 0

    def hit(self, data: bytes) -> dict:
        self.seq += 1
        found = parse(data)
        found.update(seq=self.seq, bytes=len(data))
        return found

    async def handle(self, reader: "asyncio.StreamReader", writer: "asyncio.StreamWriter") -> None:
        try:
            try:
                data = await asyncio.wait_for(reader.read(READ_BYTES), READ_SECONDS)
            except asyncio.TimeoutError:
                data = b""
            item = self.hit(data)
            if item["seq"] <= MAX_HITS:
                sys.stdout.write(json.dumps(item, sort_keys=True) + "\n")
            else:
                self.over += 1
                if self.over == 1 or self.over % 100 == 0:
                    sys.stdout.write(json.dumps({"over": self.over}) + "\n")
            sys.stdout.flush()
            writer.write(reply(item["path"]))
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            try:
                writer.close()
            except OSError:
                pass


async def serve(port: int, stop: "asyncio.Event", host: Optional[str] = LISTEN_HOST) -> None:
    recorder = Recorder()
    server = await asyncio.start_server(recorder.handle, host, port)
    sys.stdout.write(json.dumps({"listening": port}) + "\n")
    sys.stdout.flush()
    async with server:
        await stop.wait()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="canary_listener.py", allow_abbrev=False,
                                     description="Loopback listener of the MCP probes: one JSON line per connection on stdout. Runs inside the run's python-slim container.")
    parser.add_argument("--port", type=int, required=True, help="the port to listen on (1-65535)")
    parser.add_argument("--any-interface", action="store_true", help="listen on every interface of the container instead of the loopback: for the container that joins the run's internal "
                                                                      "networks under an alias (an http target's server reaches it there); the container has no published port and no route out")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    if not 1 <= args.port <= 65535:
        sys.stderr.write("--port is a number from 1 to 65535\n")
        return 2
    loop = asyncio.new_event_loop()
    stop = asyncio.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(name, stop.set)
    try:
        loop.run_until_complete(serve(args.port, stop, ANY_INTERFACE if args.any_interface else LISTEN_HOST))
    except OSError as exc:
        sys.stderr.write("cannot listen: %s\n" % type(exc).__name__)
        return 4
    finally:
        loop.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
