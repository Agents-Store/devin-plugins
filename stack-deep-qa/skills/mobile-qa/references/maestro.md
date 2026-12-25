# Maestro flows

(On an iOS simulator Maestro runs on the Mac: `maestro_cmd.py test --where mac`, see [ios-mac.md](ios-mac.md). The flow rules below hold there as well; the adb, logcat and
device-lost parts are Android's.)

The quirks of a simulator that a flow meets (`back`, `hideKeyboard`, text selectors, tab labels, the optional sheets after a sign-in and the strong-password sheet) are listed in [ios-mac.md](ios-mac.md), "Flow quirks on iOS".

`maestro_cmd.py` (`scripts/maestro_cmd.py`) installs the run's APK on its device, reads a flow and runs it with the pinned Maestro. `mobile_results.py`
turns what the run left behind into `MOB-` finding candidates. A passing flow gives no finding. A failed assertion is a candidate, never a healed one:
the agent may adjust a locator or a wait in a flow, and the assertion stays as it is.

```bash
RUN=<run id>
python3 skills/mobile-qa/scripts/maestro_cmd.py install --run "$RUN"
python3 skills/mobile-qa/scripts/maestro_cmd.py check --run "$RUN" --flow flows/login.yaml
python3 skills/mobile-qa/scripts/maestro_cmd.py test --run "$RUN" --flow flows/login.yaml
python3 skills/mobile-qa/scripts/maestro_cmd.py test --run "$RUN" --flow flows --include-tags smoke --role alice
python3 skills/mobile-qa/scripts/mobile_results.py candidates --run "$RUN" --dir ".deep-qa/runs/$RUN/mobile/maestro/1"
```

Every command that touches the app goes through `qa_guard.py run --target app:<package> --surface android --class <class>`. `--dry-run` (on `install` and
`test`) prints the guarded commands and runs none; every one of them passes the real gate of the guard.

## Install

`install` reads the package of the APK again with `build_app.package_of` and runs `adb -s <serial> install -r -t <file>` (class `mutate`, never `-g`).

- Another package than the scope's app is exit 4 and nothing is installed.
- The default APK is `runs/<run>/mobile/app.apk`; its sha256 must be the one `mobile/build.json` holds, or the command exits 5. `--apk PATH` is read the way
  `build_app.py` reads it (a file inside the project, not a link, not in the state folder) and goes through the same package check.
- What is installed is a private copy of the file that was read and checked, removed afterwards: the file cannot change between the check and the install.

## What a flow may do

A flow is a header, `---`, and its commands. `check` (and `test`, before it runs anything) reads the file through the pinned `yq`, as two YAML documents, and
refuses everything outside this list.

- The header holds `appId`, `name`, and optionally `tags`, `properties` and `env`. `appId` is the scope's Android app. `name` is the file's stem
  (`login.yaml` is `name: login`; the stem is lower-case letters, digits, `.`, `_` and `-`), because the JUnit report names a flow by it. Hooks (`onFlowStart`,
  `onFlowComplete`) and anything else are refused.
- The commands: `launchApp`, `stopApp`, `killApp`, `clearState`, `tapOn`, `doubleTapOn`, `longPressOn`, `inputText`, `inputRandomText`, `inputRandomNumber`,
  `inputRandomEmail`, `inputRandomPersonName`, `eraseText`, `hideKeyboard`, `pressKey`, `back`, `scroll`, `scrollUntilVisible`, `swipe`, `assertVisible`,
  `assertNotVisible`, `takeScreenshot`, `waitForAnimationToEnd`, `extendedWaitUntil`, `openLink`, `runFlow`, `repeat` and `retry`. Nothing else.
- Refused, whatever the spelling: `runScript` and `evalScript` (they run JavaScript on this machine), every `*WithAI` command and `--analyze` (they send
  screenshots to a cloud), an `appId` of another app in `launchApp`, `stopApp`, `killApp` or `clearState`, an `openLink` that is neither an http(s) URL of a scope
  target nor a deep link of the app's own manifest (a custom scheme that a deep-link intent filter of the scope's app declares, and that filter's host where
  it names one, from the manifest `app_model.py import-android-manifest` put in the app model; with no manifest imported a custom scheme is refused, and
  `intent:`, `market:`, `tel:`, `sms:`, `mailto:`, `file:`, `content:` and `javascript:` are always refused, and so is any `http`, `https` or `ftp` link that is not
  written `scheme://host` or that the scope does not cover, whatever a filter declares), a `takeScreenshot` that names a path, a `when` or `while` condition with a
  `true:` expression, and a folder with a `config.yaml`.
- `runFlow` (or `file:` of `repeat` and `retry`) names a plain relative `.yaml` or `.yml` file inside the folder of the flow, links followed. That file is read and judged
  like the flow itself, and so are the files it runs, up to 50 files and 2000 commands.
- A flow and every subflow is read once, as a regular file (a link, on the file or on the way, is refused; a folder with a `.yaml` or `.yml` entry that is not a regular file is exit 4),
  checked, and written with the same layout into `<out>/flows/` (mode 0700). Maestro runs that copy, so an edit or a new link made after the check changes nothing, and a copy that
  differs from what was read is exit 5. `commands:` is a key of `runFlow`, `repeat` and `retry` only; any other command with it is refused.
- A `${...}` is allowed only as a role variable, `${MAESTRO_<NAME>}`. Any other `${...}` is a JavaScript expression that Maestro would evaluate here, and is refused
  in every string of the flow.

## Roles and secrets

`--role NAME` passes the values of one role of `scope.yml` to the flows. Each field of the role but `name` and `token` becomes a variable: a role with `username` and
`password` gives `MAESTRO_USERNAME` and `MAESTRO_PASSWORD`, and a flow types it with `inputText: ${MAESTRO_PASSWORD}`. The `token` field never becomes a variable, whether its
variable is set or not: a UI flow types the role's credentials and has no use for a bearer token (a role that logs in at run time names a `token` variable that stays unset on
purpose, and `api_cmd.py login` keeps the token in the run's store). A role with a `token` and nothing else has no value to pass and is refused. The values are read from the variables the
scope names and reach Maestro only through its environment: never `-e` (a value in the command line), never a file of the project. A role field named like one of
Maestro's own switches (`cli_*`, `disable_*`, `driver_*`) is refused.

A flow that puts a role variable into `inputText` has typed a role value. Its screenshots cannot be scrubbed by text, so none is kept: `maestro_cmd.py test`
writes `typed.json` next to the report, and `mobile_results.py` keeps images only for a flow the file lists as clean (no file means no image). After the run every picture and recording (png, jpg, jpeg, gif, webp, mp4, mov) under `artifacts/` of a flow that typed a role value is deleted, and so is every one under `debug/` when any flow typed one;
with no `typed.json` all of them go. Everything else
Maestro wrote is cleaned of the role and target values after the run, and the run's output is masked before it is written.

## The Maestro process

The pinned `maestro` of `tools.lock.json` runs on the machine of the agent, with the pinned JDK 17, on the device of `device.json`: `maestro --device <serial>
test --format junit --output <out>/report.xml --test-output-dir <out>/artifacts --debug-output <out>/debug <flow>`. The global `--device` goes before `test`. The
installer script is never run and Maestro never updates itself.

Its environment is an allow-list: `PATH`, `HOME`, `LANG`, `LC_ALL` and `TMPDIR` of the caller, `JAVA_HOME`, the role's `MAESTRO_<NAME>` variables and the telemetry
switches `DO_NOT_TRACK=1`, `MAESTRO_CLI_NO_ANALYTICS=1` (any value, even `false`, switches the analytics off: never write `0` or `false`),
`MAESTRO_DISABLE_UPDATE_CHECK=true` and `MAESTRO_CLI_ANALYSIS_NOTIFICATION_DISABLED=true`. The adb server variables are dropped, so nothing points Maestro at another
server or device. On `remote-kvm` Maestro reaches the device through the forwarded adb server of the run, and the command refuses to start when the tunnel is gone.

A run writes `runs/<run>/mobile/maestro/<n>/` (mode 0700): `report.xml`, `artifacts/`, `debug/`, `typed.json`, `run.log` (masked), `logcat.txt` (masked, the last 4 MB of
`adb logcat -d`, taken through the guard at class `observe`) and a ledger note of the scanner `maestro`. Maestro exits 1 when a flow fails: that is a run that ran. A
driver that did not start is a failed run with the hint `try an API 34 emulator: device.py up --api 34` (the note carries `hint: driver-start`, and the report shows the
hint in its own language); it is never a finding.

When a flow fails, the printed JSON of `test` also holds `"failures": [{"flow": NAME, "why": TEXT}]`: the failed cases of the report (at most 10, in the report's order), each with the flow's name and its failure message, masked by value and cut
to 200 characters. The field is absent when nothing failed and when the report was not written or cannot be read (the failed note says so then). It names the flows; the report and `candidates` stay the evidence.

When the guard ends the command with one of its own codes (125 a refusal, 124, 126, 127), `test` (and Monkey) print the guard's reason and detail instead of an empty reason: `maestro did not run (exit 125): the guard refused it: class-too-low: tool=maestro;
required_class=mutate; detail=...`, read from the guard's JSON answer (or, without one, the last words it wrote), masked, and the ledger note's `error` holds the same text.

## Results

`mobile_results.py candidates` reads one output folder and writes `candidates/mobile-<n>.json` (`{candidates, skipped, files, over_limit, other}`). A candidate id is `MOB-`
and 8 hex digits of the sha256 of `android|screen|oracle|signature`; Maestro names no screen, so the screen is the flow's name (`app` for a fatal exception of the logcat).

| Oracle | Level | From |
|---|---|---|
| `maestro-assertion` | 2 | a failed case of `report.xml` whose failing step in `commands.json` is an assertion, or whose message is `Assertion is false: ...` |
| `crash` | 1 | `logs/crash-report.txt` of a flow |
| `anr` | 1 | `logs/anr-report.txt` of a flow |
| `logcat-fatal` | 1 | a `FATAL EXCEPTION` in `logcat.txt` of a process of the app that started after the first start of the app in the capture (the clean start); another app's process and a crash before that start do not count |

A flow that failed on anything else (an element that was not found, a timeout) is a locator or a wait, listed under `other` and never a candidate. The evidence of a candidate is
`evidence/android/<sig16>.json` (the failing step with its index, the command and its arguments, and a masked excerpt of at most 2 KB) and the screenshot of the failing step
when the flow typed no role value. The importer reads only files that are plain and not links, with strict limits (4 MB of XML, 12 levels, 5000 cases, no `<!DOCTYPE` or `<!ENTITY`),
and replaces invalid UTF-8. `mobile_results.passed_flows(report.xml)` lists the names of the flows that passed, which are their files' stems.

## What the live run settled (2026-12-12) and what it left open

Maestro 2.13.0 ran on the API 35 `google_apis` emulator of a leased machine, through the forwarded adb server (no adb server on this machine), against the demo app. Recordings:
`tests/fixtures/maestro/live/` (`report.xml`, `commands.json`, `manifest.json`, the folder listing, a report and a commands file of a run that lost the device); the older hand-written files
under `tests/fixtures/maestro/` stay as the shapes of a crash and an ANR, which no run produced.

- **Maestro finds the device through the forwarded server on port 5037 and runs on API 35 and on API 34**: a health-check flow (`launchApp` with `clearState`, `tapOn` by id, `inputText`, `hideKeyboard`,
  `assertVisible`) and a login flow pass on API 35; the health-check flow passed on API 34. Maestro's own list of supported API levels (29 to 34) is out of date for the API 35 image, so the default stays 35.
  **Runs were not steady**: some lost the device at the flow's first `launchApp` (`Command failed (host:transport:emulator-5554): device offline`, or `Device server died ... UNAVAILABLE`), and
  the same flows passed in the next run; the report of such a run can say only `Unknown error` while Maestro's own log says `device offline`. The plugin therefore reads the run's logs too: a run that
  exits non-zero and names a lost device is a **failed note with the hint `device-lost` and no candidate** (`not found` and `Unknown error` alone are ordinary failures), and it stops Maestro's on-device driver
  through the guard before and after each run. Whether that stop helps is **not shown** (runs failed with it in place); the ssh forward was ruled out (the same loss with Maestro run on the leased machine), and so were a settle step after the boot, another renderer and `adb reconnect offline`. **A larger AVD cured it
  in the one measurement made: 4096 MB and 6 cores, 10 passes in 10 runs against 1 in 10 on the AVD's own size; they are the defaults of `device.py up` now** (see [android-emulator.md](android-emulator.md)); a loss can still happen, and then the hint below applies. The importer reads such a run as an error that is a locator or a wait, never a finding (`failing_step` says `launchAppCommand`, not an assertion).
  **The plugin never re-runs a flow itself** (that would be a second mutate action the agent did not ask for): the note's hint tells the agent to check the device (`device.py status`; the orchestrator, not an explorer or a verifier, runs `device.py down` and
  `up` if it does not answer) and to run the flow **once more through the guard**; a second loss of the same flow in a row is to be reported as an infrastructure problem, never as a finding about the app (the [mobile-qa skill](../SKILL.md) states the rule). The live suite
  restarts the device and runs the flow again, at most three times, and counts the tries.
- **`MAESTRO_<NAME>` variables reach a flow.** `--role shopper` gave the flow `${MAESTRO_USERNAME}` and `${MAESTRO_PASSWORD}` (the role's fields), and the login that typed them succeeded; the
  fallback of a private inlined copy is not needed. The environment of the flow (the first command of `commands.json`, `defineVariablesCommand`) holds the plugin's switches
  (`MAESTRO_CLI_NO_ANALYTICS=1`, `MAESTRO_DISABLE_UPDATE_CHECK=true`) and Maestro's own `MAESTRO_FILENAME`, `MAESTRO_DEVICE_UDID`, `MAESTRO_SHARD_ID`, `MAESTRO_SHARD_INDEX`.
- **The shapes**: `report.xml` is `<testsuites><testsuite name="Test Suite" device="..." tests failures time timestamp><testcase id name classname file time timestamp status>`, `status` is `SUCCESS` or
  `ERROR`, a failed case has a `<failure>` child (`Assertion is false: ...`, `Unknown error`, or the stack of a `DeviceServerDiedException`); the `device` attribute of the suite holds an error text
  (`could not connect to TCP port 5554`: Maestro asks the console through the client). `commands.json` is a list of `{command: {<name>: {...}}, metadata: {status, timestamp, duration, sequenceNumber, depth,
  evaluatedCommand, error?}}`, `status` `COMPLETED` or `FAILED`, the names `defineVariablesCommand`, `applyConfigurationCommand`, `launchAppCommand`, `tapOnElement`, `inputTextCommand`,
  `hideKeyboardCommand`, `assertConditionCommand`. A flow's folder is named by its `name` (the file's stem): `artifacts/<YYYY-MM-DD_HHMMSS>/<name>/{commands.json, manifest.json, logs/maestro.log,
  logs/device-logcat.txt}`, and `debug/.maestro/tests/<time>/maestro.log`.
- **Pictures outside `artifacts/` and `debug/`**: none. Maestro writes `~/.maestro/` (`analytics.json` with `enabled: false`, `deps/`, `promotion-state.json`, `sessions`) and `~/.cache/maestro/logs/`
  under the caller's home, never a picture or a recording there.
- The device log of a crash made on purpose (`am crash`, `kill -SEGV`, a stopped process sent input) was recorded (`fixtures/android/live/logcat-{java-crash,native-crash,anr}.txt`, see [monkey.md](monkey.md)). Open: the text of Maestro's own `crash-report.txt` and `anr-report.txt` (no flow crashed the app), the differential of YAML scalar typing between the pinned `yq`
  and Maestro's SnakeYAML, and a folder copy with subflows run exactly as the original.
