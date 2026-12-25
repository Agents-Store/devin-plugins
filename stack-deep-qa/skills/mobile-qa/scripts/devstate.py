"""The device of a run: `runs/<run>/device.json` (schema `deep-qa/device@1`, mode 0600), written by `device.py up` and read by every
command that touches the device.

The file names the emulator, its adb serial, the app under test, the ssh tunnel processes and the ports they carry. It never holds a
host, an address or a login of a leased machine: `ssh` says only where the host comes from (`DEEP_QA_KVM_SSH`, `DEEP_QA_MAC_SSH`, or `lease` with the
lease id in `lease`). A device of the `mac-ssh` backend is an iOS simulator on a Mac: it has no adb serial and no adb server (`serial` and `adb_server` are null), `udid` names the
simulator, `api` is the major version of its iOS runtime and `app` is the bundle id of the scope's iOS app. It is the run's own state, never part of `app-model.json`. What it holds drives a `kill` and an `ssh`, so a
file that does not validate is refused whole (`DeviceStateError`, exit 5), and a process id in it is trusted only after its command
line was read (`kvm.py`).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import json
import os
import re
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import cmdkit  # noqa: E402
import importkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
from common import paths, write_json_atomic  # noqa: E402

SCHEMA = "deep-qa/device@1"
BACKENDS = ("local-kvm", "remote-kvm", "mac-ssh")
REMOTE_BACKENDS = ("remote-kvm", "mac-ssh")                                 # the backends whose device is on a machine reached over ssh
APIS = (35, 34)
IOS_MAJORS = range(15, 100)                                                 # the major version of an iOS runtime
SSH_SOURCES = ("DEEP_QA_KVM_SSH", "DEEP_QA_MAC_SSH", "lease")
SSH_SOURCE_OF = {"remote-kvm": ("DEEP_QA_KVM_SSH", "lease"), "mac-ssh": ("DEEP_QA_MAC_SSH", "lease")}
SERIAL_RE = re.compile(r"emulator-[0-9]+", re.ASCII)                       # an emulator of the run: never a phone, never a network address
APP_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+", re.ASCII)
BUNDLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9-]+)+", re.ASCII)           # an iOS bundle id: reverse-DNS, letters, digits, hyphens and dots
UDID_RE = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
LEASE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)       # as lease.py names its ids
MAX_PID = 4194304
FILE_NAME = "device.json"
FIELDS = ("backend", "serial", "api", "adb_server", "app", "ssh", "lease", "tunnels", "emulator_pid", "udid", "ports", "snapshot", "adb_started")
OPTIONAL_FIELDS = ("hop",)                                                 # present in the file only when set: a file of an older run is as valid as it was
HOP_KEYS = frozenset(("lease", "run", "ports", "pid"))


class DeviceStateError(Exception):
    """`device.json` is damaged or holds a value that would be unsafe to act on (exit 5)."""


def check_serial(serial: object) -> str:
    """The serial when it is `emulator-<digits>`; ValueError otherwise (a physical device, an address, anything with a space or a line break)."""
    if not isinstance(serial, str) or SERIAL_RE.fullmatch(serial) is None:
        raise ValueError("a device serial is emulator-<number>: a physical device or a network address is never used")
    return serial


def _port(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 65536:
        raise ValueError("%s is a port number" % what)
    return value


def _pid(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 < value <= MAX_PID:
        raise ValueError("%s is a process id" % what)
    return value


@dataclass
class Device:
    backend: str
    serial: Optional[str]                # `emulator-<n>`; None for an iOS simulator (it has no adb)
    api: int                             # the Android API level; for mac-ssh the major version of the iOS runtime
    adb_server: Optional[int]            # the loopback port of the adb server the client talks to (5037; remote-kvm forwards it); None for mac-ssh
    app: str                             # the package of the scope's Android app target, or the bundle id of its iOS app
    ssh: Optional[str]                   # where the host comes from, never the host itself
    lease: Optional[str]
    tunnels: List[int]                   # process ids of the ssh tunnel, each checked against /proc before a kill
    emulator_pid: Optional[int]          # on this machine (local-kvm) or on the host (remote-kvm)
    udid: Optional[str] = None           # iOS only
    ports: List[int] = field(default_factory=list)       # the published sandbox ports that were reversed to the device
    snapshot: bool = False               # whether `up --save-snapshot` saved the `clean` snapshot
    adb_started: bool = False            # whether `up` started the adb server (here, or on the host): only then does `down` stop it
    hop: Optional[Dict[str, Any]] = None  # mac-ssh with `--sandbox-lease`: `{"lease": the Docker host's lease id, "run": the sandbox's run there, "ports": the same ports, "pid": "mac"}`; the Mac's own ssh reaches the sandbox, so `tunnels` is empty

    def __post_init__(self) -> None:
        if self.backend not in BACKENDS:
            raise ValueError("backend is one of %s" % ", ".join(BACKENDS))
        ios = self.backend == "mac-ssh"
        if ios:
            if self.serial is not None or self.adb_server is not None:
                raise ValueError("an iOS simulator has no adb serial and no adb server")
            if isinstance(self.api, bool) or not isinstance(self.api, int) or self.api not in IOS_MAJORS:
                raise ValueError("api is the major version of an iOS runtime")
            if not isinstance(self.app, str) or BUNDLE_RE.fullmatch(self.app) is None:
                raise ValueError("app is an iOS bundle id")
            if not isinstance(self.udid, str) or UDID_RE.fullmatch(self.udid) is None:
                raise ValueError("an iOS simulator is named by its UDID")
            if self.snapshot or self.adb_started or self.emulator_pid is not None:
                raise ValueError("an iOS simulator has no snapshot, no adb server of ours and no emulator process")
        else:
            check_serial(self.serial)
            if isinstance(self.api, bool) or self.api not in APIS:
                raise ValueError("api is one of %s" % ", ".join(str(a) for a in APIS))
            _port(self.adb_server, "adb_server")
            if not isinstance(self.app, str) or APP_RE.fullmatch(self.app) is None:
                raise ValueError("app is an Android package name")
            if self.udid is not None:
                raise ValueError("a simulator id belongs to an iOS device")
        if self.ssh not in (None,) + SSH_SOURCES:
            raise ValueError("ssh names where the host comes from")
        if self.lease is not None and (not isinstance(self.lease, str) or LEASE_ID_RE.fullmatch(self.lease) is None):
            raise ValueError("lease is a lease id")
        if (self.backend in REMOTE_BACKENDS) != (self.ssh is not None):
            raise ValueError("only a remote backend has an ssh source")
        if self.ssh is not None and self.ssh not in SSH_SOURCE_OF[self.backend]:
            raise ValueError("this backend does not take that ssh source")
        if (self.ssh == "lease") != (self.lease is not None):
            raise ValueError("a lease id goes with the lease source and nothing else")
        if not isinstance(self.tunnels, list) or len(self.tunnels) > 4:
            raise ValueError("tunnels is a short list of process ids")
        self.tunnels = [_pid(p, "a tunnel") for p in self.tunnels]
        if self.emulator_pid is not None:
            _pid(self.emulator_pid, "emulator_pid")
        if not isinstance(self.ports, list) or len(self.ports) > 64:
            raise ValueError("ports is a list of ports")
        self.ports = [_port(p, "a forwarded port") for p in self.ports]
        if not isinstance(self.snapshot, bool) or not isinstance(self.adb_started, bool):
            raise ValueError("snapshot and adb_started are true or false")
        if self.hop is not None:
            self._check_hop()

    def _check_hop(self) -> None:
        """What `hop` may hold: the ids of two names and the ports, nothing else: never an address, a login or a path (the Mac's ssh process lives on the Mac, and `pid` says only that)."""
        hop = self.hop
        if self.backend != "mac-ssh":
            raise ValueError("only an iOS simulator reaches a sandbox over a hop")
        if not isinstance(hop, dict) or set(hop) != HOP_KEYS:
            raise ValueError("hop holds a lease, a run, ports and a pid kind")
        if not isinstance(hop["lease"], str) or LEASE_ID_RE.fullmatch(hop["lease"]) is None:
            raise ValueError("the hop's lease is a lease id")
        if not isinstance(hop["run"], str) or paths.RUN_ID_RE.fullmatch(hop["run"]) is None:
            raise ValueError("the hop's run is a run id")
        if hop["pid"] != "mac":
            raise ValueError("the hop's ssh process is on the Mac")
        if not isinstance(hop["ports"], list) or not hop["ports"] or hop["ports"] != self.ports:
            raise ValueError("the hop's ports are the device's ports")
        if self.tunnels:
            raise ValueError("a hop has no tunnel process here")

    def to_json(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {"schema": SCHEMA}
        data.update({name: getattr(self, name) for name in FIELDS})
        if self.hop is not None:
            data["hop"] = self.hop
        return data

    @classmethod
    def from_json(cls, data: object) -> "Device":
        if not isinstance(data, dict) or data.get("schema") != SCHEMA or not set(FIELDS) | {"schema"} <= set(data) <= set(FIELDS) | {"schema"} | set(OPTIONAL_FIELDS):
            raise DeviceStateError("device.json is not %s" % SCHEMA)
        try:
            return cls(**{name: data[name] for name in FIELDS + OPTIONAL_FIELDS if name in data})
        except (ValueError, TypeError) as exc:
            raise DeviceStateError("device.json: %s" % exc) from None


def android_app(root: Path, choice: Optional[str]) -> str:
    """The package of the scope's Android app target: the only one, or the one whose target id `--app` names (`device.py` and `build_app.py`)."""
    scope = cmdkit.need_scope(root)
    apps = [t for t in scope.targets if t.kind == "app" and t.platform in (None, "android")]
    if not apps:
        raise Stop(4, "the scope has no android app target: add one (kind: app, platform: android) before a device is started")
    if choice is not None:
        found = [t for t in apps if t.id == choice]
        if not found:
            raise Stop(2, "--app names no android app target of the scope")
        return found[0].match
    if len(apps) > 1:
        raise Stop(2, "the scope has several android app targets: choose one with --app TARGET_ID")
    return apps[0].match


def ios_app(root: Path, choice: Optional[str]) -> str:
    """The bundle id of the scope's iOS app target: the only one, or the one whose target id `--app` names (`device.py up --backend mac-ssh`, `build_app.py build-ios-simulator`)."""
    scope = cmdkit.need_scope(root)
    apps = [t for t in scope.targets if t.kind == "app" and t.platform == "ios"]
    if not apps:
        raise Stop(4, "the scope has no ios app target: add one (kind: app, platform: ios) before a simulator is started")
    if choice is not None:
        found = [t for t in apps if t.id == choice]
        if not found:
            raise Stop(2, "--app names no ios app target of the scope")
        chosen = found[0].match
    elif len(apps) > 1:
        raise Stop(2, "the scope has several ios app targets: choose one with --app TARGET_ID")
    else:
        chosen = apps[0].match
    if BUNDLE_RE.fullmatch(chosen) is None:
        raise Stop(4, "the scope's ios app is not a bundle id (letters, digits, hyphens and dots)")
    return chosen


def file_path(root: Path, run_id: str) -> Path:
    return paths.run_dir(root, run_id) / FILE_NAME


def load(root: Path, run_id: str) -> Optional[Device]:
    """The run's device, or None when `up` has not run. DeviceStateError for a file that is a link, unreadable or not valid."""
    path = file_path(root, run_id)
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError:
        raise DeviceStateError("device.json cannot be opened (a link or no permission)") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise DeviceStateError("device.json is not a regular file")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            text = handle.read(1 << 20)
    finally:
        if fd >= 0:
            os.close(fd)
    try:
        return Device.from_json(json.loads(text))
    except ValueError as exc:
        if isinstance(exc, DeviceStateError):
            raise
        raise DeviceStateError("device.json is not valid JSON") from None


def write_raw(root: Path, run_id: str, data: Mapping[str, Any]) -> None:
    """Write `data` as it is (a test plants a damaged file with it). The temporary file `write_json_atomic` makes is created mode 0600 (`mkstemp`)
    and renamed over the target, so the file never exists with another mode."""
    write_json_atomic(file_path(root, run_id), dict(data))


def save(root: Path, run_id: str, device: Device) -> None:
    write_raw(root, run_id, device.to_json())


MARKER_PARTS = ("mobile", "traffic", "active.json")      # what a capture that was killed leaves (`traffic_cmd.py`): `down` undoes it first
CA_PARTS = ("mobile", "traffic", "ca")            # the folder of the run's capture CA (key and certificate): it lives as long as the run's device


def forget_authority(root: Path, run_id: str) -> bool:
    """Delete the capture CA of the run (`traffic_cmd.py ca-install` makes it): the key must not outlive the device that trusts it. No component under the run (`mobile`,
    `traffic`, `ca`) is followed when it is a link: the link is removed as a link, and said so. True when nothing is left."""
    here = paths.run_dir(root, run_id)
    for part in CA_PARTS:
        here = here / part
        try:
            mode = os.lstat(str(here)).st_mode
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if stat.S_ISLNK(mode):
            cmdkit.warn("%s of the run is a link: the link was removed, not what it points at" % "/".join(CA_PARTS[:CA_PARTS.index(part) + 1]))
            try:
                os.unlink(str(here))
            except OSError:
                return False
            return True
    shutil.rmtree(str(here), ignore_errors=True)
    try:
        return not importkit.present(here)
    except importkit.Skip:                      # what cannot be checked is not confirmed removed
        return False


def remove(root: Path, run_id: str) -> None:
    try:
        os.unlink(str(file_path(root, run_id)))
    except FileNotFoundError:
        pass
