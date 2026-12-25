# The Android emulator of a run

`device.py` (`scripts/device.py`) is the only thing that starts, reaches and stops the emulator. This page says what it runs, which
facts the live run of 2026-12-12 settled (the section at the end) and which it did not; every line marked UNVERIFIED is documented behaviour that no run has proved yet,
and the code carries a named fallback for it.

## One device, one serial

The emulator is always the AVD `deepqa` on console port 5554, so its serial is `emulator-5554`. `devstate.py` refuses any other serial: a
phone on the local adb server, a network address or a second emulator is never used, and every adb command is `adb -s emulator-5554 ...`
(`adbtool.adb_argv`). The record is `runs/<run>/device.json` (schema `deep-qa/device@1`, mode 0600). It holds no host, no address and no
login: `ssh` says only whether the host came from `DEEP_QA_KVM_SSH` or a lease. **A leased host takes its address and login from the lease's key file in the state home, not from `leases.json`** (the project's file, which the app under test can write): a lease with no key file there, an unusable one, one without an address or login, or one whose address or login differs from the record's is refused with exit 4 (`refused: ...`, no address printed) before any ssh runs, as `remote.py` refuses it ([remote.md](../../deep-qa/references/remote.md)). `lease.py create` writes the two lines once the machine answers ssh.

## What `up` runs

1. A check of the adb client: the pinned platform-tools (`adb version` must report the lock's revision). `remote-kvm` also reads the user's ssh
   configuration for `DEEP_QA_KVM_SSH` with `ssh -G` and refuses any forward or local command in it.
2. `local-kvm`: `/dev/kvm` readable and writable, `emulator -accel-check`, free memory and disk, free ports 5554 and 5555, the system image
   installed. `remote-kvm`: no adb server on this machine (port 5037 free: "no local adb server may run"), then one ssh check on the host
   for `/dev/kvm`, the emulator, the image and `avdmanager`.
3. `avdmanager create avd -n deepqa -k "system-images;android-<api>;google_apis;x86_64" -f`, the hardware-profile prompt answered `no`. The
   pinned `avdmanager` is a plain JVM start script, not the `sdkmanager` shim that fetches an unpinned Android CLI, so it is the one
   command-line tool of the SDK that runs; `sdkmanager` and `android` never do. `ANDROID_USER_HOME` and `ANDROID_AVD_HOME` sit inside the
   tools folder (`provision.mobile_env`), never in the user's `~/.android`.
4. `emulator -avd deepqa -no-window -no-audio -no-boot-anim -gpu swiftshader_indirect -accel on -port 5554 -memory 4096 -cores 6`, detached (`--gpu`, `--memory-mb` and `--cores` change the renderer, the RAM and the cores; a local machine with fewer than six cores gets all of its own); then a wait for
   `sys.boot_completed` (ten minutes at most).
5. `remote-kvm` only: one detached `ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -L <adb port> -R <port> ...`. The `-L`
   forwards this machine's adb port to the adb server on the host, so adb, Maestro and every other adb client here see the remote
   emulator. There is one `-R` per published sandbox port. What this ssh process prints is discarded, and `ControlMaster`, `ControlPath` and
   `ControlPersist` are switched off on every ssh call, so the tracked process owns the forwards. Then `ss -ltn` on the host (polled for ten seconds at
   most while a port has not appeared) proves each `-R` port listens on the host's loopback address only.
6. Through the guard (class `mutate`): `adb -s emulator-5554 shell settings put global http_proxy :0` and `adb -s emulator-5554 reverse --remove-all`, so that a persisted AVD never keeps a proxy or a reverse of an earlier run;
   a device that does not take them is exit 4 and the emulator is stopped again. Then `adb -s emulator-5554 reverse tcp:P tcp:P` for each published sandbox port P (from `env.json`, nothing else). With `--save-snapshot`,
   `adb -s emulator-5554 emu avd snapshot save clean`.

## How the device reaches the sandbox

Only through `adb reverse`: the device's own loopback port P is the sandbox's port P. The emulator's host alias (`10.0.2.2`) is never used,
because it would reach every loopback service of the machine and not only the sandbox's ports; the guard also judges a bare `10.0.2.2` argv
word as out of scope. On `remote-kvm` the reverse is made on the host's adb server, so the `-R` of the same port number carries it back to
this machine: the host's loopback port P listens (bound to loopback only, never to every interface) and relays to this machine's loopback
port P. A port in use on the host makes `ssh` exit (`ExitOnForwardFailure`), and `up` stops with the emulator and the tunnel removed.

## Exit codes

0 ok, 2 usage, 4 refused or unavailable, 5 bad state, 124 to 127 as the guard reports them. A serial in `device.json` that is not `emulator-<n>` (or any
other invalid field) is exit 5, an integrity failure of the run's own state, not 4: the file is refused whole and nothing runs.

## Reset

`reset` runs `adb -s emulator-5554 shell pm clear <package>` through the guard (class `mutate`). `reset --snapshot` loads the `clean`
snapshot instead, only for a device started with `up --save-snapshot`, and then makes the reverses again (a loaded snapshot restarts adbd).

## Screen files

`dump` and `screenshot` write a file on the device with a random name (`/sdcard/deepqa-window-<hex>.xml`, `/sdcard/deepqa-screen-<hex>.png`), pull it with
the guarded `adb pull` into a random temporary name in `runs/<run>/evidence/android/`, rename it over the real name (a link or an old file there is replaced,
never written through) and read the dump back without following links; a pull that left nothing, or a read that fails, is exit 4 and remove the device file afterwards with a plain `adb shell rm -f` that is not guarded, because the file is the wrapper's own.

`dump --screen NAME` hands what it read back to `app_model.import_hierarchy` (a function call) and prints the counts instead of the dump: the model keeps the
resource ids, classes and flags of the screen and never a `text` or a `content-desc`, and deletes `evidence/android/ui-dump.xml` after a successful import (after a failed
one it stays). A dump that is kept, with or without `--screen`, is masked before it gets its name: uiautomator writes an attribute XML-escaped (`P&ss"w` is `P&amp;ss&quot;w`), so the dump
is parsed, every attribute value and text node is masked by value on its decoded text (the scope's role and target secrets, then the credential shapes) and the tree is
written back with proper escaping. A dump that cannot be parsed or masked is removed and the command exits 4. Only values of six characters or more are masked
(the masker's own rule, so that it never hides ordinary words): a shorter role value stays in the dump.

## Stopping

`down` first undoes what a traffic capture that was killed left (its marker `mobile/traffic/active.json`: the device's proxy, the reverse, the private folders here and on the host) and deletes the capture's CA ([traffic.md](traffic.md)); when that fails it exits 4 and keeps the device record, so it can be run again. Then it reads `/proc/<pid>/cmdline` first and acts only when it shows the emulator program started with `-avd deepqa` (on a host the same check runs there, in
the script that stops it, and the program name is matched as well as the AVD): it asks the console to quit (`adb emu kill`) and then signals the
process. A pid that is another process is left alone and its console is not asked to quit. When the host's answer to the start could not be read, the
run goes on with no pid and `down` finds the process by the AVD name on the host, with the same check on each one it finds. `down` stops the tunnel only
when its command line is the one `device.py` built. An adb server (here for `local-kvm`, on the host for `remote-kvm`) is stopped only when `up` can prove it started it (`adb_started` in `device.json`): on
this machine `adb start-server` says "daemon not running" or "daemon started successfully" when it started one; on the host `pgrep` found none before. Every infrastructure adb call names the serial of the record, never a constant. A leased machine is not deleted: `lease.py delete` does that.

## Maestro and API 35

Maestro's own documentation lists Android API 29, 30, 31, 33 and 34 as supported. The default image is API 35 (`--api 35`), and `--api 34` selects the fallback image of `android-image-34`.
**Maestro 2.13.0 ran a health-check flow and a login flow on both images through the forwarded adb server** with no adb server on this machine (API 35 in the first live run, a health-check flow
also on API 34 in the second), so the default stays 35; but **it was not steady**, see "What the live run showed": the device went offline under Maestro in the first runs after a first boot, and the
cause is not known. The API 34 image was not tried as a cure for it (it ran one flow, once).

## What the first live run settled (2026-12-12)

One Elastic Metal machine (`EM-B112X-SSD`, six cores or more, Ubuntu 24.04, `fr-par-2`), the pinned SDK installed by `provision.py` there, a cold boot of the API 35 image in about 50
seconds (`device.py up` about 90 seconds end to end), the demo apps of `tests/live/android_targets.json`. The recordings are under `tests/fixtures/*/live/`.

| Item | Answer |
|---|---|
| TOOLS 10 item 1, a hand-unzipped package | `avdmanager` found `platform-tools`, `build-tools`, the platform and the system image (it writes their `package.xml` from `source.properties` itself the first time it loads the repository) and refused the **emulator** (`"emulator" package must be installed!`): its zip has no `package.xml` and the loader does not make one. `provision.py` now writes that one file (the lock marks the emulator `package_xml: true`); a generic file of ours for the system image hid its details (`contains no system images`), so no other package gets one. `sdkmanager` never ran. |
| item 2, licences | `avdmanager`, the emulator and the cold boot asked for no licence and there is no `licenses/` folder. The Gradle side is in [building.md](building.md). |
| item 3, `avdmanager` | one prompt, `Do you wish to create a custom hardware profile? [no]`, answered `no` on stdin; no `-d` is needed and the AVD gets the plain 320x640 profile. `emulator -read-only` and `-no-metrics` exist; `~/.android/analytics.settings` says `hasOptedIn: false` on a fresh machine, so the emulator sends nothing unless asked. `emulator -accel-check` prints `KVM (version 12) is installed and usable.` and exits 0. The boot wait (`getprop sys.boot_completed`) works as written. |
| item 4, `/dev/kvm` | `crw-rw---- root:kvm` on the leased Ubuntu 24.04, not `0666`: the login must be in the group `kvm`, which `prepare-linux.sh` does and `lease.py` checks in a new login (`test -r -w /dev/kvm` passed). |
| item 5, recipe A and D | the `-L` forward of port 5037 and the `-R` of the sandbox's port work: `adb devices` here lists `emulator-5554 device`, `getprop`, `input tap`, `screencap`, `adb install -r -t` of the APK (streamed through the tunnel) and the screenshot pull all work, and `adb reverse` made through the forwarded server lands on the host's server and its `-R` listener (the app's health check reached the sandbox backend on this machine). |
| console | **`adb emu ...` does not work through the forwarded server**: the adb client connects to the console port on the machine that runs the client, so `adb emu avd snapshot list` answers `could not connect to TCP port 5554`. `device.py up --save-snapshot` is therefore **refused up front on `remote-kvm`** (exit 2, nothing started; the live harness met the refusal), `down` stops the emulator by the host's script and its pid, and `reset` stays `pm clear` (the documented fallback held). The snapshot is for `local-kvm`. |
| the emulator process | the host shows `qemu-system-x86_64-headless -avd deepqa -no-window -no-audio -no-boot-anim -gpu swiftshader_indirect -accel on -port 5554`: `-avd deepqa` is in its command line and the program name is `qemu-system-x86_64-headless`, which the stop script's pattern (`emulator*` or `qemu-system-*`) accepts. |
| `ss -ltn`, `adb start-server` | the `ss -ltn` rows of Ubuntu 24.04's iproute2 are read by the listener check (the `-R` port is found on `127.0.0.1` only); the host's adb server was started by `up` (`adb_started` true) and stopped by `down`. |
| libraries | the list of `prepare-linux.sh` is enough for the emulator to boot headless on Ubuntu 24.04. |

### What the live run showed

- **A leased Elastic Metal machine takes 13 to 20 minutes to be usable**: in the first session the API said `ready` in under a minute and the install of the operating system (`install.status`) ran until minute 16,
  then ssh answered at once; in the second the watcher saw the install finish after 769 seconds and ssh answered 277 seconds later (`prepare` 216 s); in the third after 921 and 284 seconds (`prepare` 271 s; that session's figures are history, no fixture holds them any more); in the fourth (recorded in `fixtures/android/live/lease-timings.json`, which that session re-recorded) after 748.9 and 281.1 seconds (`prepare` 220.3 s). `lease.py` waits for both, as designed. Tags with a colon (`run:<id>`) are kept as written; the timer of the deadline was active before the machine was ready.
- **The deadline fires**: a lease with `--ttl-minutes 30` that nothing touched was deleted by its own systemd timer, the API answered 404 36 seconds after the deadline
  (`tests/live/test_live_deadline.py`, recorded in `fixtures/android/live/deadline-proof.json`).
- **Maestro lost the device in most runs on the AVD's own size, and a bigger AVD cured it in the one measurement made.** Third measurement (`test_05c`, `fixtures/maestro/live/loss-rates.json`): ten runs of the
  health flow in a row on a fresh boot, no restart and no retry, for each candidate (a `.` is a pass, `L` a run the plugin marked device-lost, `x` a failure with neither of its two line shapes):

  | Candidate | Passed | Lost (`L`) | Failed, not marked (`x`) | Loss after a loss |
  |---|---|---|---|---|
  | baseline (the AVD's own RAM and cores) | 1 of 10 | 5 | 4 | 2 of 5 |
  | `adb reconnect offline` after each loss | 1 of 10 | 8 | 1 | 6 of 7 |
  | `-gpu swangle_indirect` | 1 of 10 | 8 | 1 | 6 of 7 |
  | `-gpu guest` | 0 of 10 | 10 | 0 | 9 of 9 |
  | **`-memory 4096 -cores 6`** | **10 of 10** | **0** | **0** | |

  **What `flags: []` means in that recording.** The four candidates that are not the larger AVD ran when `device.py up` passed no `-memory` and no `-cores` (before the 4096 MB and 6 cores defaults), so an empty
  `flags` list there, and the `--gpu` flags alone, mean the AVD's own RAM and cores; the AVD's size was not written into the recording. `test_05c` now reads `hw.ramSize` and `hw.cpu.ncore` from the AVD's `config.ini`,
  gives them to every candidate but the larger AVD as explicit `--memory-mb` and `--cores`, and records them as `avd_own`, so a re-run measures that size and a default of `device.py up` cannot change it.
  The `x` runs are failures the plugin did not recognise as a lost device (the marked shapes were not in their console or logs): the pass rate is the honest number, the loss rate counts only what the marker saw.
  So 4096 MB and 6 cores are **the defaults of `device.py up` now**; another renderer and `adb reconnect offline` did nothing. Caveats: one measurement of ten runs per candidate, the bigger AVD ran last on a
  machine of 24 cores and 189 GB, and the same default AVD size is what the other sessions' failures happened on, which agrees. A second measurement is not made. The earlier findings stay true: the same loss with
  Maestro run on the machine itself, and a settle step (boot animation, background dexopt, quiet wait) that did not help (3 of 3 runs lost after it).
  Earlier measurements, on the AVD's own size: Sessions one and two: runs failed at the first `launchApp` (`device offline`, `Device server died`)
  in the first runs after a boot, and the stop of Maestro's driver through the guard (`am force-stop` of `dev.mobile.maestro` and `.test`, exit 0 each time) did not prevent it. **Session three** (a dedicated test,
  `test_05b`, with the evidence recorded in `fixtures/android/live/loss-evidence-*.txt` and `fixtures/maestro/live/loss-investigation.json`):
  - *Control*, a fresh boot and Maestro at once: run 1 passed, runs 2 (43 s after the boot) and 3 (65 s) were lost. In `test_05b` 6 of the 8 runs were lost (control 2 of 3, directly on the machine 1 of 2, after the settle step 3 of 3); in the other
    tests the retry loop saw 3 lost runs in 10 tries (8 of the health flow, 2 of the balance flow, which lost none), and a restart of the device made the next run pass each time.
  - *Directly on the leased machine* (Maestro run there against the adb server there, no ssh forward at all): run 1 passed, run 2 (41 s after the boot) was lost with the same `device offline` and
    `DeviceServerDiedException`. **That rules out the ssh forward of port 5037 and Maestro's remote path, not the adb server of the machine itself** (it is the same server in both cases), and it rests on one direct loss.
  - *The settle step* (boot animation stopped, `cmd package bg-dexopt-job` run to its end, 15 seconds of quiet; 175 s of dexopt after a fresh boot), then three runs one after another: **all three were lost**, the
    first one included. It does not hold, and it is **not in `device.py`**. (It had passed three runs in a row on the first boot of the session, minutes after the boot, in tests 04 and 05, which is the pattern of
    the other sessions: passes late, losses in the first minutes and in the runs that follow a run.)
  - *`adb reconnect offline`* was measured in `test_05c` (table above): after each loss, 6 of the 7 next runs were lost again; it does not help.
  - *What the logs say at every loss*: the adb server of the machine logs `emulator-5554: connection terminated: read failed` and the device's `adbd` logs `host-N: connection terminated: write failed`, `offline`,
    then a new transport `host-N+1` about 300 ms later, and a few `timeout expired while flushing socket, closing` lines of the server one second after. No `adbd` restart (its pid is the same), no low-memory kill, no
    crash of the system server in the device log; the machine had 180 GB free and a load average of 6 to 7 (the emulator renders with swiftshader); the emulator's own log has nothing after its start-up lines; the
    machine's kernel log was empty for the login. So the link between the emulator and the adb server drops and is made again, and Maestro's call in that moment fails. What drops it is not known.
  Not tried: a second adb server port for Maestro, and a wait after Maestro's *first* run rather than after the boot. **The plugin reports it, it does not hide it**: a run that exits non-zero and whose console or Maestro's own logs (`debug/.maestro/tests/*/maestro.log`: the report
  may say only `Unknown error`) show one of the two exact shapes of a lost device is a failed note with the hint `device-lost`, a marker in its folder and no candidate; the live suite restarts the device
  and runs the flow again, at most three times, and counts the tries (`fixtures/maestro/live/flow-tries.json`).
- Open: why a small AVD drops the link between the emulator and the adb server (the evidence is above: the link is dropped and made again, nothing is killed), whether 4096 MB and 6 cores hold over more runs and on a smaller machine, whether a smaller bump (2 cores, or 3072 MB alone) is enough, and a hand `am force-stop` of the driver, which in the first session was followed by the emulator shutting down (not seen again when the plugin does it through the guard). Tested and did not help: the wait after the boot (the settle step), `adb reconnect offline` after a loss, another renderer.
