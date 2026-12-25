# Device backends

`device.py up --backend` takes `local-kvm`, `remote-kvm` or `mac-ssh`.

| Backend | Where the device runs | What this machine needs |
|---|---|---|
| `local-kvm` | an emulator on this machine | KVM, the pinned SDK, Maestro and the pinned JDK, free ports 5554 and 5555 |
| `remote-kvm` | an emulator on a host reached over ssh | the pinned adb (the platform-tools alone) and Maestro, no adb server, a host (below) |
| `mac-ssh` | an iOS simulator on a Mac reached over ssh | ssh and a Mac (`DEEP_QA_MAC_SSH` or a Mac lease): no adb, no Maestro here; Xcode, the pinned Maestro and JDK on the Mac ([ios-mac.md](ios-mac.md)); with `--sandbox-lease` the Mac dials the sandbox on a Docker-host lease itself, so this machine opens no tunnel and no socket |

Run `doctor.py` first: its rows `adb`, `android_sdk`, `aapt2`, `maestro`, `kvm` and `kvm_adb` say what is missing, and the `android` capability lists
only the backends whose parts are all there.

## local-kvm

`/dev/kvm` must be readable and writable for the user that runs the emulator (on Ubuntu: the group `kvm`; add the user and log in again).
`up` checks the CPU's virtualization flag, `/dev/kvm`, `emulator -accel-check`, memory, disk, the two ports and the installed image, and names every part that is missing. The
server of the agent is not an emulator machine: use it only when it has KVM, and keep the emulator off the machine that holds other work.

**`device.py preflight --backend local-kvm [--api N]`** runs exactly those checks and starts nothing (no emulator, no adb server, no AVD, no run needed): it prints `ok`, or exits 4 with every missing part on one line, so a machine that cannot run the emulator is known in seconds, before the SDK download. The first part it names is the CPU: a CPU with neither `vmx` (Intel) nor `svm` (AMD) in the `flags` line of `/proc/cpuinfo` cannot run the emulator, and the message says that instead of leaving the emulator to fail. Off Linux, or where the flags are not read (an Arm machine lists `Features`), that part is not applicable and nothing is claimed. `doctor.py` says the same in its `kvm` row.

### local-kvm on a lease

A Docker-host lease rented with `lease.py create --purpose docker-host --with-android` is bare metal with KVM, so `local-kvm` can run **on the lease**: the plugin runs there too (`remote.py exec -- python3 {PLUGIN}/skills/mobile-qa/scripts/device.py up --run R --backend local-kvm`), and the run, the guard, the sandbox's loopback ports and the emulator share one machine. `up` forwards the sandbox with `adb reverse` from the run's own `env.json`, so no tunnel and no port on this server is needed. The emulator starts in its own session with no stdin, which is what lets it outlive the one ssh session of an `exec`; that has not been seen on a live Ubuntu 24.04 machine yet. `device.py status` of a `local-kvm` device prints `emulator_alive`: `true` while the recorded `emulator_pid` is a process of the same user whose command line is our emulator (`-avd deepqa`), `false` when it is gone or is another program (no signal is sent), beside the `adb_state` that `adb get-state` gives (`unknown` when the emulator is gone). A device on `remote-kvm` has no such field: its process is on the host. Sizing and the price cap: [leases](../../deep-qa/references/leases.md).

## remote-kvm

The adb server runs on the host. This machine forwards its own adb port to it with one ssh tunnel, so no adb server may run here: `up`
refuses when port 5037 is taken ("no local adb server may run"). Stop a local server with `adb kill-server`, or use `local-kvm`.

This machine needs the pinned adb client and no emulator, so the platform-tools alone are enough:
`python3 -B provision.py install --tool android-sdk --packages platform-tools --yes` fetches that one package with the same checksums and under
the same licence text and terms as the whole entry (the plan, without `--yes`, lists the one package). `up` checks that `adb version` reports the
pinned revision, because a client of another version restarts the server it talks to.

```bash
python3 -B provision.py install --tool android-sdk --packages platform-tools --yes
```

The host comes from one of two places:

- a lease (`--lease ID`): a machine this plugin rented with `lease.py create` and prepared with `lease.py prepare --surface android`. Its
  login, key and private known-hosts file come from the lease record; the machine is deleted by `lease.py delete`, never by `device.py down`.
- `DEEP_QA_KVM_SSH`: a host the user names, as `host` or `login@host` (a name from the user's ssh configuration works too). The plugin does not rent,
  prepare or delete it: it is prepared by hand.

A host named in `DEEP_QA_KVM_SSH` is named as `login@address` or by a name of the user's ssh configuration, never as a bare IP address (the guard reads an address on a command
line as a target of its own, and the traffic capture puts the host on a guarded command line). It needs:

- Linux x86_64 with `/dev/kvm`, and the login in the group `kvm` (readable and writable for that login);
- the X11 and xcb libraries the emulator links against (the lease's setup script installs `libx11-xcb1`, `libxcb-cursor0`, `libxdamage1`,
  `libxcomposite1`, `libxcursor1`, `libxi6`, `libxtst6`, `libxkbfile1`, `libxkbcommon0`, `libxkbcommon-x11-0`, `libnss3`, `libpulse0`, `libasound2t64`,
  `libgl1`, `libegl1` and `libdbus-1-3` on Ubuntu 24.04), plus `unzip` and `python3-venv`;
- Python 3.12 (the plugin's installer runs there);
- `ss` (iproute2) and `pgrep` (procps): `up` reads the listeners with `ss -ltn`, and uses `pgrep` to know whether the host's adb server was there before.
  Without `ss`, `up` stops (it cannot prove the ports are loopback only). Without `pgrep`, `up` records the server as not its own and `down` never stops an adb
  server it cannot prove it started, and it cannot find an emulator by name;
- the plugin's `deep-qa` scripts copied there, and the pinned toolchain installed as `provision.py` lays it out under the login's home folder
  (`~/.cache/deep-qa/tools`): `python3 -B provision.py install --tool temurin-jdk --yes`, then the same with `--tool android-sdk`, which prints the
  SDK terms first (Maestro runs on this machine, not on the host);
- for the traffic capture ([traffic.md](traffic.md)): the pinned mitmproxy, `python3 -B provision.py install --tool mitmproxy --yes` there (it needs Python 3.12: uv fetches it, or run
  `provision.py` with `python3.12`; `lease.py prepare --surface android` installs it on a lease), and `timeout` and `sha256sum` from coreutils. The proxy listens on the host's
  loopback address only, and its raw flows live in a private folder of the login's home (`~/.cache/deep-qa/traffic-<token>`) that is deleted when the capture ends;
- an ssh login by key, with no passphrase prompt (`BatchMode`), and loopback ports free for every sandbox port the run publishes.

Every ssh command line of the plugin, whoever builds it (`device.py`, `lease.py`, the `doctor.py` probes), carries one shared set (`sshopts.py`):
`ControlMaster=no`, `ControlPath=none`, `ControlPersist=no`, `ForwardAgent=no`, `ForwardX11=no`, `HashKnownHosts=yes`, `PermitLocalCommand=no`, and
`ClearAllForwardings=yes` on every call but the tunnel. On the command line these win over the user's ssh configuration, so a `Host *` stanza with
`ControlMaster auto` cannot leave a master process behind that nothing tracks or stops (a master would also own the tunnel's forwards, and the teardown would stop a
process that does not own them). Every connection to a rented machine also passes `-F /dev/null`: the user's configuration is not read. `device.py` adds
`BatchMode=yes`, `StrictHostKeyChecking=accept-new`, a private known-hosts file in the run's folder that holds hashed names only, `IdentitiesOnly=yes` and, when
`DEEP_QA_SSH_KEY` is set, that key; the host follows `--`. A host named in `DEEP_QA_KVM_SSH` keeps the user's configuration (the value may be an alias of
it), under the same shared set. `doctor.py --probe` checks `/dev/kvm` and the emulator on the host and reports the exit status only: the host is never shown in
a message, a file or the ledger, and what the tunnel's ssh prints is not kept anywhere.

For a host named in `DEEP_QA_KVM_SSH` the user's own ssh configuration still applies, so `up` reads the effective configuration for it (`ssh -G`) before
anything starts and stops with exit 4, naming the setting, when it holds a `LocalForward`, `RemoteForward` or `DynamicForward`, a `LocalCommand` or
`PermitLocalCommand yes`: those would add to the tunnel's own forwards. `ProxyJump` and `ProxyCommand` stay allowed: they are the way to reach the
host. After the tunnel is up, `up` runs `ss -ltn` on the host and requires every `-R` port to listen on the host's loopback address only. ssh opens its local
forwards before it asks for the remote ones, so a port that is not listening yet is waited for, a second at a time for ten seconds at most. A listener on any
other address is refused the moment it is seen: sshd's `GatewayPorts` makes it listen on every address, and then `up` tears the tunnel and the emulator
down and exits 4.

The only thing that reaches the host from this machine is the tunnel: one `-L` of the adb port and one `-R` per published sandbox port,
all bound to loopback. Nothing else of this machine is exposed, and `adb reverse` gives the device those ports and no others.

```bash
python3 skills/mobile-qa/scripts/device.py up --run "$RUN" --backend remote-kvm --lease "$LEASE"
python3 skills/mobile-qa/scripts/device.py up --run "$RUN" --backend remote-kvm
python3 skills/mobile-qa/scripts/device.py down --run "$RUN"
```
