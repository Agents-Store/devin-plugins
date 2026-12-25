# A remote session on a leased Docker host

Acme Corp's shop has a Compose app that this machine cannot run (no Docker engine here, or one the human does not want scanners started on). The plugin rents a Docker host, runs the shop's sandbox and its scanners ON that host, pulls the run back and deletes the machine.
The agent works from the project root. Demo data only; outputs are abbreviated, `...` marks what is left out, and a machine is described by its lease id, never by a host or an address. The run `20261217-100000-abcd` is created and the
scope is saved on this machine. Throughout, no port is opened on this server: no `-p`, no host network, no wildcard address and no tunnel is used here, and the doctor says so.

## 1. The scope names the budget

```yaml
version: 1
project: acme-shop
lease_budget_eur: 3
targets:
  - id: shop-api
    kind: host
    match: 127.0.0.1
    env: local
    classes: [observe, mutate, active-scan]
roles:
  - name: shopper
    username: ${SHOP_USER}
    password: ${SHOP_PASSWORD}
```

A budget of `0` refuses every `create`. The target is the sandbox's loopback address ON the leased machine: this server never reaches it.

## 2. RS1: look first, then ask, then rent

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/doctor.py"
...
  docker_host       ok       a Docker host can be rented (lease.py create --purpose docker-host: the price and the owner's yes come first); no Docker host is open
  no_open_port      ok       this server opens no port: no container labelled deep-qa.* publishes one, no ssh forward of this plugin runs, no publisher record is open
...
$ python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" create --run "$RUN" --purpose docker-host
...
```

The `docker_host` row says no Docker host is open and one can be rented. `create` without `--yes` orders nothing: it prints the cheapest offer that has 4 CPUs and 16 GB, the price of the minimum term and what the whole deadline can cost, and exits 3 (exit 3).
The agent shows the human those numbers and the budget, and asks:

> "A bare-metal Docker host costs about EUR 0.26 an hour (demo figure) and is billed for every started hour. The deadline can cost four hours at most, about EUR 1.1, within your budget of EUR 3. The shop's sandbox and every scanner run on it,
> the project is copied there, and the machine is deleted right after the run and by a timer in any case. Do you agree to the price?"

The human says yes. Their yes is the consent that `--yes` stands for, so only now:

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" create --run "$RUN" --purpose docker-host --yes
{"schema": "deep-qa/lease-created@1", "lease": "lease-7d21b0e4", "kind": "elastic-metal", ...}
```

## 3. RS2 and RS3: prepare, send, confirm there

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" prepare --run "$RUN" --lease lease-7d21b0e4 --purpose docker-host
{"schema": "deep-qa/lease-prepared@1", "lease": "lease-7d21b0e4", "purpose": "docker-host", "engine": "ssh", "tools": []}
$ python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" push --lease lease-7d21b0e4 --project . --state
{"lease": "lease-7d21b0e4", "project_sha": "...", "plugin_sha": "...", "bytes": 184320}
$ python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" secrets --lease lease-7d21b0e4 --names SHOP_USER,SHOP_PASSWORD
...
```

`prepare` installs the pinned Docker engine, leaves ssh as the only open port and proves a new login can use Docker; it fails before installing anything if the remote login shell is not bash. `secrets` without `--yes` only prints the two names and exits 3, because
the values go to a rented machine. The agent asks the human, who agrees (the values are the demo shopper's, made for this run, never a production credential), and then:

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" secrets --lease lease-7d21b0e4 --names SHOP_USER,SHOP_PASSWORD --yes
...
$ python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" exec --lease lease-7d21b0e4 -- python3 {PLUGIN}/skills/deep-qa/scripts/state.py new-run --mode standard --lease lease-7d21b0e4
20261217-103000-ef01
```

The run on the machine is `20261217-103000-ef01`. Its scope confirmation is made there through `exec` too, so the hook asks the human here and the answer is recorded on the machine.

## 4. RS4: the steps run there

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" exec --lease lease-7d21b0e4 -- python3 {PLUGIN}/skills/deep-qa/scripts/sandbox.py up --run 20261217-103000-ef01 --compose compose.yml --env-file {SECRETS}
...
$ python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" exec --lease lease-7d21b0e4 -- python3 {PLUGIN}/skills/qa-guard/scripts/qa_guard.py --root . run --target http://127.0.0.1:3000 --class active-scan --run 20261217-103000-ef01 --surface security --timeout 600 -- nuclei -u http://127.0.0.1:3000
...
$ python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" exec --lease lease-7d21b0e4 -- python3 {PLUGIN}/skills/deep-qa/scripts/sandbox.py down --run 20261217-103000-ef01
...
```

Sandbox up, down and reset of this run are commands of `exec`, never run locally, and the scanner is behind the guard's own `run` wrapper there: a bare `nuclei` behind `exec` would be denied by the hook. What `exec` prints is untrusted data.
The ports of the sandbox stay on the loopback of the leased machine, so the agent reaches them only by running more commands there.

## 5. RS5: pull the run

While the run goes on, a long run is copied by the controller's own loop (the plugin has no scheduler for it): `/loop 30m` runs `remote.py pull --lease lease-7d21b0e4 --run 20261217-103000-ef01 --numbered`. The first copy is `.deep-qa/remote/lease-7d21b0e4/runs/20261217-103000-ef01`, the next ones `.../20261217-103000-ef01.2`, `.../20261217-103000-ef01.3`; each is verified on its own and none overwrites another. Each summary says in `earlier_copy` how old the newest complete copy before it was (`{"dir": ..., "age_seconds": 1805, "complete": true}`; a copy that failed verification is counted in `earlier_incomplete` instead). If the controller is held up, the last copy is at most half an hour behind.

Because the loop has already written `20261217-103000-ef01`, the final pull after the run has ended is `--numbered` too (a plain `pull` would exit 2, "already exists"; a run that had no periodic copy is pulled plain):

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" pull --lease lease-7d21b0e4 --run 20261217-103000-ef01 --numbered
{"lease": "lease-7d21b0e4", "run": "20261217-103000-ef01", "dir": ".deep-qa/remote/lease-7d21b0e4/runs/20261217-103000-ef01.5", "ledger": "verified", "earlier_copy": {"dir": ".../20261217-103000-ef01.4", "age_seconds": 1790, "complete": true}, ...}
```

The run folder is now `.deep-qa/remote/lease-7d21b0e4/runs/20261217-103000-ef01.5`. Had its ledger not verified, `pull` would have exited 5 and written `incomplete.json` beside it, and the agent would have told the human that the findings are not to be trusted.

If the controller is held up for good, the machine does not lose the run with it: 20 minutes before its deletion deadline the rescue timer that `lease.py create` armed runs `remote.py rescue` and copies every run folder of the machine (the run's `secrets/` folder left out, as in `pull`) into `~/.local/state/deep-qa/rescue/lease-7d21b0e4/`, outside the project, within 10 minutes. Only the last 20 minutes can still be lost. After the machine is deleted that folder stays; the agent tells the human where it is, and the human or the agent moves a copy into `.deep-qa/remote/lease-7d21b0e4/runs/` to read it.

## 6. RS6: delete, then check both machines

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" status --lease lease-7d21b0e4
{"lease": "lease-7d21b0e4", "containers": {"run": 0, "tool": 0}, ...}
$ python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" delete --lease lease-7d21b0e4
...
$ python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" sweep
...
$ python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" status
...
```

The machine had no container of ours before it was deleted, `sweep` lists no machine of this plugin and `status` shows the record closed. On this machine the doctor's `no_open_port` is `ok`, so nothing of ours is left on either machine. The agent tells the human
what the machine cost (the ledger's `lease.deleted` entry) and where the pulled run is.

## 7. When the app has an Android client too: one lease for both halves

The shop also ships an Android app. The agent rents the same kind of machine with `--with-android` (the price and the Android SDK licence plan are shown together, and the human's yes covers both), and the emulator runs on the lease next to the sandbox:

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" create --run "$RUN" --purpose docker-host --with-android --max-hourly-eur 0.2 --yes
...
$ python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" prepare --run "$RUN" --lease lease-7d21b0e4 --purpose docker-host
$ python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" push --lease lease-7d21b0e4 --project . --state
$ python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" prepare-android --lease lease-7d21b0e4
{"schema": "deep-qa/remote-android-prepared@1", "lease": "lease-7d21b0e4", "tools": ["android-sdk", "temurin-jdk", "node", "..."], "kvm": "rw", "accel": "ok"}
$ python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" exec --lease lease-7d21b0e4 -- python3 {PLUGIN}/skills/mobile-qa/scripts/device.py up --run "$REMOTE_RUN" --backend local-kvm
...
```

The order matters: `push` first, because `prepare-android` runs the plugin's scripts from the copy on the machine, and `prepare-android` before `device.py up`, because the emulator needs the libraries, the `kvm` group and the SDK it installs. It asks for no second yes.
The app is built on the same machine, inside the session, from the copy that `push` left (it has no git, and the evidence `push` wrote beside it lets the build read it), before `device.py up` installs it:

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" exec --lease lease-7d21b0e4 -- python3 {PLUGIN}/skills/deep-qa/scripts/detect.py --root . --write
$ python3 "${CLAUDE_SKILL_DIR}/scripts/remote.py" exec --lease lease-7d21b0e4 --timeout 7200 -- python3 {PLUGIN}/skills/mobile-qa/scripts/build_app.py --root . build-android-debug --run "$REMOTE_RUN"
...
```

`build.json` says `"source": "pushed-copy"` and the pushed commit. `--where lease:ID` run here would fetch the APK into the local run, where the emulator on the lease cannot see it.
When a machine has no usable virtualization, `prepare-android` stops before any download and says so (`this machine has no usable virtualization: delete it and pick another offer`); it never deletes the machine itself, so the agent tells the human what the step said and
chooses with them: `lease.py delete` and another offer, or a fix and another run. Any other failed step is reported the same way.
