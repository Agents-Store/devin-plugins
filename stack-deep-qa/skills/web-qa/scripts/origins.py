"""The browser origin policy: what the browser of a web run may reach, taken from the human-written scope.

`build` turns the scope's targets and third parties into `deep-qa/browser-policy@1` and a playwright-cli config. A target of
env `production` whose classes do not hold `mutate` is listed under `third_party` (reads only: `GET`, `HEAD`, `OPTIONS`) and again
under `read_only_targets`, which the fixture reads to keep recording that origin's 5xx responses.
The policy is enforced in three layers: a route allowlist in the Playwright fixture, closed WebSockets and no
service workers, and a Chromium host-resolver rule that sends every unlisted host name nowhere (which also stops
redirect hops, which routes do not see). The rule lists every scope host, IP literals included: Chromium maps a literal
address to nothing as well, so a scope with an IP host would otherwise fail closed (IPv6 is listed bare, without
brackets: the bracketed form does not match). `allowed` here and `allowed` in `assets/policy.ts` are the same
algorithm. The playwright-cli config is no security boundary: its README says so, and the guard wrapper and
the resolver rule are. Exit codes: 0 ok, 2 usage, 5 scope or state invalid.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import paths, write_json_atomic  # noqa: E402
import provision  # noqa: E402
import qa_guard  # noqa: E402
import scope as scope_module  # noqa: E402
import targets  # noqa: E402

POLICY_SCHEMA = "deep-qa/browser-policy@1"
READ_METHODS = ("GET", "HEAD", "OPTIONS")
POLICY_FILE = "browser-policy.json"
CLI_CONFIG_FILE = "cli.config.json"
SKIP_REASON = "not expanded for the browser: list concrete hosts"
NON_ASCII_REASON = "not expanded for the browser: the host is not plain ASCII or cannot be read"
CHROMIUM_GLOB = "chromium-*/chrome-linux*/chrome"

_DEFAULT_PORTS = {"http": 80, "ws": 80, "https": 443, "wss": 443}
_PREFIX_KINDS = ("app", "bot", "mcp", "cli")
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")
_HOST_RE = re.compile(r"^[a-z0-9._-]+$")
_IPV6_RE = re.compile(r"^[0-9a-f:.]+$")
_PORT_RE = re.compile(r"^[0-9]{1,5}$")
_AUTHORITY_END = re.compile(r"[/?#]")

Origin = Dict[str, Any]


# ---------------------------------------------------------------- the decision (mirrors assets/policy.ts)

def parse_origin(url: str) -> Optional[Tuple[str, str, int]]:
    """(scheme, host, port) of an http, https, ws or wss URL; None for anything else, or for a URL that a browser
    and this parser could read differently: control characters, spaces, backslashes, non-ASCII, odd hosts."""
    found = _SCHEME_RE.match(url)
    if found is None:
        return None
    scheme = found.group(1).lower()
    if scheme not in _DEFAULT_PORTS:
        return None
    if any(ord(c) <= 0x20 or ord(c) >= 0x7F or c == "\\" for c in url):
        return None
    rest = url[found.end():]
    if not rest.startswith("//"):
        return None
    authority = _AUTHORITY_END.split(rest[2:], 1)[0]
    host_port = authority[authority.rfind("@") + 1:]
    if host_port.startswith("["):
        end = host_port.find("]")
        if end < 0:
            return None
        host = host_port[1:end].lower()
        tail = host_port[end + 1:]
        if tail != "" and not tail.startswith(":"):
            return None
        port_text = tail[1:]
        if _IPV6_RE.match(host) is None or ":" not in host:
            return None
    else:
        colon = host_port.find(":")
        host = (host_port if colon < 0 else host_port[:colon]).lower()
        port_text = "" if colon < 0 else host_port[colon + 1:]
        if host.endswith("."):
            host = host[:-1]
        if _HOST_RE.match(host) is None:
            return None
    port = _DEFAULT_PORTS[scheme]
    if port_text != "":
        if _PORT_RE.match(port_text) is None:
            return None
        port = int(port_text)
        if port < 1 or port > 65535:
            return None
    return scheme, host, port


def _matches(entry: Mapping[str, Any], origin: Tuple[str, str, int]) -> bool:
    scheme, host, port = origin
    scheme = {"ws": "http", "wss": "https"}.get(scheme, scheme)
    return (entry["scheme"] in ("*", scheme) and entry["port"] in ("*", port) and entry["host"] == host)


def allowed(policy: Mapping[str, Any], url: str, method: str = "GET") -> bool:
    """Whether the browser may request `url` with `method` under `policy`."""
    if not isinstance(url, str):
        return False
    found = _SCHEME_RE.match(url)
    if found is None:
        return False
    scheme = found.group(1).lower()
    if scheme in ("data", "blob"):
        return True
    if scheme == "about":
        return url == "about:blank"
    origin = parse_origin(url)
    if origin is None:
        return False
    if any(_matches(entry, origin) for entry in policy["targets"]):
        return True
    reads = [m.upper() for m in policy.get("third_party_methods", READ_METHODS)]
    return any(_matches(entry, origin) for entry in policy["third_party"]) and str(method).upper() in reads


# ---------------------------------------------------------------- building the policy

def _entry(scheme: str, host: str, port: Any) -> Origin:
    return {"scheme": scheme, "host": host, "port": port}


def _origin_entry(text: str) -> Optional[Origin]:
    """The exact origin of a url target or a third party; None when its host is not plain ASCII."""
    if not text.isascii():
        return None
    parsed = targets.parse_target(text)
    scheme = {"ws": "http", "wss": "https"}.get(parsed.scheme or "", parsed.scheme or "")
    port = parsed.port if parsed.port is not None else _DEFAULT_PORTS[scheme]
    return _entry(scheme, parsed.host, port)


def _add(entries: List[Origin], entry: Origin) -> None:
    if entry not in entries:
        entries.append(entry)


def build(view: Mapping[str, Any]) -> dict:
    """The browser policy of a scope view (`scope.public_view`). A target of env `production` whose classes do not hold `mutate`
    goes into `third_party` (reads only), not `targets`: the scope lets the run observe it, and a spec must not write to it."""
    listed: List[Origin] = []
    third: List[Origin] = []
    read_only: List[Origin] = []
    skipped: List[Dict[str, str]] = []
    for target in view.get("targets", []):
        kind, match, tid = target.get("kind"), str(target.get("match", "")), str(target.get("id", ""))
        if kind in _PREFIX_KINDS:
            continue                                # an app id, bot or command has no origin
        if kind == "cidr" or "*" in match:
            skipped.append({"target": tid, "reason": SKIP_REASON})
            continue
        try:
            if kind == "url":
                entry = _origin_entry(match)
            elif kind == "host":
                parsed = targets.parse_target(match) if match.isascii() else None
                entry = None if parsed is None else _entry("*", parsed.host, "*")
            else:
                entry = None
        except targets.TargetError:
            entry = None
        if entry is None:
            skipped.append({"target": tid, "reason": NON_ASCII_REASON})
        elif target.get("env") == "production" and "mutate" not in (target.get("classes") or []):
            _add(third, entry)                      # a production host the scope allows only to observe: reads (GET, HEAD, OPTIONS), never a write from a spec
            _add(read_only, entry)                  # still the app's own origin: the fixture records its 5xx responses, unlike a third party's
        else:
            _add(listed, entry)
    for number, origin in enumerate(view.get("third_party", [])):
        try:
            entry = _origin_entry(str(origin))
        except targets.TargetError:
            entry = None
        if entry is None:
            skipped.append({"target": "third_party[%d]" % number, "reason": NON_ASCII_REASON})
        else:
            _add(third, entry)
    # every host, IP literals included: Chromium's `MAP * ~NOTFOUND` maps a literal address too (IPv6 bare, no brackets)
    names = sorted({e["host"] for e in listed + third})
    rules = "MAP * ~NOTFOUND" + "".join(", EXCLUDE %s" % name for name in names)
    return {"schema": POLICY_SCHEMA, "targets": listed, "third_party": third, "read_only_targets": read_only,
            "third_party_methods": list(READ_METHODS), "host_resolver_rules": rules,
            "service_workers": "block", "skipped": skipped}


def _origin_text(scheme: str, host: str, port: Any) -> str:
    shown = "[%s]" % host if ":" in host else host
    return "%s://%s" % (scheme, shown) if port == _DEFAULT_PORTS[scheme] else "%s://%s:%s" % (scheme, shown, port)


def cli_config(policy: Mapping[str, Any], *, executable_path: Optional[str] = None) -> dict:
    """The playwright-cli config for `policy`. Keys checked against the @playwright/cli 0.1.25 README and its
    config schema: browser.{browserName,isolated,launchOptions,contextOptions}, network.allowedOrigins."""
    launch: Dict[str, Any] = {"headless": True, "args": ["--host-resolver-rules=" + policy["host_resolver_rules"]]}
    if executable_path:
        launch["executablePath"] = executable_path
    origins: List[str] = []
    for entry in policy["targets"] + policy["third_party"]:
        host, port = entry["host"], entry["port"]
        if entry["scheme"] == "*":
            for scheme in ("http", "https"):
                # playwright-cli reads `scheme://host:*` as any port, but only for a host without colons
                origins.append(_origin_text(scheme, host, _DEFAULT_PORTS[scheme]) if ":" in host
                               else "%s://%s:*" % (scheme, host))
        else:
            origins.append(_origin_text(entry["scheme"], host, port))
    return {"browser": {"browserName": "chromium", "isolated": True, "launchOptions": launch,
                        "contextOptions": {"serviceWorkers": policy["service_workers"]}},
            "network": {"allowedOrigins": sorted(set(origins))}}


# ---------------------------------------------------------------- files and the command line

def find_chromium(environ: Mapping[str, str]) -> Optional[Path]:
    """The one Chromium that the `playwright-chromium` install holds; None without an install or a single match."""
    try:
        lock = provision.load_lock()
        directory = provision.install_dir("playwright-chromium", lock, environ)
    except (provision.IntegrityError, ValueError, KeyError):
        return None
    found = sorted(p for p in directory.glob(CHROMIUM_GLOB) if p.is_file())
    return found[0] if len(found) == 1 else None


def policy_paths(root: Path, run_id: str) -> Tuple[Path, Path]:
    folder = paths.run_dir(root, run_id) / "web"
    return folder / POLICY_FILE, folder / CLI_CONFIG_FILE


def write_policy(root: Path, run_id: str, environ: Mapping[str, str]) -> Tuple[Path, Path, dict]:
    """Build the policy from the project's scope and write it with the playwright-cli config under `runs/<run>/web/`."""
    root = Path(root)
    run_folder = paths.run_dir(root, run_id)
    if not run_folder.is_dir():
        raise ValueError("no such run: %s" % run_id)
    state = qa_guard.load_state(root)
    if state.status != "ok" or state.scope is None:
        raise StateError("scope.yml is %s: a web run needs a valid scope" % state.status)
    policy = build(scope_module.public_view(state.scope))
    for item in policy["skipped"]:                  # the policy file keeps them, but nobody reads it: say it on screen, once per target
        if item["reason"] == SKIP_REASON:
            sys.stderr.write("target %s is not expanded for the browser: add a url or host target for each concrete site "
                             "(a wildcard or a network range is skipped)\n" % item["target"])
        else:
            sys.stderr.write("target %s is not expanded for the browser: its host is not plain ASCII or cannot be read\n" % item["target"])
    chromium = find_chromium(environ)
    if chromium is None:
        sys.stderr.write("playwright-chromium is not installed or has no single Chromium: the playwright-cli "
                         "config leaves executablePath out\n")
    policy_file, config_file = policy_paths(root, run_id)
    policy_file.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(policy_file, policy)
    write_json_atomic(config_file, cli_config(policy, executable_path=None if chromium is None else str(chromium)))
    return policy_file, config_file, policy


class StateError(Exception):
    """The scope or the run state cannot be used."""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="origins.py", description="The browser origin policy of a web run.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("build", help="write browser-policy.json and cli.config.json for a run")
    p.add_argument("--run", required=True)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root or ".").resolve()
    try:
        paths.check_state_dir(root)
        policy_file, config_file, _policy = write_policy(root, args.run, os.environ)
    except ValueError as exc:
        sys.stderr.write("%s\n" % exc)
        return 2
    except (StateError, paths.StateDirError) as exc:
        sys.stderr.write("%s\n" % exc)
        return 5
    except OSError as exc:
        sys.stderr.write("cannot read or write state: %s\n" % type(exc).__name__)
        return 5
    sys.stdout.write("%s\n%s\n" % (policy_file, config_file))
    return 0


if __name__ == "__main__":
    sys.exit(main())
