"""A TCP relay that runs inside the sandbox's forwarder container and inside a publisher container.

Each `--map HOST:PORT=SERVICE:PORT` makes the container listen on HOST:PORT and relay every connection
to SERVICE:PORT on the sandbox's internal network. In the forwarder HOST is `127.0.0.1`, so a scanner container that
joins its network namespace reaches the app under test at the same loopback address as the host browser does. A
publisher (`publish.py`, the container that opens the host's loopback ports) starts it with `--listen 0.0.0.0`, because Docker
publishes a container port on the host only when the process listens on the container's own interface. Limits: HOST is
the `--listen` address, `127.0.0.1` unless the caller says `0.0.0.0` (`parse_map` refuses anything else), at most 256
connections per listener, 300 seconds without traffic ends a connection. Standard library only, so it runs from a plain
Python image.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import asyncio
import re
import signal
import threading
import time
from typing import List, Optional, Sequence, Tuple

LISTEN_HOST = "127.0.0.1"
ANY_HOST = "0.0.0.0"                      # a publisher only: `publish.py` is the one caller that passes `--listen 0.0.0.0`
LISTEN_HOSTS = (LISTEN_HOST, ANY_HOST)
MAX_CONNECTIONS = 256
IDLE_SECONDS = 300
CHUNK = 65536
_HOST_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,252}", re.ASCII)       # a Compose service name may start with an underscore
_PORT_RE = re.compile(r"[0-9]{1,5}", re.ASCII)

Mapping = Tuple[str, int, str, int]


def _port(text: str) -> int:
    if _PORT_RE.fullmatch(text) is None or not 1 <= int(text) <= 65535:
        raise ValueError("a port is a number from 1 to 65535")
    return int(text)


def parse_map(text: str, listen: str = LISTEN_HOST) -> Mapping:
    """`HOST:PORT=SERVICE:PORT` as `(host, port, service, port)`; ValueError unless HOST is `listen`, which is 127.0.0.1 or 0.0.0.0."""
    if listen not in LISTEN_HOSTS:
        raise ValueError("the forwarder listens on %s or %s only" % LISTEN_HOSTS)
    left, sep, right = str(text).partition("=")
    if not sep or "=" in right:
        raise ValueError("a map is HOST:PORT=SERVICE:PORT")
    lhost, lsep, lport = left.rpartition(":")
    thost, tsep, tport = right.rpartition(":")
    if not lsep or not tsep:
        raise ValueError("a map is HOST:PORT=SERVICE:PORT")
    if lhost != listen:
        raise ValueError("the forwarder listens on %s only" % listen)
    if _HOST_RE.fullmatch(thost) is None:
        raise ValueError("the service is a host name")
    return lhost, _port(lport), thost, _port(tport)


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, activity: List[float]) -> None:
    try:
        while True:
            try:
                data = await asyncio.wait_for(reader.read(CHUNK), timeout=IDLE_SECONDS)
            except asyncio.TimeoutError:
                if time.monotonic() - activity[0] >= IDLE_SECONDS:
                    return
                continue
            if not data:
                return
            activity[0] = time.monotonic()
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        return


async def _close(writer: asyncio.StreamWriter) -> None:
    try:
        writer.close()
        await writer.wait_closed()
    except (ConnectionError, OSError):
        pass


def _handler(thost: str, tport: int, live: List[int]):
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if live[0] >= MAX_CONNECTIONS:
            await _close(writer)
            return
        live[0] += 1
        try:
            try:
                up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(thost, tport), timeout=10)
            except (OSError, asyncio.TimeoutError):
                return
            activity = [time.monotonic()]
            tasks = [asyncio.ensure_future(_pump(reader, up_writer, activity)),
                     asyncio.ensure_future(_pump(up_reader, writer, activity))]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await _close(up_writer)
        finally:
            live[0] -= 1
            await _close(writer)
    return handle


async def _serve(maps: Sequence[Mapping], ready: Optional[threading.Event], stop: Optional[threading.Event]) -> None:
    servers = []
    try:
        for lhost, lport, thost, tport in maps:
            servers.append(await asyncio.start_server(_handler(thost, tport, [0]), lhost, lport))
        if ready is not None:
            ready.set()
        while stop is None or not stop.is_set():
            await asyncio.sleep(0.1)
    finally:
        for server in servers:
            server.close()
        for server in servers:
            await server.wait_closed()


def serve(maps: Sequence[Mapping], *, ready: Optional[threading.Event] = None,
          stop: Optional[threading.Event] = None) -> None:
    """Relay until `stop` is set (or forever without it). `ready` is set once every listener is bound."""
    asyncio.run(_serve(list(maps), ready, stop))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="forwarder.py", description="Loopback TCP relay for the sandbox.")
    parser.add_argument("--listen", default=LISTEN_HOST, choices=LISTEN_HOSTS,
                        help="the address every listener binds: 127.0.0.1 (default), or 0.0.0.0 in a publisher container")
    parser.add_argument("--map", action="append", required=True, metavar="MAP", dest="maps",
                        help="HOST:PORT=SERVICE:PORT, HOST is the --listen address; repeat for more listeners")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    try:
        maps = [parse_map(m, args.listen) for m in args.maps]
    except ValueError as exc:
        sys.stderr.write("forwarder: %s\n" % exc)
        return 2
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    try:
        serve(maps, stop=stop)
    except OSError as exc:
        sys.stderr.write("forwarder: cannot listen: %s\n" % (exc.strerror or type(exc).__name__))
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
