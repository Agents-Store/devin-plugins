"""The publishers (`qa-<run>-pub`, `qa-<run>-pub-<purpose>`): the only containers the sandbox creates on a non-internal network, and the only ones that open a port on the host.

A service under test lives on internal networks only (`sandbox.py`), and on this engine (Docker 29.8) a container on an internal
network gets no port mapping, so the host cannot reach it. The publisher is the way across. It is a container of the pinned
`python-slim` image on the run's own plain bridge `qa-<run>_publish`, started with one `-p 127.0.0.1::<slot>` per mapping (Docker
picks the host port, so the loopback number is never the caller's choice), and joined, after it started, to the run's internal networks.
Inside it `forwarder.py --listen 0.0.0.0` relays every slot to `<service>:<target>`; the names are resolved lazily, so a service that comes
up later or after a reset is found again. It never reaches the internet on its own account (it relays fixed targets and does not route),
and nothing else the sandbox creates is on a network with a route out: the forwarder that scanners share a network namespace with stays internal. (The egress proxy of a staging session, started by `egress.py`, is the one other container of a run on a network with a route out.)

One network `qa-<run>_publish` serves every publisher of the run (the sandbox's own, named `qa-<run>-pub`, and one per other purpose, such as
MobSF in `qa-<run>-pub-mobsf`). It is created idempotently and removed only with the run's other labelled networks by `sandbox.py down`;
`stop` removes one publisher alone, so a later user of the network never cuts the sandbox's ports. Everything carries the run label.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping as MappingT, Optional, Sequence

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from common import paths  # noqa: E402
from masking import mask_text  # noqa: E402
import provision  # noqa: E402
from provision import Mount, Publish  # noqa: E402

LABEL = provision.RUN_LABEL
TOOL = provision.FORWARDER_TOOL
SANDBOX = "sandbox"                    # the purpose of the sandbox's own publisher: the container `qa-<run>-pub`
SLOT_BASE = 18000                      # the container ports inside a publisher: SLOT_BASE + the index of the mapping
MAX_MAPS = provision.MAX_PUBLISH
ANY = "0.0.0.0"
LOOPBACK = "127.0.0.1"

RUNNER = provision.RUNNER              # patchable, as in provision.py: runner(argv, *, cwd, timeout) -> (code, out, err)

_PURPOSE_RE = re.compile(r"[a-z][a-z0-9]{0,19}", re.ASCII)
# A Compose service name is `[a-zA-Z0-9._-]+` (the Compose Specification). A name that starts with a dot or a dash is left out: it reads as an option
# or a relative name in the forwarder's own `--map` argument and in a DNS label; the forwarder's host rule (`forwarder._HOST_RE`) is the same.
_SERVICE_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,252}", re.ASCII)
_PORT_LINE_RE = re.compile(r"(\d{1,5})/tcp\s*->\s*(\S+):(\d{1,5})\s*", re.ASCII)


REMOTE_ENGINE = "remote Docker engine: run the work on a leased Docker host (remote.py)"      # the plugin never drives an engine from here: `remote.py` runs the plugin ON the lease, where the engine is local
UNKNOWN_ENGINE = ("cannot tell whether the Docker engine is on this machine (`docker context inspect` failed or gave an unreadable answer): "
                  "say so with DOCKER_HOST=unix://<socket path>")
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"


class PublishError(Exception):
    """A publisher could not be started, joined or read."""


class PortTaken(PublishError):
    """A host port that was asked for (`Map.host_port`) is already in use on this machine; `port` is that port."""

    def __init__(self, port: int) -> None:
        super().__init__("the host port %d is already in use on this machine" % port)
        self.port = port


@dataclass(frozen=True)
class Map:
    """One service port to open on the host: `service` is a Compose service (or a container) name on the internal networks. `host_port` pins the loopback port (1024 to 65535); None leaves it to Docker."""
    service: str
    target: int
    host_port: Optional[int] = None


@dataclass(frozen=True)
class Publisher:
    container: str
    ports: Dict[str, int]              # "service:target" -> the loopback host port Docker chose


def _run_id(run_id: object) -> str:
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return run_id


def network_name(run_id: str) -> str:
    """`qa-<run>_publish`, the run's plain bridge. ValueError unless `run_id` is a generated run id."""
    return provision.owned_network_name(_run_id(run_id), "publish")


def container_name(run_id: str, purpose: str) -> str:
    """`qa-<run>-pub` for the sandbox's own publisher, `qa-<run>-pub-<purpose>` for any other (lower-case letters and digits, 20 at most)."""
    _run_id(run_id)
    if not isinstance(purpose, str) or _PURPOSE_RE.fullmatch(purpose) is None:
        raise ValueError("a purpose is a lower-case word of letters and digits")
    return "qa-%s-pub" % run_id if purpose == SANDBOX else "qa-%s-pub-%s" % (run_id, purpose)


def _warn(text: str) -> None:
    sys.stderr.write("publish: %s\n" % mask_text(text)[:500])


def _brief(err: str) -> str:
    first = next((line.strip() for line in (err or "").splitlines() if line.strip()), "")
    return mask_text(first)[:300]


def _ask(runner: Any, root: Path, argv: Sequence[str], timeout: float = 60.0):
    ask = runner if runner is not None else RUNNER
    return ask(list(argv), cwd=str(root), timeout=timeout)


def refuse_remote_engine(root: Path, runner: Any = None) -> None:
    """PublishError (`REMOTE_ENGINE`: run the work on a leased Docker host, `remote.py`) unless the engine is on this machine: a `DOCKER_HOST` that is not `unix://`, or a
    current context whose endpoint is neither `unix://` nor `npipe://`. A context that cannot be read is refused too (the message names
    `DOCKER_HOST=unix://<socket path>` as the explicit way through). `start` runs it first, so no caller can open ports on a remote engine."""
    host = os.environ.get("DOCKER_HOST")
    if host:
        if not host.startswith("unix://"):
            raise PublishError(REMOTE_ENGINE)
        return
    code, out, _err = _ask(runner, Path(root), ["docker", "context", "inspect"])
    if code != 0:
        raise PublishError(UNKNOWN_ENGINE)                      # fails closed: an engine that cannot be placed is not assumed local
    try:
        endpoint = json.loads(out)[0]["Endpoints"]["docker"]["Host"]
    except (ValueError, LookupError, TypeError):
        raise PublishError(UNKNOWN_ENGINE)
    if not isinstance(endpoint, str):
        raise PublishError(UNKNOWN_ENGINE)
    if not endpoint.startswith(("unix://", "npipe://")):
        raise PublishError(REMOTE_ENGINE)


ISOLATION_PROBLEM = "did not keep the gateway-isolation options or has a gateway address"


def isolation_problem(described: object) -> Optional[str]:
    """Why the inspected network `described` is not gateway-isolated, or None: it must have kept every option of `provision.GATEWAY_ISOLATION`
    (`Options` is what the caller passed in, and a driver may ignore a key it does not know) and no IPAM entry may carry a gateway address (the
    effect is what counts). Anything else, an unreadable answer included, is a problem. Internal-ness is a separate question (`network_problem`)."""
    if not isinstance(described, dict):
        return "could not be read"
    options = described.get("Options") or {}
    ipam = described.get("IPAM") or {}
    configs = ipam.get("Config") if isinstance(ipam, dict) else None
    configs = configs or []
    if not isinstance(options, dict) or not isinstance(configs, list):
        return ISOLATION_PROBLEM
    if not all(isinstance(c, dict) and not c.get("Gateway") for c in configs):
        return ISOLATION_PROBLEM
    if not all(options.get(key) == value for key, value in provision.GATEWAY_ISOLATION.items()):
        return ISOLATION_PROBLEM
    return None


def network_problem(described: object, name: str, run_id: str) -> Optional[str]:
    """Why the inspected network `described` (the first element of `docker network inspect NAME`) is not one a publisher of `run_id` may join,
    or None. The inspected `Name` must be `name` itself (an ID prefix is not a name); the network must carry this run's label or the Compose
    project label of this run (`qa-<run>`), which is what Compose puts on every network it creates, an explicit `name:` included; it must
    be internal; and it must be gateway-isolated (`isolation_problem`): the host holds no address on its bridge, so the publisher is the only
    way in, whoever created the network. A network that Compose adopted from another project by its explicit name keeps that project's labels,
    so it fails here."""
    if not isinstance(described, dict):
        return "could not be read"
    if described.get("Name") != name:
        return "is not the network of that name (the engine answered for %s)" % mask_text(str(described.get("Name")))[:80]
    labels = described.get("Labels")
    labels = labels if isinstance(labels, dict) else {}
    if labels.get(LABEL) != run_id and labels.get(COMPOSE_PROJECT_LABEL) != "qa-" + run_id:
        return "carries neither this run's label nor this run's Compose project label (it belongs to another run or project)"
    if described.get("Internal") is not True:
        return "is not internal"
    return isolation_problem(described)


def check_networks(root: Path, run_id: str, names: Sequence[str], runner: Any = None) -> None:
    """PublishError unless every network in `names` passes `network_problem` (this run's, internal, gateway-isolated); nothing is created or joined by this check."""
    for name in names:
        code, out, err = _ask(runner, Path(root), ["docker", "network", "inspect", name])
        try:
            described = json.loads(out)[0] if code == 0 else None
        except (ValueError, LookupError, TypeError):
            described = None
        if code != 0 and described is None:
            raise PublishError("cannot inspect the network %s: %s" % (mask_text(name)[:80], _brief(err)))
        problem = network_problem(described, name, run_id)
        if problem is not None:
            raise PublishError("the network %s %s: a publisher joins only internal, gateway-isolated networks of its own run" % (mask_text(name)[:80], problem))


def _check_maps(maps: Sequence[Map]) -> List[Map]:
    found = list(maps)
    if not found or len(found) > MAX_MAPS:
        raise ValueError("a publisher relays from 1 to %d mappings" % MAX_MAPS)
    seen = set()
    for item in found:
        if not isinstance(item, Map) or not isinstance(item.service, str) or _SERVICE_RE.fullmatch(item.service) is None:
            raise ValueError("a mapping names a service")
        if isinstance(item.target, bool) or not isinstance(item.target, int) or not 1 <= item.target <= 65535:
            raise ValueError("a target port is a number from 1 to 65535")
        if (item.service, item.target) in seen:
            raise ValueError("a mapping is listed once")
        seen.add((item.service, item.target))
        if item.host_port is not None and (isinstance(item.host_port, bool) or not isinstance(item.host_port, int) or not 1024 <= item.host_port <= 65535):
            raise ValueError("a pinned host port is a number from 1024 to 65535")
    pins = [item.host_port for item in found if item.host_port is not None]
    if len(set(pins)) != len(pins):
        raise ValueError("a host port is pinned once")
    return found


def _inspect(root: Path, ask: Any, name: str) -> Optional[dict]:
    code, out, _err = _ask(ask, root, ["docker", "inspect", name])
    if code != 0:
        return None
    try:
        described = json.loads(out)[0]
    except (ValueError, LookupError, TypeError):
        return None
    return described if isinstance(described, dict) else None


def _label(described: MappingT[str, Any]) -> Optional[str]:
    labels = (described.get("Config") or {}).get("Labels") if isinstance(described.get("Config"), dict) else None
    return labels.get(LABEL) if isinstance(labels, dict) else None


def _ensure_network(root: Path, ask: Any, run_id: str) -> None:
    """Create `qa-<run>_publish` (a plain bridge with the run label) when it is not there; one that is there must be this run's and not internal."""
    name = network_name(run_id)
    code, _out, err = _ask(ask, root, ["docker", "network", "create", "--driver", "bridge", "--label", "%s=%s" % (LABEL, run_id), name])
    if code == 0:
        return
    code, out, _e = _ask(ask, root, ["docker", "network", "inspect", name])
    try:
        described = json.loads(out)[0] if code == 0 else None
    except (ValueError, LookupError, TypeError):
        described = None
    labels = described.get("Labels") if isinstance(described, dict) else None
    if not (isinstance(described, dict) and isinstance(labels, dict) and labels.get(LABEL) == run_id
            and not described.get("Internal") and described.get("Driver") == "bridge"):
        raise PublishError("cannot create the publish network %s: %s" % (name, _brief(err) or "it exists and is not this run's plain bridge"))


def _remove(root: Path, ask: Any, name: str, run_id: str) -> bool:
    """Remove the container `name`, and only after its label says it is this run's. True when it was removed."""
    described = _inspect(root, ask, name)
    if described is None:
        return False
    if _label(described) != run_id:
        _warn("%s does not carry this run's label; it is left in place" % name)
        return False
    code, _out, err = _ask(ask, root, ["docker", "rm", "-f", name])
    if code != 0:
        _warn("cannot remove %s: %s" % (name, _brief(err)))
        return False
    return True


def _connect(root: Path, ask: Any, name: str, networks: Sequence[str]) -> None:
    for network in networks:
        code, _out, err = _ask(ask, root, provision.connect_argv(network, name))
        if code != 0 and "already exists" not in (err or "").lower():
            raise PublishError("cannot connect %s to %s: %s" % (name, network, _brief(err)))


def _read_ports(root: Path, ask: Any, name: str, slots: Sequence[int]) -> Dict[int, int]:
    code, out, err = _ask(ask, root, ["docker", "port", name])
    if code != 0:
        raise PublishError("cannot read the published ports of %s: %s" % (name, _brief(err)))
    found: Dict[int, int] = {}
    for line in (out or "").splitlines():
        if not line.strip():
            continue
        parsed = _PORT_LINE_RE.fullmatch(line)
        if parsed is None:
            raise PublishError("cannot read the published ports of %s: unexpected line" % name)
        slot, address, host = int(parsed.group(1)), parsed.group(2), int(parsed.group(3))
        if address != LOOPBACK:
            raise PublishError("%s publishes port %d on %s, not on loopback" % (name, slot, address))
        found.setdefault(slot, host)
    missing = [slot for slot in slots if slot not in found or not 0 < found[slot] < 65536]
    if missing:
        raise PublishError("cannot read the published ports of %s: no host port for %s" % (name, ", ".join(map(str, missing))))
    return found


_TAKEN_RE = re.compile(r"already allocated|address already in use|port is already|ports are not available", re.IGNORECASE)
_BIND_RE = re.compile(r":(\d{1,5})\b")


def _taken_port(err: str, wanted: Sequence[Map]) -> Optional[int]:
    """The pinned host port that Docker's error text says is taken: the one it names, else the only pinned one; None when the error is another one or no port was pinned."""
    pins = [item.host_port for item in wanted if item.host_port is not None]
    if not pins or _TAKEN_RE.search(err or "") is None:
        return None
    for found in _BIND_RE.findall(err or ""):
        if int(found) in pins:
            return int(found)
    return pins[0] if len(pins) == 1 else None


def _pins_kept(described: MappingT[str, Any], slots: Sequence[int], wanted: Sequence[Map]) -> bool:
    """Whether a publisher that already runs holds each pinned host port (its `HostConfig.PortBindings`); true when nothing is pinned (the behaviour without pins is unchanged)."""
    pinned = [(slot, item.host_port) for slot, item in zip(slots, wanted) if item.host_port is not None]
    if not pinned:
        return True
    host = described.get("HostConfig") if isinstance(described.get("HostConfig"), dict) else {}
    bindings = host.get("PortBindings") if isinstance(host.get("PortBindings"), dict) else {}
    for slot, pin in pinned:
        rows = bindings.get("%d/tcp" % slot)
        if not isinstance(rows, list) or not any(isinstance(row, dict) and row.get("HostPort") == str(pin) and row.get("HostIp") == LOOPBACK for row in rows):
            return False
    return True


def start(root: Path, run_id: str, purpose: str, maps: Sequence[Map], internal_networks: Sequence[str], *, lock: dict,
          runner: Any = None) -> Publisher:
    """Start the publisher of `purpose` for the run (or keep the one that already relays exactly these mappings), join it to `internal_networks`
    (networks of this run: `qa-<run>_<name>`, or a project network with an explicit `name:`) and return its container name and the loopback
    host port of each mapping.

    Every network is inspected first (`network_problem`): its name must be the one given, it must be internal and carry this run's label or
    this run's Compose project label, whoever calls. PublishError when one does not (nothing has been created or joined then), when Docker
    refuses a later step (the container is removed again) or when the engine is not on this machine. ValueError for a bad name, mapping or network."""
    root = Path(root)
    name = container_name(run_id, purpose)
    wanted = _check_maps(maps)
    joined = list(dict.fromkeys(internal_networks))
    for network in joined:
        provision.connect_argv(network, name)                     # the rule of which networks a publisher may join (by name)
    refuse_remote_engine(root, runner)
    check_networks(root, run_id, joined, runner)                # before anything is created: nothing joins a network that is not this run's
    ask = runner
    _ensure_network(root, ask, run_id)
    slots = [SLOT_BASE + index for index in range(len(wanted))]
    args = ["-B", "/fwd/forwarder.py", "--listen", ANY]
    for slot, item in zip(slots, wanted):
        args += ["--map", "%s:%d=%s:%d" % (ANY, slot, item.service, item.target)]
    existing = _inspect(root, ask, name)
    created = False
    if existing is not None:
        if _label(existing) != run_id:
            raise PublishError("a container named %s exists and is not this run's" % name)
        config = existing.get("Config") if isinstance(existing.get("Config"), dict) else {}
        running = isinstance(existing.get("State"), dict) and bool(existing["State"].get("Running"))
        if not (running and config.get("Cmd") == args and _pins_kept(existing, slots, wanted)):
            if not _remove(root, ask, name, run_id):
                raise PublishError("cannot replace the publisher %s" % name)
            existing = None
    if existing is None:
        folder = paths.run_dir(root, run_id) / "sandbox" / ("pub" if purpose == SANDBOX else "pub-" + purpose)
        folder.mkdir(mode=0o755, parents=True, exist_ok=True)
        script = folder / "forwarder.py"
        shutil.copyfile(str(Path(__file__).resolve().with_name("forwarder.py")), str(script))
        script.chmod(0o644)
        argv = provision.docker_argv(TOOL, args, lock=lock, network=network_name(run_id), mounts=[Mount(folder.resolve(), "/fwd", "ro")],
                                     entrypoint="python3", labels={LABEL: run_id}, name=name, detach=True,
                                     publish=[Publish(slot, item.host_port) for slot, item in zip(slots, wanted)])
        code, _out, err = _ask(ask, root, argv, 120.0)
        if code != 0:
            taken = _taken_port(err, wanted)
            if taken is not None:
                _remove(root, ask, name, run_id)          # `docker run` leaves the container it could not start
                raise PortTaken(taken)
            pins = [item.host_port for item in wanted if item.host_port is not None]
            if pins and _TAKEN_RE.search(err or "") is not None:          # a taken port that the error does not name, with several pins: the brief would hide which ones were asked for
                _remove(root, ask, name, run_id)
                raise PublishError("cannot start the publisher %s: a pinned host port is taken (pinned: %s)" % (name, ", ".join(str(pin) for pin in pins)))
            raise PublishError("cannot start the publisher %s: %s" % (name, _brief(err)))
        created = True
    try:
        _connect(root, ask, name, joined)
        host_ports = _read_ports(root, ask, name, slots)
    except BaseException:
        if created:
            _remove(root, ask, name, run_id)
        raise
    return Publisher(name, {"%s:%d" % (item.service, item.target): host_ports[slot] for slot, item in zip(slots, wanted)})


def stop(root: Path, run_id: str, purpose: str, *, runner: Any = None) -> bool:
    """Remove the publisher of `purpose` alone (its label is checked first); the run's publish network and every other container stay.
    True when a container was removed."""
    return _remove(Path(root), runner, container_name(run_id, purpose), run_id)


def stop_all(root: Path, run_id: str, *, runner: Any = None) -> int:
    """Remove every publisher that carries this run's label, whatever its purpose; the number removed."""
    _run_id(run_id)
    root = Path(root)
    code, out, _err = _ask(runner, root, ["docker", "ps", "-a", "--filter", "label=%s=%s" % (LABEL, run_id), "--format", "{{json .}}"])
    removed = 0
    for line in (out or "").splitlines() if code == 0 else []:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        name = str(row.get("Names") or "") if isinstance(row, dict) else ""
        found = provision._PUB_NAME_RE.fullmatch(name)
        if found is not None and found.group(1) == run_id and _remove(root, runner, name, run_id):
            removed += 1
    return removed


def detach(root: Path, run_id: str, purpose: str, *, runner: Any = None) -> List[str]:
    """Take the publisher off every network of the run but its own publish network, and keep the container (and so its host ports).

    `compose down` cannot remove a network that still has an endpoint; a reset calls this first and `start` joins the networks again.
    The networks that were left."""
    root = Path(root)
    name = container_name(run_id, purpose)
    described = _inspect(root, runner, name)
    if described is None or _label(described) != run_id:
        return []
    settings = described.get("NetworkSettings") if isinstance(described.get("NetworkSettings"), dict) else {}
    joined = settings.get("Networks") if isinstance(settings.get("Networks"), dict) else {}
    left = []
    for network in joined:
        if network == network_name(run_id):
            continue
        try:
            argv = provision.disconnect_argv(str(network), name)
        except ValueError:
            continue
        code, _out, err = _ask(runner, root, argv)
        if code != 0:
            raise PublishError("cannot take %s off %s: %s" % (name, network, _brief(err)))
        left.append(str(network))
    return left
