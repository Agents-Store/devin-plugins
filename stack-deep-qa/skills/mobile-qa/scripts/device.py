"""The device of a run: an Android emulator on this machine or on a host reached over ssh, or an iOS simulator on a Mac reached over ssh (`--backend mac-ssh`, `macssh.py`). Start it,
give it the sandbox's ports, run observe commands and reset the app on it, and stop it.

`--backend mac-ssh` picks an existing, shut down iPhone simulator of the newest iOS runtime on the Mac in `DEEP_QA_MAC_SSH` (or of a Mac lease), boots it (`simctl boot`, `simctl bootstatus -b`) and
opens one `ssh -N` with an `-R` per published sandbox port: the simulator shares the Mac's network, so `localhost` on it is the Mac and there is no `adb reverse`. Nothing is created (`simctl create` is
UNVERIFIED), and a Mac without a runtime is a refusal that names the step that fixes it. The commands on the app are `qa_guard.py run --target app:<bundle id> --surface ios --class <class> -- ssh ...
/bin/sh -c '<xcrun simctl ...>'` (`macssh.guarded_argv`): `screenshot`, `launch` and `reset` (an uninstall: install the app again with `maestro_cmd.py install`). `shell` and `dump` are Android's.

`up --backend mac-ssh --lease MAC --sandbox-lease DOCKERLEASE [--sandbox-run RUN] [--ports P,P]` is for a sandbox that runs on a Docker-host lease: the Mac dials that machine itself (`macssh.hop_up`: its own key, one restricted line on the
lease from `remote.py authorize-hop`, one `ssh -N -f -L 127.0.0.1:P:127.0.0.1:P` ON THE MAC), so this machine opens no tunnel and no socket. The ports default to the ones the run's sandbox publishes on the lease. `down` takes the Mac's ssh, its folder and the line away
(`remote.py revoke-hop`); `status` shows `hop_alive`. `device.json` names the lease, the run and the ports and no address.

`up` starts the emulator (`--backend local-kvm`, or `remote-kvm` on the host in `DEEP_QA_KVM_SSH` or on a lease), waits for
`sys.boot_completed`, and saves `runs/<run>/device.json` (`devstate.py`). On `remote-kvm` the adb server runs on the host; one
`ssh -N` forwards this machine's adb port to it, so no adb server may run here, and one `-R` per published sandbox port brings the
sandbox to the host. On both backends `adb reverse tcp:P tcp:P` makes the sandbox's port P the device's own loopback port P: the
device reaches nothing else of this machine and never uses the emulator's host alias.

`preflight --backend local-kvm [--api N]` runs only the checks `up` makes first (the CPU's `vmx`/`svm` flag, `/dev/kvm`, the acceleration check, the ports, memory, disk and the system image) and starts nothing: it prints `ok`, or exits 4 with
every missing part. It needs no run. `remote.py prepare-android` ends with it on a Docker-host lease.

What starts, forwards or stops the device is the run's infrastructure and is not wrapped; `shell`, `dump`, `screenshot` and `reset`
touch the app and every one of their commands is `qa_guard.py run --target app:<package> --surface android --class <class> -- adb -s
<serial> ...` (`adbtool.guarded`). `--dry-run` prints those commands and runs none. `shell` allows `observe` commands only. `dump --screen NAME` hands the hierarchy to `app_model.import_hierarchy`
(a function call) and prints the counts instead of the dump: the page `android:/NAME` keeps resource ids, classes and flags, never a `text` or `content-desc`, and the
dump file is deleted after a successful import. A dump that is kept is parsed and masked by the scope's secret values, on the decoded text of each attribute and text node, before it gets its name.

The host is never shown: not in a message, a file (the tunnel's ssh output goes nowhere, and the known-hosts file of the run holds hashed names) or
the ledger. Exit codes: 0 ok, 2 usage, 4 refused or unavailable, 5 bad state, 124-127 as the guard reports them. A serial in `device.json` that is not
`emulator-<n>` is exit 5, an integrity failure of the run's own state, not 4. The temporary file `dump` and `screenshot` leave on the device is the
wrapper's own, and its removal is a plain adb call, not an action on the app.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import secrets
import stat
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import List, Mapping, Optional, Sequence

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import adbtool  # noqa: E402
import app_model  # noqa: E402
import build_app  # noqa: E402
import cmdkit  # noqa: E402
import importkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
from common import paths, read_json  # noqa: E402
import devstate  # noqa: E402
from devstate import Device, DeviceStateError  # noqa: E402
import kvm  # noqa: E402
import macssh  # noqa: E402
from locking import LockTimeout  # noqa: E402
import provision  # noqa: E402
import remote  # noqa: E402
import sandbox  # noqa: E402
import secrets_scrub  # noqa: E402
import xmlsafe  # noqa: E402

SURFACE = "android"
IOS_SURFACE = macssh.SURFACE
DRY_SCHEMA = "deep-qa/device-dry-run@1"
APP_TIMEOUT_S = 120.0
SNAPSHOT_TIMEOUT_S = 300.0
EVIDENCE_FOLDER = "evidence"


# ---------------------------------------------------------------- helpers

def _need_device(root: Path, run_id: str) -> Device:
    cmdkit.need_run(root, run_id)
    try:
        dev = devstate.load(root, run_id)
    except DeviceStateError as exc:
        raise Stop(5, str(exc))
    if dev is None:
        raise Stop(4, "this run has no device: run device.py up first")
    return dev


def _published_ports(root: Path, run_id: str) -> List[int]:
    try:
        found = sandbox.published_ports(root, run_id)
    except sandbox.SandboxError as exc:
        raise Stop(5, "the sandbox's env.json cannot be used: %s" % exc)
    return sorted(found or ())


def _note(root: Path, run_id: str, event: str, dev: Device) -> None:
    if dev.backend == "mac-ssh":
        cmdkit.ledger_note(root, run_id, {"device": event, "backend": dev.backend, "udid": dev.udid, "ios": dev.api}, surface=IOS_SURFACE)
        return
    cmdkit.ledger_note(root, run_id, {"device": event, "backend": dev.backend, "serial": dev.serial, "api": dev.api}, surface=SURFACE)


def _host(root: Path, run_id: str, dev_or_choice, environ: Mapping[str, str]) -> kvm.Host:
    """The host of a remote device (a `Device`) or of an `up` that names a lease (a lease id, or None for `DEEP_QA_KVM_SSH`)."""
    if isinstance(dev_or_choice, Device):
        if dev_or_choice.ssh == "lease":
            return kvm.host_from_lease(root, run_id, str(dev_or_choice.lease), environ)
        return kvm.host_from_env(root, run_id, environ)
    if dev_or_choice is not None:
        return kvm.host_from_lease(root, run_id, dev_or_choice, environ)
    return kvm.host_from_env(root, run_id, environ)


def _mac(root: Path, run_id: str, dev: Device, environ: Mapping[str, str]):
    """`(the Mac's host, the alias configuration of a lease or None)` of an iOS device."""
    return macssh.mac_of(root, run_id, dev, environ)


def _tools_env(root: Path, run_id: str, environ: Mapping[str, str]) -> dict:
    return kvm.local_env(cmdkit.lock_or_stop(), environ)


def _need_tunnel(dev: Device, root: Optional[Path] = None, run_id: Optional[str] = None, environ: Optional[Mapping[str, str]] = None) -> None:
    """The way from the device to the sandbox must be up. For a hop device (the Mac's own ssh to a Docker host) the check is a call to the Mac, so `root`, `run_id` and `environ` are needed."""
    if dev.backend == "remote-kvm" and not kvm.tunnel_alive(dev.tunnels):
        raise Stop(4, "the ssh tunnel to the host is not running: without it adb would start a server of its own here; run device.py down, then up again")
    if dev.backend == "mac-ssh" and dev.ports:
        if dev.hop is not None:
            if root is None or run_id is None or environ is None or not macssh.route_alive(root, run_id, dev, environ):
                raise Stop(4, "the Mac's ssh to the Docker host is not running: the simulator would not reach the sandbox; run device.py down, then up again")
        elif not macssh.tunnel_alive(dev.tunnels):
            raise Stop(4, "the ssh tunnel to the Mac is not running: the simulator would not reach the sandbox; run device.py down, then up again")


def _scrub(text: str, root: Path) -> str:
    return secrets_scrub.scrub(text, root)


def _emit(code: int, out: str, err: str, root: Path) -> int:
    if out:
        sys.stdout.write(_scrub(out, root))
    if err:
        sys.stderr.write(_scrub(err, root))
    return code


def _guard_run(root: Path, run_id: str, dev: Device, args: Sequence[str], timeout: float, environ: Mapping[str, str]):
    """One guarded adb command through `kvm.RUNNER`; `(code, out, err)`. The tunnel of a remote device must be alive first."""
    _need_tunnel(dev)
    argv = adbtool.guarded(root, run_id, dev, args, timeout=timeout)
    return kvm.run(argv, _tools_env(root, run_id, environ), timeout)


def _dry(commands: List[List[str]]) -> int:
    sys.stdout.write(json.dumps({"schema": DRY_SCHEMA, "commands": commands}, indent=2) + "\n")
    return 0


def evidence_file(run_dir: Path, raw: str) -> Path:
    """The file `--out` names, inside `runs/<run>/evidence/` (resolved, links followed); Stop 2 otherwise."""
    base = os.path.realpath(str(run_dir / EVIDENCE_FOLDER))
    target = os.path.abspath(raw)
    parent = os.path.realpath(os.path.dirname(target))
    name = os.path.basename(target)
    inside = parent == base or parent.startswith(base + os.sep)
    if not inside or not name.endswith(".png") or os.path.islink(target) or os.path.isdir(target):
        raise Stop(2, "--out must be a new or plain .png file inside runs/<run>/evidence/")
    return Path(os.path.join(parent, name))


# ---------------------------------------------------------------- up

def cmd_up(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    try:
        existing = devstate.load(root, args.run)
    except DeviceStateError as exc:
        raise Stop(5, str(exc))
    if existing is not None:
        raise Stop(4, "this run already has a device: run device.py down first")
    if args.lease is not None and args.backend not in devstate.REMOTE_BACKENDS:
        raise Stop(2, "--lease goes with --backend remote-kvm or mac-ssh")
    if args.sandbox_lease is not None and args.backend != "mac-ssh":
        raise Stop(2, "--sandbox-lease goes with --backend mac-ssh")
    if (args.ports is not None or args.sandbox_run is not None) and args.sandbox_lease is None:
        raise Stop(2, "--ports and --sandbox-run go with --sandbox-lease")
    if args.backend == "mac-ssh":
        if args.api is not None or args.save_snapshot or args.gpu is not None or args.memory_mb is not None or args.cores is not None:
            raise Stop(2, "--api, --save-snapshot, --gpu, --memory-mb and --cores are for an Android emulator: mac-ssh picks an existing simulator")
        app = devstate.ios_app(root, args.app)
        if args.sandbox_lease is not None:
            return _up_mac_hop(args, root, environ, app, run_dir / "device")
        return _up_mac(args, root, environ, app, _published_ports(root, args.run), run_dir / "device")
    if args.api is None:
        args.api = devstate.APIS[0]
    if args.save_snapshot and args.backend == "remote-kvm":
        raise Stop(2, "--save-snapshot is for local-kvm: on remote-kvm the emulator console is on the host, and adb emu through the forwarded server connects to this machine's port 5554 "
                      "(live run of 2026-12-12); reset on a remote device is pm clear")
    kvm.emulator_flags(args.gpu, args.memory_mb, args.cores)               # a value out of its list or range stops here, before anything starts
    app = devstate.android_app(root, args.app)
    lock = cmdkit.lock_or_stop()
    ports = _published_ports(root, args.run)
    work = run_dir / "device"
    if args.backend == "remote-kvm":
        return _up_remote(args, root, environ, lock, app, ports, work)
    return _up_local(args, root, environ, lock, app, ports, work)


def _folder(work: Path) -> None:
    work.mkdir(mode=0o700, exist_ok=True)


def _up_remote(args, root: Path, environ, lock: dict, app: str, ports: List[int], work: Path) -> int:
    kvm.require_no_local_adb_server()
    host = _host(root, args.run, args.lease, environ)
    env = _tools_env(root, args.run, environ)
    kvm.check_adb(lock, env)
    kvm.check_ssh_config(host, environ)
    kvm.remote_preflight(host, args.api, lock, environ)
    _folder(work)
    pid: Optional[int] = None
    tunnel: Optional[int] = None
    emulator_started = False
    adb_started = False
    try:
        kvm.remote_create_avd(host, args.api, lock, environ)
        emulator_started = True                                          # from here on the host may run an emulator: a failure stops it
        pid, adb_started, code = kvm.remote_start_emulator(host, args.run, lock, environ, kvm.emulator_flags(args.gpu, args.memory_mb, args.cores))
        if code != 0:
            raise kvm.ssh_failure("starting the emulator", code)
        kvm.wait_booted(lambda: kvm.remote_booted(host, lock, environ), "the host")
        tunnel = kvm.start_tunnel(host, ports, environ)
        kvm.check_reverse_listeners(host, ports, lock, environ)
        dev = Device("remote-kvm", kvm.SERIAL, args.api, kvm.ADB_PORT, app, host.source, host.lease_id, [tunnel], pid, None, ports, False, adb_started)
        _clear_stale(root, args.run, dev, env)
        kvm.reverse_ports(ports, env)
        state = kvm.adb_state(env)
        if state != "device":
            raise Stop(4, "the device is not online through the tunnel (adb state %s)" % state)
        if args.save_snapshot:
            dev.snapshot = _save_snapshot(env, dev.serial)
        devstate.save(root, args.run, dev)
    except BaseException:
        if tunnel is not None:
            kvm.stop_process(tunnel, kvm.is_our_tunnel)
        if emulator_started:
            kvm.remote_stop_emulator(host, pid, lock, environ, adb_started=adb_started)
        raise
    _note(root, args.run, "up", dev)
    return _report(dev)


def _up_local(args, root: Path, environ, lock: dict, app: str, ports: List[int], work: Path) -> int:
    env = _tools_env(root, args.run, environ)
    kvm.check_adb(lock, env)
    kvm.local_preflight(args.api, lock, environ, env, root)
    _folder(work)
    pid: Optional[int] = None
    adb_started = False
    try:
        kvm.local_create_avd(args.api, env)
        adb_started = kvm.local_start_adb(env)
        pid = kvm.local_spawn_emulator(env, work / "emulator.log", kvm.emulator_flags(args.gpu, args.memory_mb, args.cores, os.cpu_count()))
        kvm.wait_booted(lambda: kvm.local_booted(env), "this machine")
        dev = Device("local-kvm", kvm.SERIAL, args.api, kvm.ADB_PORT, app, None, None, [], pid, None, ports, False, adb_started)
        _clear_stale(root, args.run, dev, env)
        kvm.reverse_ports(ports, env)
        if args.save_snapshot:
            dev.snapshot = _save_snapshot(env, dev.serial)
        devstate.save(root, args.run, dev)
    except BaseException:
        if pid is not None or adb_started:
            kvm.local_stop_emulator(pid, env, adb_started=adb_started)
        raise
    _note(root, args.run, "up", dev)
    return _report(dev)


def _up_mac(args, root: Path, environ, app: str, ports: List[int], work: Path) -> int:
    host = macssh.host_of(root, args.run, args.lease, environ)
    kvm.check_ssh_config(host, environ)
    _folder(work)
    config = macssh.write_alias_config(host, work)
    chosen = macssh.choose_simulator(macssh.list_simulators(host, environ, config))
    tunnel: Optional[int] = None
    booted = False
    try:
        macssh.boot_device(host, chosen.udid, environ, config)
        booted = True                                                    # from here on the Mac runs our simulator: a failure shuts it down again (a boot that failed left nothing of ours)
        macssh.wait_booted(host, chosen.udid, environ, config)
        tunnel = macssh.start_tunnel(host, ports, environ, config)
        dev = Device("mac-ssh", None, chosen.major, None, app, host.source, host.lease_id, [tunnel] if tunnel is not None else [], None, chosen.udid, ports, False, False)
        devstate.save(root, args.run, dev)
    except BaseException:
        if tunnel is not None:
            kvm.stop_process(tunnel, macssh.is_our_tunnel)
        if booted:
            macssh.shutdown(host, chosen.udid, environ, config)
        raise
    _note(root, args.run, "up", dev)
    return _report(dev)


def _up_mac_hop(args, root: Path, environ, app: str, work: Path) -> int:
    """`up --backend mac-ssh --sandbox-lease`: the sandbox runs on a Docker-host lease, and the Mac dials that machine itself. Nothing is opened or listened on here. The ports are `--ports` (each must be one the sandbox publishes there) or all
    the ports the run's sandbox publishes on the lease. A failure after the hop was made takes it away again, then shuts the simulator down if it was booted."""
    explicit = remote.parse_hop_ports(args.ports) if args.ports is not None else None
    remote_run = remote.check_run_id(args.sandbox_run if args.sandbox_run is not None else args.run, "--sandbox-run")
    rec = remote.usable_lease(root, args.sandbox_lease, environ)
    ports = explicit if explicit is not None else remote.lease_published_ports(root, rec, environ, remote_run)
    host = macssh.host_of(root, args.run, args.lease, environ)
    kvm.check_ssh_config(host, environ)
    _folder(work)
    config = macssh.write_alias_config(host, work)
    chosen = macssh.choose_simulator(macssh.list_simulators(host, environ, config))
    booted = hopped = False
    try:
        macssh.hop_up(root, args.run, host, rec, remote_run, ports, environ, config)
        hopped = True
        macssh.boot_device(host, chosen.udid, environ, config)
        booted = True
        macssh.wait_booted(host, chosen.udid, environ, config)
        hop = {"lease": str(rec["id"]), "run": remote_run, "ports": list(ports), "pid": "mac"}
        dev = Device("mac-ssh", None, chosen.major, None, app, host.source, host.lease_id, [], None, chosen.udid, list(ports), False, False, hop)
        devstate.save(root, args.run, dev)
    except BaseException:
        if booted:
            macssh.shutdown(host, chosen.udid, environ, config)
        if hopped:
            for problem in macssh.hop_down(root, args.run, host, str(rec["id"]), remote_run, environ, config):
                cmdkit.warn("hop: %s" % problem)
        raise
    _note(root, args.run, "up", dev)
    return _report(dev)


def _clear_stale(root: Path, run_id: str, dev: Device, env: Mapping[str, str]) -> None:
    """Right after the boot, before the run's own reverses: no proxy and no reverse that a persisted AVD kept from an earlier run (guarded adb commands, class `mutate`). Stop 4 when
    the device does not take them away: a capture would otherwise go through a proxy that is not its own."""
    for args in (["shell", "settings", "put", "global", "http_proxy", ":0"], ["reverse", "--remove-all"]):
        code, _out, _err = kvm.run(adbtool.guarded(root, run_id, dev, args, timeout=APP_TIMEOUT_S), env, APP_TIMEOUT_S)
        if code != 0:
            raise Stop(4, "the device kept a setting of an earlier run that could not be cleared (%s, exit %d)" % (" ".join(args[:3]), code))


def _save_snapshot(env: Mapping[str, str], serial: str) -> bool:
    """Save the `clean` snapshot; a console that does not answer through the forwarded server is only a warning (UNVERIFIED)."""
    code, _out, _err = kvm.run(["adb", "-s", serial, "emu", "avd", "snapshot", "save", kvm.SNAPSHOT], env, SNAPSHOT_TIMEOUT_S)
    if code != 0:
        cmdkit.warn("the emulator console did not save the snapshot (exit %d): reset will use pm clear" % code)
        return False
    return True


def _report(dev: Device) -> int:
    shown = {"schema": "deep-qa/device-up@1", "backend": dev.backend, "serial": dev.serial, "api": dev.api, "app": dev.app, "ports": dev.ports, "snapshot": dev.snapshot}
    if dev.backend == "mac-ssh":
        shown["udid"] = dev.udid
    sys.stdout.write(json.dumps(shown, indent=2) + "\n")
    return 0


# ---------------------------------------------------------------- preflight

def cmd_preflight(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    """`preflight --backend local-kvm [--api N]`: what `up` checks before it starts anything (`kvm.local_preflight`: the virtualization flag, `/dev/kvm`, the acceleration check, the two emulator ports, the memory and the disk, the
    system image), and nothing else: no run is needed, no device record is written, no emulator, adb server, AVD or tunnel is started. `ok` on a machine that can run the emulator; otherwise exit 4 and every missing part on one line."""
    api = devstate.APIS[0] if args.api is None else args.api
    lock = cmdkit.lock_or_stop()
    kvm.local_preflight(api, lock, environ, kvm.local_env(lock, environ), root)
    sys.stdout.write("ok\n")
    return 0


# ---------------------------------------------------------------- down and status

def cmd_down(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    dev = _need_device(root, args.run)
    lock = cmdkit.lock_or_stop()
    problems: List[str] = []
    stopped = True
    try:
        marked = importkit.present(paths.run_dir(root, args.run).joinpath(*devstate.MARKER_PARTS))
    except importkit.Skip:                                                   # a marker that cannot be checked may be there: `recover` asks again and stops (Stop 4) when it still cannot say
        marked = True
    if marked:
        import traffic_cmd                                                   # a capture that was killed: the device's proxy, the reverse, both sides' folders and the CA, while the device is up
        traffic_cmd.recover_run(root, args.run, environ)                      # Stop 4 keeps the record, so that `down` can be run again
    if not devstate.forget_authority(root, args.run):                       # the CA of the traffic capture lives as long as the device that trusts it
        problems.append("the capture's CA could not be removed")
    is_ours = macssh.is_our_tunnel if dev.backend == "mac-ssh" else kvm.is_our_tunnel
    if dev.backend == "mac-ssh":
        host, config = _mac(root, args.run, dev, environ)
        if macssh.shutdown(host, str(dev.udid), environ, config) != 0 and not _simulator_is_off(host, dev, environ, config):
            stopped = False
            problems.append("the simulator on the Mac could not be shut down")
        elif macssh.remove_folders(host, args.run, environ, config) != 0:
            cmdkit.warn("the run's folders on the Mac could not be removed: they go with the Mac")
        if dev.hop is not None:
            problems.extend(macssh.hop_down(root, args.run, host, dev.hop["lease"], dev.hop["run"], environ, config))
    elif dev.backend == "remote-kvm":
        host = _host(root, args.run, dev, environ)
        if kvm.remote_stop_emulator(host, dev.emulator_pid, lock, environ, dev.serial, dev.adb_started) != 0:
            stopped = False
            problems.append("the emulator on the host could not be stopped")
    else:
        stopped = kvm.local_stop_emulator(dev.emulator_pid, _tools_env(root, args.run, environ), dev.serial, dev.adb_started)
        if not stopped:
            problems.append("the emulator could not be stopped")
    left = [pid for pid in dev.tunnels if not kvm.stop_process(pid, is_ours)]
    if left:
        problems.append("a tunnel process could not be stopped")
    if problems:
        remaining = Device(**{**dev.__dict__, "tunnels": left, "emulator_pid": dev.emulator_pid if not stopped else None})
        devstate.save(root, args.run, remaining)
        raise Stop(4, "; ".join(problems) + ": run device.py down again")
    devstate.remove(root, args.run)
    if dev.backend == "mac-ssh":
        macssh.forget_alias_config(paths.run_dir(root, args.run) / "device")
    _note(root, args.run, "down", dev)
    sys.stdout.write("device stopped\n")
    if dev.lease:
        sys.stdout.write("down does not delete the leased machine %s: it is billed until it is deleted (lease.py delete --lease %s)\n" % (dev.lease, dev.lease))
    return 0


def _simulator_is_off(host, dev: Device, environ: Mapping[str, str], config) -> bool:
    """After a `shutdown` that failed: whether the simulator is shut down anyway (simctl refuses to shut down one that is off already)."""
    try:
        mine = [sim for sim in macssh.list_simulators(host, environ, config) if sim.udid == dev.udid]
    except Stop:
        return False
    return not mine or mine[0].state != "Booted"


def cmd_status(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    dev = _need_device(root, args.run)
    info = dev.to_json()
    info["tunnels_alive"] = [kvm.process_state(pid, macssh.is_our_tunnel if dev.backend == "mac-ssh" else kvm.is_our_tunnel) == "ours" for pid in dev.tunnels]
    if dev.backend == "mac-ssh":
        host, config = _mac(root, args.run, dev, environ)
        try:
            mine = [sim for sim in macssh.list_simulators(host, environ, config) if sim.udid == dev.udid]
            info["simulator_state"] = mine[0].state if mine else "unknown"
        except Stop:
            info["simulator_state"] = "unknown"                     # the Mac did not answer: nobody could ask, and `status` still shows the rest
        info["adb_state"] = "none (an iOS simulator has no adb)"
        if dev.hop is not None:
            try:
                info["hop_alive"] = macssh.hop_alive(host, args.run, environ, config)
            except Stop:
                info["hop_alive"] = "unknown"                       # the Mac did not answer: that is not "the hop is down"
    elif dev.backend == "remote-kvm" and not kvm.tunnel_alive(dev.tunnels):
        info["adb_state"] = "tunnel-down"
    else:
        info["adb_state"] = kvm.adb_state(_tools_env(root, args.run, environ), dev.serial)
    if dev.backend == "local-kvm":
        info["emulator_alive"] = kvm.emulator_alive(dev.emulator_pid)      # a login that ended the emulator shows here, not only as an adb state of "unknown"
    sys.stdout.write(json.dumps(info, indent=2) + "\n")
    return 0


# ---------------------------------------------------------------- the commands on the app

def _android_only(dev: Device, what: str) -> None:
    if dev.backend == "mac-ssh":
        raise Stop(2, "%s is for an Android device: this run's device is an iOS simulator (screenshot, launch and reset are its commands; Maestro reads its screen)" % what)


def cmd_shell(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    dev = _need_device(root, args.run)
    _android_only(dev, "shell")
    words = list(args.command)
    if words[:1] == ["--"]:
        words = words[1:]
    if not words:
        raise Stop(4, "shell takes one observe command after --")
    needed = adbtool.required_class(adbtool.adb_argv(dev, "shell", *words))
    if needed != "observe":
        raise Stop(4, "shell allows observe commands only: that one needs %s (use device.py reset, or a guarded wrapper for what changes the app)" % needed)
    if args.dry_run:
        return _dry([adbtool.guarded(root, args.run, dev, ["shell"] + words, timeout=APP_TIMEOUT_S)])
    code, out, err = _guard_run(root, args.run, dev, ["shell"] + words, APP_TIMEOUT_S, environ)
    return _emit(code, out, err, root)


def _evidence_dir(root: Path, run_id: str) -> Path:
    return paths.run_dir(root, run_id) / EVIDENCE_FOLDER / SURFACE


def _device_file(kind: str, extension: str) -> str:
    """A file name on the device that no other run and no app can guess: the wrapper writes it, pulls it and removes it."""
    return "/sdcard/deepqa-%s-%s.%s" % (kind, secrets.token_hex(6), extension)


def _temp_name(folder: Path, kind: str) -> Path:
    """A new name in the evidence folder that nothing planted can be waiting at: `adb pull` writes here, and the result is renamed over the real name."""
    return folder / (".%s-%s.tmp" % (kind, secrets.token_hex(6)))


def _discard(path: Path) -> None:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
    except OSError:
        pass


def _adopt(temp: Path, final: Path) -> bool:
    """Rename the pulled file over `final` (a link or an old file there is replaced, never written through). False when nothing regular was pulled."""
    try:
        mode = os.lstat(str(temp)).st_mode
    except OSError:
        return False
    if not stat.S_ISREG(mode):
        _discard(temp)
        return False
    os.replace(str(temp), str(final))
    return True


def _read_plain(path: Path) -> Optional[str]:
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as handle:
        return handle.read(4 << 20)


def _remove_device_file(dev: Device, remote_file: str, root: Path, run_id: str, environ: Mapping[str, str]) -> None:
    """Best effort: the temporary file the wrapper made on the device. Plain adb (the file is the wrapper's own, not the app's)."""
    if dev.backend == "remote-kvm" and not kvm.tunnel_alive(dev.tunnels):
        return
    kvm.run(["adb", "-s", dev.serial, "shell", "rm", "-f", remote_file], _tools_env(root, run_id, environ), 30.0)


def _pull_steps(make: Sequence[str], remote_file: str, local: Path) -> List[List[str]]:
    return [list(make), ["pull", remote_file, str(local)]]


def _run_steps(root: Path, args: argparse.Namespace, dev: Device, steps: List[List[str]], environ: Mapping[str, str]) -> int:
    if args.dry_run:
        return _dry([adbtool.guarded(root, args.run, dev, step, timeout=APP_TIMEOUT_S) for step in steps])
    for step in steps:
        code, out, err = _guard_run(root, args.run, dev, step, APP_TIMEOUT_S, environ)
        if code != 0:
            return _emit(code, out, err, root)
    return 0


DUMP_LIMIT = 4 << 20            # the most of a dump that is read, masked and kept
DUMP_DEPTH = 200
DUMP_ELEMENTS = 100000


def _mask_pulled(temp: Path, root: Path, what: str) -> None:
    """Mask the role and target secret values of the scope in a file that was just pulled, before it gets its name. uiautomator writes an attribute XML-escaped
    (`P&ss"w` is `P&amp;ss&quot;w` in the file), so the dump is parsed (`xmlsafe`), every attribute value and text node is masked on its decoded text (values, then the
    credential shapes, as `secrets_scrub.scrub` does) and the tree is written back with proper escaping; a dump that holds no value is left as it was pulled. Then
    `secrets_scrub.scrub_file` runs over the file as well, for any plain spelling the tree walk cannot see (a comment). Only a clean or rewritten result is kept: a file that
    is missing, a link, not regular, too big, not XML or not maskable is removed and the command exits 4."""
    refusal = Stop(4, "the %s could not be masked, so it was not kept" % what)
    try:
        info = os.lstat(str(temp))
    except OSError:
        raise Stop(4, "the pull left no file: the view hierarchy was not dumped") from None
    if not stat.S_ISREG(info.st_mode) or info.st_size > DUMP_LIMIT:
        _discard(temp)
        raise refusal
    try:
        fd = os.open(str(temp), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as handle:
            text = handle.read(DUMP_LIMIT + 1).decode("utf-8", "replace")
        tree = xmlsafe.parse(text, max_depth=DUMP_DEPTH, max_elements=DUMP_ELEMENTS)
    except (OSError, xmlsafe.XmlRefused):
        _discard(temp)
        raise refusal from None
    changed = False
    for element in tree.iter():
        for key, value in list(element.attrib.items()):
            masked = secrets_scrub.scrub(value, root)
            if masked != value:
                element.set(key, masked)
                changed = True
        for field in ("text", "tail"):
            value = getattr(element, field)
            if value:
                masked = secrets_scrub.scrub(value, root)
                if masked != value:
                    setattr(element, field, masked)
                    changed = True
    if changed:
        data = ET.tostring(tree, encoding="utf-8", xml_declaration=True)
        side = temp.with_name(temp.name + ".masked")
        try:
            fd = os.open(str(side), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(str(side), str(temp))
        except OSError:
            _discard(side)
            _discard(temp)
            raise refusal from None
    outcome, _why = secrets_scrub.scrub_file(temp, root)
    if outcome not in ("clean", "scrubbed"):                        # removed, failed or skipped: refused, whatever the reason
        _discard(temp)
        raise refusal


def _import_screen(root: Path, text: str, screen: str) -> None:
    """Hand the dump's text to the app model (`app_model.import_hierarchy`, a function call, never a shell-out) and print what it counted: the importer keeps
    resource ids, classes and flags, never a `text` or `content-desc`, so the hierarchy itself is not printed."""
    try:
        counts = app_model.import_hierarchy(root, text, screen)
    except app_model.Exit as exc:
        raise Stop(exc.code, exc.message)
    except (ValueError, LockTimeout):                       # a model file that is not valid, or one that stays locked
        raise Stop(5, "the app model cannot take the hierarchy: app-model.json is not valid or stays locked") from None
    sys.stdout.write(json.dumps(counts) + "\n")


def cmd_dump(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    if args.screen is not None:
        try:
            app_model.screen_name(args.screen)
        except app_model.Exit as exc:
            raise Stop(exc.code, exc.message)
    dev = _need_device(root, args.run)
    _android_only(dev, "dump")
    folder = _evidence_dir(root, args.run)
    local = folder / "ui-dump.xml"
    temp = _temp_name(folder, "ui-dump")
    remote_file = _device_file("window", "xml")
    steps = _pull_steps(["shell", "uiautomator", "dump", remote_file], remote_file, temp)
    if args.dry_run:
        return _run_steps(root, args, dev, steps, environ)
    folder.mkdir(mode=0o755, parents=True, exist_ok=True)
    try:
        code = _run_steps(root, args, dev, steps, environ)
        if code != 0:
            return code
        _mask_pulled(temp, root, "view hierarchy")                  # before it gets its name: the role values typed on the screen never land on disk
        if not _adopt(temp, local):
            raise Stop(4, "the pull left no file: the view hierarchy was not dumped")
    finally:
        _discard(temp)
        _remove_device_file(dev, remote_file, root, args.run, environ)
    text = _read_plain(local)
    if text is None:
        raise Stop(4, "the dump could not be read back (a link or a missing file at its place)")
    if args.screen is not None:
        _import_screen(root, text, args.screen)
        _discard(local)                                              # the model has what it keeps; the dump itself is not left behind
        return 0
    sys.stdout.write(_scrub(text, root))
    return 0


IOS_FETCH_TIMEOUT_S = 120.0
IOS_LIMIT = 64 << 20


def _ios_run(root: Path, args: argparse.Namespace, dev: Device, steps: List[List[str]], environ: Mapping[str, str]) -> int:
    """The guarded `simctl` steps of an iOS device, each one `qa_guard.py run ... -- ssh ... /bin/sh -c '<xcrun simctl ...>'`; the dry run prints them and runs none."""
    host, config = _mac(root, args.run, dev, environ)
    commands = [macssh.guarded_argv(root, args.run, dev, host, config, step, timeout=APP_TIMEOUT_S) for step in steps]
    if args.dry_run:
        return _dry(commands)
    _need_tunnel(dev, root, args.run, environ)
    for argv in commands:
        code, out, err = kvm.run(argv, macssh.ssh_env(environ), APP_TIMEOUT_S)
        if code != 0:
            return _emit(code, out, err, root)
    return 0


def _ios_screenshot(args: argparse.Namespace, root: Path, environ: Mapping[str, str], dev: Device) -> int:
    run_dir = paths.run_dir(root, args.run)
    target = evidence_file(run_dir, args.out)
    mac_file = "%s/shot-%s.png" % (macssh.FOLDER % args.run, secrets.token_hex(6))
    step = macssh.simctl_argv("io", str(dev.udid), "screenshot", mac_file)
    if args.dry_run:
        return _ios_run(root, args, dev, [step], environ)
    host, config = _mac(root, args.run, dev, environ)
    temp = _temp_name(target.parent, "screen")
    target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    code, _out = macssh.remote_run(host, ["mkdir", "-p", macssh.FOLDER % args.run], environ, 60.0, config)
    if code != 0:
        raise macssh.ssh_failure("making the run's folder on the Mac", code)
    try:
        code = _ios_run(root, args, dev, [step], environ)
        if code != 0:
            return code
        fetched = build_app.FETCH(macssh.ssh_argv(host, config, macssh.sh_command(["head", "-c", str(IOS_LIMIT + 1), "--", mac_file])), temp, macssh.ssh_env(environ), IOS_FETCH_TIMEOUT_S)
        if fetched != 0 or os.path.getsize(str(temp)) > IOS_LIMIT:
            raise Stop(4, "the screenshot could not be fetched from the Mac")
        if not _adopt(temp, target):
            raise Stop(4, "the pull left no file: the screenshot was not taken")
    finally:
        _discard(temp)
        macssh.remote_run(host, ["rm", "-f", "--", mac_file], environ, 60.0, config)
    sys.stdout.write(json.dumps({"screenshot": str(target)}) + "\n")
    return 0


def _ios_reset(root: Path, args: argparse.Namespace, dev: Device, environ: Mapping[str, str]) -> int:
    """`simctl terminate` (a failure is not one: the app may not be running), then `simctl uninstall`."""
    _ios_run(root, args, dev, [macssh.simctl_argv("terminate", str(dev.udid), dev.app)], environ)
    return _ios_run(root, args, dev, [macssh.simctl_argv("uninstall", str(dev.udid), dev.app)], environ)


def cmd_launch(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    dev = _need_device(root, args.run)
    if dev.backend != "mac-ssh":
        raise Stop(2, "launch is for an iOS simulator: Maestro's launchApp starts an Android app")
    code = _ios_run(root, args, dev, [macssh.simctl_argv("launch", str(dev.udid), dev.app)], environ)
    if code == 0 and not args.dry_run:
        sys.stdout.write(json.dumps({"launched": dev.app}) + "\n")
    return code


def cmd_screenshot(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    dev = _need_device(root, args.run)
    if dev.backend == "mac-ssh":
        return _ios_screenshot(args, root, environ, dev)
    run_dir = paths.run_dir(root, args.run)
    target = evidence_file(run_dir, args.out)
    temp = _temp_name(target.parent, "screen")
    remote_file = _device_file("screen", "png")
    steps = _pull_steps(["shell", "screencap", "-p", remote_file], remote_file, temp)
    if args.dry_run:
        return _run_steps(root, args, dev, steps, environ)
    target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    try:
        code = _run_steps(root, args, dev, steps, environ)
        if code != 0:
            return code
        if not _adopt(temp, target):
            raise Stop(4, "the pull left no file: the screenshot was not taken")
    finally:
        _discard(temp)
        _remove_device_file(dev, remote_file, root, args.run, environ)
    sys.stdout.write(json.dumps({"screenshot": str(target)}) + "\n")
    return 0


def cmd_reset(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    dev = _need_device(root, args.run)
    if dev.backend == "mac-ssh":
        if args.snapshot:
            raise Stop(2, "--snapshot is for an Android emulator: an iOS app is reset by uninstalling it (install it again with maestro_cmd.py install)")
        code = _ios_run(root, args, dev, [macssh.simctl_argv("terminate", str(dev.udid), dev.app), macssh.simctl_argv("uninstall", str(dev.udid), dev.app)], environ) \
            if args.dry_run else _ios_reset(root, args, dev, environ)
        if code == 0 and not args.dry_run:
            sys.stdout.write(json.dumps({"reset": "uninstall", "app": dev.app}) + "\n")
        return code
    if args.snapshot:
        if not dev.snapshot:
            raise Stop(4, "this device has no clean snapshot: start it with up --save-snapshot, or reset without --snapshot (pm clear)")
        step = ["emu", "avd", "snapshot", "load", kvm.SNAPSHOT]
    else:
        step = ["shell", "pm", "clear", dev.app]
    if args.dry_run:
        return _dry([adbtool.guarded(root, args.run, dev, step, timeout=SNAPSHOT_TIMEOUT_S if args.snapshot else APP_TIMEOUT_S)])
    code, out, err = _guard_run(root, args.run, dev, step, SNAPSHOT_TIMEOUT_S if args.snapshot else APP_TIMEOUT_S, environ)
    if code != 0:
        return _emit(code, out, err, root)
    if not args.snapshot and "Failed" in out:
        sys.stderr.write("pm clear did not succeed\n")
        return 4
    if args.snapshot:
        kvm.wait_booted(lambda: kvm.remote_booted(_host(root, args.run, dev, environ), cmdkit.lock_or_stop(), environ, dev.serial) if dev.backend == "remote-kvm"
                        else kvm.local_booted(_tools_env(root, args.run, environ), dev.serial), "the device")
        kvm.reverse_ports(dev.ports, _tools_env(root, args.run, environ), dev.serial)        # a loaded snapshot restarts adbd: the reverses are made again
    sys.stdout.write(json.dumps({"reset": "snapshot" if args.snapshot else "pm-clear", "app": dev.app}) + "\n")
    return 0


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="device.py", allow_abbrev=False,
                                     description="The device of a run (an Android emulator or an iOS simulator): preflight, up, down, status, shell, dump, screenshot, launch, reset.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func, text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, allow_abbrev=False)
        p.set_defaults(func=func)
        p.add_argument("--run", required=True)
        return p

    p = add("up", cmd_up, "start the emulator, wait for the boot, forward the sandbox's ports")
    p.add_argument("--backend", choices=devstate.BACKENDS, required=True)
    p.add_argument("--api", type=int, choices=devstate.APIS, help="Android API level (default 35; 34 is the fallback image)")
    p.add_argument("--lease", help="the lease whose machine runs the emulator (remote-kvm) or the simulator (mac-ssh); without it the host is DEEP_QA_KVM_SSH or DEEP_QA_MAC_SSH")
    p.add_argument("--sandbox-lease", metavar="LEASE", help="mac-ssh only: the Docker-host lease whose sandbox the simulator must reach; the Mac dials that machine itself (remote.py authorize-hop), nothing is opened or listened on here")
    p.add_argument("--sandbox-run", metavar="RUN", help="with --sandbox-lease: the run whose sandbox runs on that lease (default: --run)")
    p.add_argument("--ports", metavar="P,P", help="with --sandbox-lease: the sandbox's published ports the Mac forwards (default: every port the run's sandbox publishes on the lease)")
    p.add_argument("--app", metavar="TARGET_ID", help="the scope's app target, when it has more than one of the platform")
    p.add_argument("--save-snapshot", action="store_true", help="save the clean snapshot after the boot, for reset --snapshot")
    p.add_argument("--gpu", choices=kvm.GPU_MODES, help="the emulator's software renderer (default swiftshader_indirect)")
    p.add_argument("--memory-mb", type=int, help="the emulator's RAM in MB, %d to %d (default %d)" % (kvm.MEMORY_MB_RANGE + (kvm.DEFAULT_MEMORY_MB,)))
    p.add_argument("--cores", type=int, help="the emulator's CPU cores, %d to %d (default %d, or the cores of this machine when fewer)" % (kvm.CORES_RANGE + (kvm.DEFAULT_CORES,)))
    p = sub.add_parser("preflight", help="check that this machine can run the emulator (local-kvm) and start nothing", allow_abbrev=False)
    p.set_defaults(func=cmd_preflight)
    p.add_argument("--backend", choices=("local-kvm",), required=True)
    p.add_argument("--api", type=int, choices=devstate.APIS, help="Android API level whose system image is checked (default 35; 34 is the fallback image)")
    add("down", cmd_down, "stop the emulator and the tunnel of this run's device")
    add("status", cmd_status, "show the device record and whether its tunnel and adb answer")
    p = add("shell", cmd_shell, "run one observe command on the device (anything else exits 4)")
    p.add_argument("--dry-run", action="store_true", help="print the guarded command and run nothing")
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- COMMAND [ARGS...]")
    p = add("dump", cmd_dump, "dump the screen's view hierarchy (uiautomator dump)")
    p.add_argument("--screen", metavar="NAME", help="put the screen into the app model as the page android:/NAME (and its form) instead of printing the dump")
    p.add_argument("--dry-run", action="store_true")
    p = add("screenshot", cmd_screenshot, "take a screenshot into runs/<run>/evidence/")
    p.add_argument("--out", required=True, help="a new .png file inside runs/<run>/evidence/")
    p.add_argument("--dry-run", action="store_true")
    p = add("launch", cmd_launch, "start the app on an iOS simulator (simctl launch)")
    p.add_argument("--dry-run", action="store_true")
    p = add("reset", cmd_reset, "clear the app's data (pm clear, or an uninstall on an iOS simulator), or load the clean snapshot")
    p.add_argument("--snapshot", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {DeviceStateError: 5})


if __name__ == "__main__":
    sys.exit(main())
