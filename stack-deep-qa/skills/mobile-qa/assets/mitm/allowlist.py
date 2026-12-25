"""A mitmproxy addon that lets a captured device reach the scope's origins and nothing else: `mitmdump -s allowlist.py --set allowlist_file=PATH`.

The file named by `allowlist_file` is a JSON document, `{"schema": "deep-qa/proxy-allowlist@1", "allow": [["host", port], ...]}`, written by `traffic_cmd.py` from the
backends of the app target and the scope's `third_party` origins. A connection to a host and port that is not on it is killed before the proxy opens any
connection upstream: at the CONNECT (`http_connect`), at the moment the proxy is about to connect to a server (`server_connect`), and at a plain request
(`request`). A name is compared as written (lower case, no trailing dot): nothing is resolved, so an IP literal passes only when it is listed itself, and a listed
name never lets the address it resolves to through. A missing, unreadable or malformed file allows nothing.

This file imports mitmproxy and the standard library only: it is copied to the host that runs the proxy and nothing else of the plugin goes with it.
"""
from __future__ import annotations

import ipaddress
import json
import logging
from typing import Any, List, Optional, Sequence, Tuple

from mitmproxy import ctx

SCHEMA = "deep-qa/proxy-allowlist@1"
MAX_ENTRIES = 1000
MAX_BYTES = 256 * 1024
BLOCKED_MARK = "deep-qa-blocked"          # the proxy's log line for one refused pair: `traffic_cmd.py` counts them
MAX_LOGGED = 50                           # distinct refused pairs that are written to the log
REFUSAL = "deep-qa: this origin is not on the allow list"

log = logging.getLogger("deep-qa.allowlist")


def _name(host: str) -> str:
    """`host` as it is compared: lower case, no brackets, no trailing dot, an IP literal in its canonical spelling."""
    text = host.strip().lower()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    if text.endswith("."):
        text = text[:-1]
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return text


def allowed(host: str, port: int, allow: Sequence[Tuple[str, int]]) -> bool:
    """Whether a connection to `host` and `port` is on `allow`, a list of `(host, port)` pairs. Both must match one pair; nothing is resolved and nothing matches
    a pattern, so a name never covers an address and an address never covers a name."""
    if not isinstance(host, str) or not host or isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        return False
    here = _name(host)
    for entry in allow:
        try:
            listed_host, listed_port = entry
        except (TypeError, ValueError):
            continue
        if isinstance(listed_host, str) and listed_port == port and _name(listed_host) == here:
            return True
    return False


def read_allow(path: str) -> List[Tuple[str, int]]:
    """The pairs of the allow-list file; an empty list (allow nothing) for a file that is missing, too large or not the expected document."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
    except (OSError, ValueError):
        return []
    if len(raw) > MAX_BYTES:
        return []
    try:
        document = json.loads(raw.decode("utf-8"))
    except ValueError:
        return []
    items = document.get("allow") if isinstance(document, dict) and document.get("schema") == SCHEMA else None
    if not isinstance(items, list) or len(items) > MAX_ENTRIES:
        return []
    pairs: List[Tuple[str, int]] = []
    for item in items:
        if isinstance(item, list) and len(item) == 2 and isinstance(item[0], str) and isinstance(item[1], int) and not isinstance(item[1], bool):
            pairs.append((item[0], item[1]))
        else:
            return []                                  # one bad entry makes the whole file untrustworthy
    return pairs


class Allowlist:
    """The addon: refuses what `allowed` does not take."""

    def __init__(self) -> None:
        self._allow: Optional[List[Tuple[str, int]]] = None
        self._logged: set = set()

    def load(self, loader: Any) -> None:
        loader.add_option("allowlist_file", str, "", "A JSON file of the host and port pairs that the device may reach (deep-qa).")

    def _pairs(self) -> List[Tuple[str, int]]:
        if self._allow is None:
            path = getattr(ctx.options, "allowlist_file", "") or ""
            self._allow = read_allow(path) if path else []
            if not self._allow:
                log.error("%s: the allow list is empty or unreadable: every connection is refused", BLOCKED_MARK)
        return self._allow

    def _refuse(self, host: object, port: object) -> None:
        key = (str(host), str(port))
        if key not in self._logged and len(self._logged) < MAX_LOGGED:
            self._logged.add(key)
            log.warning("%s %s:%s", BLOCKED_MARK, key[0][:253], key[1][:5])

    def _check(self, host: object, port: object) -> bool:
        if isinstance(host, str) and isinstance(port, int) and allowed(host, port, self._pairs()):
            return True
        self._refuse(host, port)
        return False

    def _flow(self, flow: Any) -> None:
        asked = flow.request
        if not self._check(getattr(asked, "host", None), getattr(asked, "port", None)):
            flow.kill()

    def http_connect(self, flow: Any) -> None:
        self._flow(flow)

    def request(self, flow: Any) -> None:
        self._flow(flow)

    def server_connect(self, data: Any) -> None:
        address = getattr(data.server, "address", None)
        if isinstance(address, tuple) and len(address) >= 2 and self._check(address[0], address[1]):
            return
        data.server.error = REFUSAL


addons = [Allowlist()]
