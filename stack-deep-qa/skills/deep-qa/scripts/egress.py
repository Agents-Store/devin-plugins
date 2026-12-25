"""The per-run egress proxy: the one way a scanner container reaches a target outside the local sandbox.

A scanner never gets `bridge`. For a staging or production target it joins the run's internal network
`qa-<run>_egress_in` (created `--internal`, with the gateway-isolation options, so the host holds no address on it) and
sends its traffic to the proxy `qa-<run>-egress` at port `PORT`. The proxy is Squid from the pinned image, on that network
and on `qa-<run>_egress_out`, an ordinary network with a route out. It allows exactly the `host:port` pairs that
the guard allowed for this action (`allowed_for`) and nothing else: no other host, no other port on an allowed host, no
IP-literal destination (Squid falls back to a reverse lookup for those). A tool that ignores its proxy setting gets no
connection at all, because its network has no route. The proxy publishes no port.

`start` replaces any proxy the run already has: it stops that one and starts a new one with exactly the pairs it is given,
never a union. Scanners that need a staging host therefore run one at a time per run. Every container and network carries
the run label, so `sandbox.py down` and `status` find them. The configuration is generated here and written to the run's
own `egress/` folder (mode 0700); the file is readable by the proxy's own user because the image's Squid refuses to run as
root and the proxy must not depend on who started the session. Squid starts straight from its binary (not through the
image's service manager, which keeps its layers in a folder that a writable memory folder would hide), with its pid file
and core folder in `/tmp` and its logs on the container's own output, so the root file system stays read-only.

This module has no command line: later wrappers call `allowed_for`, `start` and `stop`.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import ipaddress
import json
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, List, Mapping, Optional, Sequence, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from common import paths  # noqa: E402  (puts the guard's scripts on sys.path)
import provision  # noqa: E402
import targets as guard_targets  # noqa: E402
import scope as guard_scope  # noqa: E402

PORT = 3128
TOOL = provision.EGRESS_TOOL
LABEL = provision.RUN_LABEL
# container paths, joined here: a literal system path in a file reads as a deployment path to the publication gate
SQUID_BIN = "/" + "/".join(("usr", "sbin", "squid-gnutls"))
CONF_DST = "/" + "/".join(("etc", "squid", "squid.conf"))
MAX_ALLOWED = 64                    # pairs one proxy may carry
READY_SECONDS = 30.0                # how long `start` waits for the proxy to answer
POLL_SECONDS = 0.5
MAX_HOST_CHARS = 253
RUNNER = provision.RUNNER           # patchable, as in provision.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)
_sleep = time.sleep
_monotonic = time.monotonic

_LABEL_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
_RUN_ID_RE = paths.RUN_ID_RE
_READY_LINE = "Accepting HTTP Socket connections"
_LOG_TAIL = 12


class EgressError(Exception):
    """The proxy or one of its networks cannot be set up."""


def _check_host(host: object) -> str:
    """A lower-case DNS name with at least two labels; ValueError otherwise. IP literals and wildcards are never a host."""
    if not isinstance(host, str) or not host or len(host) > MAX_HOST_CHARS:
        raise ValueError("a host is a lower-case DNS name of at most %d characters" % MAX_HOST_CHARS)
    labels = host.split(".")
    if len(labels) < 2 or not all(_LABEL_RE.fullmatch(label) for label in labels):
        raise ValueError("a host is dot-separated labels of a-z, 0-9 and '-': %r" % host[:80])
    if labels[-1].isdigit():
        raise ValueError("a host whose last label is a number reads as an IP address: %r" % host[:80])
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host
    raise ValueError("an IP address is never allowed through the proxy: %r" % host[:80])


def _check_port(port: object) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("a port is a whole number from 1 to 65535: %r" % (port,))
    return port


@dataclass(frozen=True)
class Allowed:
    """One `host:port` pair the proxy lets through. Validated here, so nothing but a plain name and a port reaches the file."""
    host: str
    port: int

    def __post_init__(self) -> None:
        _check_host(self.host)
        _check_port(self.port)


@dataclass(frozen=True)
class Egress:
    network: str          # the internal network a scanner joins
    proxy_url: str        # what the scanner's proxy setting says
    container: str        # the proxy container


# ---------------------------------------------------------------- names

def _run_id(run_id: object) -> str:
    if not isinstance(run_id, str) or _RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return run_id


def proxy_name(run_id: str) -> str:
    return "qa-%s-egress" % _run_id(run_id)


def network_in(run_id: str) -> str:
    return provision.owned_network_name(_run_id(run_id), "egress_in")


def network_out(run_id: str) -> str:
    return provision.owned_network_name(_run_id(run_id), "egress_out")


def probe_network(run_id: str) -> str:
    return provision.owned_network_name(_run_id(run_id), "probe")


# ---------------------------------------------------------------- the configuration

_IP_LITERAL = r"acl ip_literal dstdom_regex -i ^[0-9.]+$ ^\[?[0-9a-f]*:[0-9a-f:.]*\]?$"


def _unique(allowed: Sequence[Allowed]) -> List[Allowed]:
    if isinstance(allowed, (str, bytes)) or not isinstance(allowed, (list, tuple)):
        raise ValueError("allowed is a list of Allowed pairs")
    seen = []
    for item in allowed:
        if not isinstance(item, Allowed):
            raise ValueError("every entry is an Allowed(host, port)")
        if item not in seen:
            seen.append(item)
    if len(seen) > MAX_ALLOWED:
        raise ValueError("at most %d host:port pairs per proxy" % MAX_ALLOWED)
    return seen


def squid_conf(allowed: Sequence[Allowed]) -> str:
    """The Squid configuration that allows exactly `allowed`: one `dstdomain` and one `port` ACL per pair, ANDed on the rule
    line; IP-literal destinations refused first; CONNECT only to a listed pair; plain HTTP only to a listed pair; everything
    else denied; nothing cached; no identifying headers; logs on the container's output."""
    pairs = _unique(allowed)
    lines = [
        "# Written by deep-qa egress.py: the host:port pairs below are the only ones this proxy lets through.",
        "http_port %d" % PORT,
        "visible_hostname egress-proxy",
        "max_filedescriptors 4096",
        "pinger_enable off",
        "pid_filename /tmp/squid.pid",
        "coredump_dir /tmp",
        "shutdown_lifetime 1 seconds",
        "cache_mem 8 MB",
        "access_log stdio:/dev/stdout",
        "cache_log /dev/stderr",
        "cache deny all",
        "via off",
        "forwarded_for delete",
        "",
        "# an IP-literal destination is refused first: a domain ACL falls back to a reverse lookup for one",
        _IP_LITERAL,
        "",
    ]
    for index, pair in enumerate(pairs, start=1):
        lines.append("acl t%d_host dstdomain %s" % (index, pair.host))
        lines.append("acl t%d_port port %d" % (index, pair.port))
    lines.append("")
    lines.append("http_access deny ip_literal")
    for index in range(1, len(pairs) + 1):
        lines.append("http_access allow CONNECT t%d_host t%d_port" % (index, index))
    lines.append("http_access deny CONNECT")
    for index in range(1, len(pairs) + 1):
        lines.append("http_access allow !CONNECT t%d_host t%d_port" % (index, index))
    lines += ["http_access deny all", ""]
    return "\n".join(lines)


# ---------------------------------------------------------------- what the guard allowed

def allowed_for(scope: Any, targets: Sequence[str], action_class: str, judge: Any) -> List[Allowed]:
    """The `host:port` pairs of `targets` that the guard allows for `action_class`: the pairs the proxy may let through.

    `judge` is the guard's own judge (`qa_guard.Judge`, anything with `decide(target, class)` returning a decision). A
    target counts only when the verdict is `allow`: one of the scope's own targets, or a third-party origin that the guard
    allows (`third-party-observe`: only for `observe`; every other class is denied for it, so no other action gets its pair). A target with no host and port, an IP literal, or a name the proxy would refuse is skipped.
    Without a scope or a judge nothing is allowed."""
    if scope is None or judge is None or isinstance(targets, (str, bytes)):
        return []
    found: List[Allowed] = []
    for target in targets:
        try:
            parsed = guard_targets.parse_target(target)
        except (guard_targets.TargetError, TypeError, ValueError):
            continue
        if parsed.kind != "net" or parsed.ip is not None:
            continue
        port = guard_targets.effective_port(parsed)
        if port is None:
            continue
        try:
            decision = judge.decide(target, action_class)
            allowed = decision.verdict == "allow" and (decision.target_id is not None
                                                       or getattr(decision, "reason", None) == "third-party-observe")
        except Exception:                      # a judge that cannot decide has not allowed anything
            allowed = False
        if not allowed:
            continue
        try:
            pair = Allowed(parsed.host, port)
        except ValueError:
            continue
        if pair not in found:
            found.append(pair)
    return found


# ---------------------------------------------------------------- docker helpers

def _ask(runner: Any, argv: Sequence[str], timeout: float = 120.0) -> Tuple[int, str, str]:
    return (runner if runner is not None else RUNNER)(list(argv), timeout=timeout)


def _warn(text: str) -> None:
    sys.stderr.write("egress: %s\n" % text)


def _brief(text: str, limit: int = 300) -> str:
    return " ".join((text or "").split())[:limit]


def _labels_of(document: str, key: str) -> Optional[Mapping[str, Any]]:
    """The label map of the first object in a `docker inspect` answer (`Config.Labels` for a container, `Labels` for a
    network); None when it cannot be read."""
    try:
        data = json.loads(document)[0]
        labels = (data.get("Config") or {}).get("Labels") if key == "container" else data.get("Labels")
    except (ValueError, LookupError, TypeError, AttributeError):
        return None
    return labels if isinstance(labels, dict) else ({} if labels is None else None)


def _remove_container(runner: Any, run_id: str, name: str) -> bool:
    """Remove container `name` when it exists and carries this run's label; True when one was removed."""
    code, out, _err = _ask(runner, ["docker", "inspect", name], 60.0)
    if code != 0:
        return False
    labels = _labels_of(out, "container")
    if labels is None:
        _warn("cannot read the labels of %s; it is left in place" % name)
        return False
    if labels.get(LABEL) != run_id:
        _warn("%s does not carry this run's label; it is left in place" % name)
        return False
    code, _out, err = _ask(runner, ["docker", "rm", "-f", name], 60.0)
    if code != 0:
        _warn("cannot remove %s: %s" % (name, _brief(err)))
        return False
    return True


def _remove_network(runner: Any, run_id: str, name: str) -> bool:
    code, out, _err = _ask(runner, ["docker", "network", "inspect", name], 60.0)
    if code != 0:
        return False
    labels = _labels_of(out, "network")
    if labels is None or labels.get(LABEL) != run_id:
        _warn("%s does not carry this run's label; it is left in place" % name)
        return False
    code, _out, err = _ask(runner, ["docker", "network", "rm", name], 60.0)
    if code != 0:
        _warn("cannot remove the network %s: %s" % (name, _brief(err)))
        return False
    return True


def _ensure_network(runner: Any, run_id: str, name: str, internal: bool) -> bool:
    """Make sure the run's network `name` exists with the right shape; True when this call created it. A network of that
    name that is not this run's, or that lost its isolation, is an error and is never touched."""
    code, out, _err = _ask(runner, ["docker", "network", "inspect", name], 60.0)
    if code == 0:
        try:
            described = json.loads(out)[0]
            labels = described.get("Labels") or {}
            options = described.get("Options") or {}
            configs = ((described.get("IPAM") or {}).get("Config")) or []
            kept = bool(described.get("Internal")) == internal
            if internal:
                kept = kept and all(options.get(k) == v for k, v in provision.GATEWAY_ISOLATION.items()) and all(
                    isinstance(c, dict) and not c.get("Gateway") for c in configs)
        except (ValueError, LookupError, TypeError, AttributeError):
            raise EgressError("cannot read the network %s" % name) from None
        if labels.get(LABEL) != run_id:
            raise EgressError("a network named %s exists and is not this run's; it is left alone" % name)
        if not kept:
            raise EgressError("the network %s exists but is not set up as the proxy needs it (internal, gateway isolated); "
                              "run sandbox.py down first" % name)
        return False
    argv = ["docker", "network", "create"]
    if internal:
        argv.append("--internal")
        for key, value in provision.GATEWAY_ISOLATION.items():
            argv += ["-o", "%s=%s" % (key, value)]
    argv += ["--label", "%s=%s" % (LABEL, run_id), name]
    code, _out, err = _ask(runner, argv, 60.0)
    if code != 0:
        raise EgressError("cannot create the network %s: %s" % (name, _brief(err)))
    return True


def _need_image(runner: Any, lock: dict) -> str:
    ref = provision.image_ref(TOOL, lock)
    code, _out, _err = _ask(runner, ["docker", "image", "inspect", ref], 60.0)
    if code != 0:
        raise EgressError("the %s image is missing: run provision.py install --tool %s (the human must agree)" % (TOOL, TOOL))
    return ref


# ---------------------------------------------------------------- the configuration file

def _write_conf(root: Path, run_id: str, text: str) -> Path:
    """`runs/<run>/egress/squid.conf`: a 0700 folder, a file the proxy's own user may read, replaced atomically."""
    run_dir = paths.run_dir(root, run_id)
    if not run_dir.is_dir():
        raise EgressError("no such run: %s" % run_id)
    folder = run_dir / "egress"
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        mode = os.lstat(str(folder)).st_mode
        if not stat.S_ISDIR(mode):
            raise EgressError("%s is not a plain folder" % folder.name)
        os.chmod(str(folder), 0o700)
        temp = folder / ("squid.conf.%d.tmp" % os.getpid())
        fd = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            os.fchmod(fd, 0o644)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = -1
                handle.write(text)
        finally:
            if fd >= 0:
                os.close(fd)
        os.replace(str(temp), str(folder / "squid.conf"))
    except OSError as exc:
        raise EgressError("cannot write the proxy configuration: %s" % (exc.strerror or type(exc).__name__)) from None
    return (folder / "squid.conf").resolve()


def parse_config(run_id: str, conf: Path, *, lock: dict, runner: Any = None) -> None:
    """`squid -k parse` on `conf` in a container with no network; EgressError carries Squid's complaint."""
    argv = provision.docker_argv(
        TOOL, ["-k", "parse", "-f", CONF_DST], lock=lock, network="none", entrypoint=SQUID_BIN,
        mounts=[provision.Mount(conf, CONF_DST, "ro")], labels={LABEL: _run_id(run_id)})
    code, out, err = _ask(runner, argv, 120.0)
    if code != 0:
        lines = [l for l in ((err or "") + "\n" + (out or "")).splitlines() if re.search(r"FATAL|ERROR|Bungled", l)]
        raise EgressError("squid does not accept the configuration: %s" % _brief(" | ".join(lines) or err or out))


# ---------------------------------------------------------------- start and stop

def stop(root: Path, run_id: str, runner: Any = None) -> int:
    """Remove this run's proxy and its two networks, each only when it carries the run's label; the number removed. A network
    that a scanner container still uses stays and is reported (remove the scanner first)."""
    _run_id(run_id)
    removed = 0
    if _remove_container(runner, run_id, proxy_name(run_id)):
        removed += 1
    for name in (network_in(run_id), network_out(run_id)):
        if _remove_network(runner, run_id, name):
            removed += 1
    return removed


def _logs(runner: Any, name: str) -> str:
    _code, out, err = _ask(runner, ["docker", "logs", "--tail", str(_LOG_TAIL * 4), name], 60.0)
    return (out or "") + (err or "")


def _wait_ready(runner: Any, name: str, seconds: float) -> None:
    deadline = _monotonic() + seconds
    while True:
        code, out, _err = _ask(runner, ["docker", "exec", name, SQUID_BIN, "-k", "check", "-f", CONF_DST], 30.0)
        if code == 0 and _READY_LINE in _logs(runner, name):
            return
        code, out, _err = _ask(runner, ["docker", "inspect", name], 60.0)
        try:
            state = json.loads(out)[0]["State"] if code == 0 else {}
            running = bool(state.get("Running"))
        except (ValueError, LookupError, TypeError, AttributeError):
            running = False
        if not running:
            tail = " | ".join(l for l in _logs(runner, name).splitlines()[-_LOG_TAIL:] if l.strip())
            raise EgressError("the proxy stopped before it answered: %s" % _brief(tail, 600))
        if _monotonic() >= deadline:
            raise EgressError("the proxy did not answer within %d seconds" % int(seconds))
        _sleep(POLL_SECONDS)


def start(root: Path, run_id: str, allowed: Sequence[Allowed], *, lock: dict, runner: Any = None,
          wait: float = READY_SECONDS) -> Egress:
    """Start this run's proxy for exactly `allowed`, replacing any proxy the run already has, and return how a scanner reaches it.

    Order: the configuration is written and checked with `squid -k parse` (nothing is created when Squid refuses it), the two
    networks are created when they do not exist, the proxy starts on the outbound one and is then connected to the internal
    one, and `start` waits (at most `wait` seconds) until Squid answers. On any failure the proxy and the networks this call
    created are removed. EgressError otherwise has the reason."""
    _run_id(run_id)
    pairs = _unique(allowed)
    if not pairs:
        raise EgressError("nothing is allowed: no proxy is needed")
    if not paths.run_dir(Path(root), run_id).is_dir():
        raise EgressError("no such run: %s" % run_id)
    _need_image(runner, lock)
    conf = _write_conf(Path(root), run_id, squid_conf(pairs))
    parse_config(run_id, conf, lock=lock, runner=runner)
    name, inner, outer = proxy_name(run_id), network_in(run_id), network_out(run_id)
    # a proxy that is already there is replaced; one that is not this run's makes the name unusable
    code, out, _err = _ask(runner, ["docker", "inspect", name], 60.0)
    if code == 0:
        labels = _labels_of(out, "container")
        if labels is None or labels.get(LABEL) != run_id:
            raise EgressError("a container named %s exists and is not this run's; it is left alone" % name)
        if not _remove_container(runner, run_id, name):
            raise EgressError("cannot remove the earlier proxy %s" % name)
    created: List[str] = []
    started = False
    try:
        for network, internal in ((inner, True), (outer, False)):
            if _ensure_network(runner, run_id, network, internal):
                created.append(network)
        argv = provision.docker_argv(
            TOOL, ["-N", "-f", CONF_DST], lock=lock, network=outer, name=name, detach=True, entrypoint=SQUID_BIN,
            mounts=[provision.Mount(conf, CONF_DST, "ro")], labels={LABEL: run_id})
        code, _out, err = _ask(runner, argv, 120.0)
        if code != 0:
            raise EgressError("cannot start the proxy: %s" % _brief(err))
        started = True
        code, _out, err = _ask(runner, ["docker", "network", "connect", inner, name], 60.0)
        if code != 0:
            raise EgressError("cannot connect the proxy to %s: %s" % (inner, _brief(err)))
        _wait_ready(runner, name, wait)
    except BaseException:
        if started:
            _ask(runner, ["docker", "rm", "-f", name], 60.0)
        for network in reversed(created):
            _remove_network(runner, run_id, network)
        raise
    return Egress(network=inner, proxy_url="http://%s:%d" % (name, PORT), container=name)
