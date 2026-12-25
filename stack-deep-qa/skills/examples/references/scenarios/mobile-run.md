# A mobile run of Acme Corp's Expo app

Acme Corp's repository also holds an Expo app, `com.example.shop`, that talks to its backend, which the sandbox runs (the app reaches it at `http://127.0.0.1:3000`, the published port of the `api` service that `sandbox.py ports` prints, through `adb reverse`; `10.0.2.2` is refused). The human asks for a deep QA pass of the Android app. The laptop has no KVM, so the
emulator runs on a machine the plugin rents and deletes. The agent works from the project root. Demo data only; outputs are abbreviated, `...` marks what is left out, and a machine is described by its lease id,
never by a host or an address. The run `20261211-090000-abcd` is already created, the scope is saved and confirmed, and the sandbox is up. This scenario adds one confirmation to the scope's: the price of the machine. Paths are relative to the project.

## 1. The scope names the app and the budget

The human's `scope.yml` holds an `app` target with the classes the run uses (Monkey needs `active-scan`), the origins the app talks to, a role, and the money the run may spend:

```yaml
version: 1
project: acme-shop
lease_budget_eur: 3
targets:
  - id: shop-android
    kind: app
    match: com.example.shop
    env: local
    classes: [observe, mutate, active-scan]
    platform: android
    backends: [http://127.0.0.1:3000]
  - id: shop-api
    kind: host
    match: 127.0.0.1
    env: local
    classes: [observe, mutate]
roles:
  - name: shopper
    username: ${SHOP_USER}
    password: ${SHOP_PASSWORD}
```

A budget of `0` would refuse the next step: the draft scope carries `0` until the human writes a number.

The backend is the sandbox's `api` service: `sandbox.py ports` printed its published port, and the app is pointed at it as the mobile-qa skill's "Pointing the app at the sandbox" says: the project's committed
`.env` sets `EXPO_PUBLIC_API_URL=http://127.0.0.1:3000` (the number `sandbox.py ports` printed, committed before the build), and the app's build allows cleartext HTTP to loopback (`usesCleartextTraffic` in `expo-build-properties`). The device sees that port on its own loopback through
`adb reverse`; the emulator's host alias `10.0.2.2` would be refused.

## 2. Step 4a: look first, then ask, then rent

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" sweep
...
$ python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" create --run "$RUN"
...
```

`sweep` only lists, and it lists no machine, so nothing is left from an earlier run. `create` without `--yes` orders nothing: it prints the cheapest offer in stock, the price of the minimum term, what the
whole deadline can cost and the Android SDK licence plan, and exits 3. The agent shows the human those numbers and the budget, and asks (in Claude Code with a question, not a sentence in a report):

> "A bare-metal machine with KVM costs about EUR 0.26 an hour (demo figure) and is billed for every started hour, even powered off. The deadline can cost four hours at most, about EUR 1.1, within your budget of EUR 3.
> The machine is deleted right after the tests, and a timer deletes it in any case. The Android SDK terms are in the output above. Do you agree to the price and to the terms?"

The human says yes. Their yes is the consent that `--yes` stands for, so only now:

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" create --run "$RUN" --yes
{"schema": "deep-qa/lease-created@1", "lease": "lease-5f3a9c10", "kind": "elastic-metal", ...}
$ python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" prepare --run "$RUN" --lease lease-5f3a9c10 --surface android
...
```

The deadline was armed before `create` waited for anything. `prepare` copied the plugin to the machine and installed its tools. Had the order failed, or `prepare`, the machine would have been deleted by the command itself.

## 3. Build the app, start the device

The device forwards the sandbox's ports, so it starts after the sandbox. The build runs the project's own code; this repository is the human's own, so it is built here.

```console
$ python3 "${CLAUDE_SKILL_DIR}/../mobile-qa/scripts/build_app.py" build-android-debug --run "$RUN"
...
$ python3 "${CLAUDE_SKILL_DIR}/../mobile-qa/scripts/device.py" up --run "$RUN" --backend remote-kvm --lease lease-5f3a9c10
...
$ python3 "${CLAUDE_SKILL_DIR}/../mobile-qa/scripts/maestro_cmd.py" install --run "$RUN"
...
```

`build-android-debug` read the package of the APK and found `com.example.shop`, the scope's app. `maestro_cmd.py install` read it again before it installed anything. `device.json` now holds the serial `emulator-5554`.

## 4. The explorer writes a flow

The mobile explorer takes `SURFACE: android`, `DEVICE: remote-kvm`, `BACKEND: http://127.0.0.1:3000`, `APP_ID: com.example.shop` and the APK. It dumps the login screen into the
app model (`device.py dump --screen ui.Login`) and lists the screens from the manifest as `android:/ui.Login`, `android:/ui.Cart` and `android:/ui.Checkout`: the class of an activity, written relative to the package.
It writes a flow for the `shopper` role, `.deep-qa/runs/20261211-090000-abcd/mobile/flows/checkout.yaml`, and records it with `flows.py add` (its steps name those nodes):

```yaml
appId: com.example.shop
name: checkout
---
- launchApp:
    clearState: true
- tapOn:
    id: login_username
- inputText: ${MAESTRO_USERNAME}
- tapOn:
    id: login_password
- inputText: ${MAESTRO_PASSWORD}
- tapOn: Sign in
- tapOn: Add to cart
- assertVisible: "Total: 19.99"
```

```console
$ python3 "${CLAUDE_SKILL_DIR}/../mobile-qa/scripts/maestro_cmd.py" check --run "$RUN" --flow ".deep-qa/runs/$RUN/mobile/flows/checkout.yaml"
...
$ python3 "${CLAUDE_SKILL_DIR}/../mobile-qa/scripts/maestro_cmd.py" test --run "$RUN" --flow ".deep-qa/runs/$RUN/mobile/flows/checkout.yaml" --role shopper
...
$ python3 "${CLAUDE_SKILL_DIR}/../mobile-qa/scripts/mobile_results.py" candidates --run "$RUN" --dir ".deep-qa/runs/$RUN/mobile/maestro/1"
...
```

`check` accepted the flow: its commands are on the closed list, `appId` is the scope's app, and the only `${...}` are role variables. The `assertVisible` failed, so there is one candidate. The flow typed a role
value, so the run kept no screenshot of it. The assertion stays as it is; the app is wrong, not the test.

A second flow loses the device at its first command. The note says `device-lost` and the hint says to check the device and run the flow once more through the guard. The plugin did not run it again by itself. The agent
checks `device.py status`, runs the flow once more, and it passes. Had it lost the device again, the task would be `failed` with the reason "infrastructure: the device was lost twice in a row" and no finding.

## 5. Monkey, and the verifier

```console
$ python3 "${CLAUDE_SKILL_DIR}/../mobile-qa/scripts/device.py" reset --run "$RUN"
...
$ python3 "${CLAUDE_SKILL_DIR}/../mobile-qa/scripts/monkey_cmd.py" run --run "$RUN" --seed 1234 --count 500
...
```

Monkey injected 500 events and the app did not crash: nothing to report, and the task says so. The verifier then takes `MOB-0a1b2c3d` from its evidence alone. For each attempt it resets the app (`pm clear`), runs the
same flow, and reads the new run's candidates into `verify/`:

```console
$ python3 "${CLAUDE_SKILL_DIR}/../mobile-qa/scripts/device.py" reset --run "$RUN"
...
$ python3 "${CLAUDE_SKILL_DIR}/../mobile-qa/scripts/maestro_cmd.py" test --run "$RUN" --flow ".deep-qa/runs/$RUN/mobile/flows/checkout.yaml" --role shopper
...
$ python3 "${CLAUDE_SKILL_DIR}/../mobile-qa/scripts/mobile_results.py" candidates --run "$RUN" --dir ".deep-qa/runs/$RUN/mobile/maestro/2" --out ".deep-qa/runs/$RUN/verify/MOB-0a1b2c3d-1.json"
...
```

The assertion failed again in two of three attempts, and the verifier counts that itself; it never takes a number from the candidate or from the explorer's message. It stores the finding with what happened:

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" add --run "$RUN" --candidate MOB-0a1b2c3d --reproductions 2 --attempts 3 --confidence medium --oracle-level 2
...
```

## 6. Step 10a: nothing is left running, then the report

After the last mobile test, and before the report is built, the device comes down, then the machine is deleted, and the sweep must list nothing of this run:

```console
$ python3 "${CLAUDE_SKILL_DIR}/../mobile-qa/scripts/device.py" down --run "$RUN"
...
$ python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" delete --lease lease-5f3a9c10
...
$ python3 "${CLAUDE_SKILL_DIR}/scripts/lease.py" sweep
...
```

Then `report.py build` writes the report: its `Machines` section lists the lease with its kind, its lifetime from creation to deletion, the EUR the deletion entry of the ledger recorded, and the state `deleted`. The section is built from the ledger's deletion
entries, which is why the machine is deleted first: a machine with no deletion entry, or one deleted after the report was built, shows as `RUNNING` at the price it reserved until `report.py build` is run again. For an iOS run the same steps use `--kind namespace-macos` (billed by the minute,
a server-side deadline) or `--kind apple-silicon` (Apple's 24 hour minimum), `prepare --surface ios`, `device.py up --backend mac-ssh`, `build_app.py build-ios-simulator` and `maestro_cmd.py test --where mac`; Monkey and the
traffic capture are skipped there with the reason "Android only".
