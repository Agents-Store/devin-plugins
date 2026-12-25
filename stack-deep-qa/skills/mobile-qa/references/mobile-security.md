# Mobile static security

Three tools read an app without running it and without a device: mobsfscan (source), MobSF (an APK or an IPA) and jadx (a
decompiler). `scripts/mobsec_cmd.py` runs each in a container, keeps a scrubbed result as evidence under
`runs/<run>/evidence/security/<tool>/` and writes one ledger note per tool. An `.ipa` given to `mobsf --ipa` must hold exactly one `Payload/<App>.app/Info.plist` and, when the
scope names an iOS app, be that app; `build_app.py build-ios-simulator` makes one by zipping the simulator `.app` ([ios-mac.md](ios-mac.md); whether MobSF accepts a simulator build is unverified). None of them touches a target, so none needs a scope or goes
through `qa_guard.py run` (the static scanners of [security-qa](../../security-qa/SKILL.md) do not either). Results become
`SEC-` candidates with oracle `sast` (`static_import.py candidates`), and the triager rules on them like any static candidate.

```bash
RUN=<run id>
python3 skills/mobile-qa/scripts/mobsec_cmd.py mobsfscan --run "$RUN"
python3 skills/mobile-qa/scripts/mobsec_cmd.py jadx --run "$RUN" --apk .deep-qa/runs/$RUN/mobile/app.apk
python3 skills/mobile-qa/scripts/mobsec_cmd.py mobsfscan --run "$RUN" --src .deep-qa/runs/$RUN/mobile/jadx/1/out
python3 skills/mobile-qa/scripts/mobsec_cmd.py mobsf --run "$RUN" --apk .deep-qa/runs/$RUN/mobile/app.apk
python3 skills/mobile-qa/scripts/mobsec_cmd.py mobsf --run "$RUN" --ipa build/Demo.ipa
python3 skills/security-qa/scripts/static_import.py candidates --run "$RUN"
```

## Install first, with the human's yes

`provision.py install --tool <name> --yes` for each of `mobsfscan` and `python-slim` (mobsfscan), `jadx`, `temurin-jdk` and `debian-slim` (jadx),
`mobsf` (MobSF, the pinned image; it runs with 6 GB and 2 CPUs). Nothing is pulled or downloaded by `mobsec_cmd.py`; a missing piece is exit 4
with the install commands named. `static_scan.py plan` lists mobsfscan only for a project that has an `android` or `ios` surface
(`detect.py --write` caches them; without the cache the detector runs); `static_scan.py run` then runs it with the other scanners.

## mobsfscan

`python3 -B -m mobsfscan --sarif -o /out/mobsfscan.sarif --no-fail /src` in the pinned `python-slim` image: `--network none`, a read-only root,
the project (or `--src DIR`) at `/src` read-only, one folder at `/out` read-write, the hash-pinned virtual environment at `/venv` read-only.
mobsfscan finds Semgrep by name, so the container puts `/venv/bin` first on `PATH` and `/venv/lib/python3.12/site-packages` on `PYTHONPATH`: the
pinned Semgrep is the one that runs. The lock's `home` (`/mobsfscan-home`) is its memory home; `SEMGREP_SEND_METRICS=off` and
`SEMGREP_ENABLE_VERSION_CHECK=0` are set. A crash is told from a finding by the missing `mobsfscan.sarif`, not by the exit code.

`--src DIR` is a folder of the project, or, inside the state folder, this run's own `mobile/jadx/<n>/out` and nothing else there (the ledger, the
scope and the other tools' raw output are not for a scanner to read). The SARIF loses every `snippet`, fix and location text and has its messages
masked (`static_scan.scrub_dir`), like any scanner's. A rule that names an OWASP MASTG test (`MASTG-TEST-nnnn` in its tags or help) has it as the
last part of the candidate's signature.

## jadx

`sh -c` over `/jadx/bin/jadx -d /out -r /in/app.apk` in `debian-slim`: `--network none`, the pinned JDK at `/jdk` and jadx at `/jadx` read-only, `JAVA_HOME=/jdk`, an explicit
heap (`JADX_OPTS=-Xmx3g`), the lock's `home` (`/jadx-home`), the APK as a staged copy (`build_app.stage`: not a link, a regular file, at most 1 GiB) mounted read-only,
and one read-write mount, `runs/<run>/mobile/jadx/<n>/out` at `/dest`. jadx does not write there: its tree goes to `/out`, a 2 GiB memory folder private to the container's
user (`tmpfs_limits`), and only when jadx has finished does the script check that the folder did not fill up (under 1 MiB free) and copy the tree to `/dest` (`cp -a`:
a link is copied as a link). The container has 6 GB (3 GiB heap, 2 GiB tree, about 1 GiB for the JVM), under the owner's ceiling of 8 GB and 4 CPUs. A full folder is
exit 97, a failed note `decompiled tree over 2 GiB`, and nothing of the partial tree is kept. The extension must be `.apk`. Afterwards:

- every link below the folder is removed (the link, never what it leads to), and nothing is read or removed unless the folder resolves inside the run;
- every file is scrubbed by value (`secrets_scrub.scrub_tree`: the role and target secret values of six characters or more, `masking.MIN_SECRET_LEN`, so a shorter value is not scrubbed; a binary that holds one is removed);
- the list of the decompiled files, masked and at most 20000 paths, is the evidence: `evidence/security/jadx/tree.txt`. The sources stay in
  `mobile/jadx/<n>/out` for `mobsfscan --src` and for the triager. They are the app's code, scrubbed by value only: treat them as sensitive and
  never copy them into a report. jadx exits 3 when it finished with errors (the demo APK has 13 classes it could not decompile) and still writes the rest; that is a `ran` note (a 1 with files in the tree is read the same way, a 1 without any file is a failed note).

## MobSF

The pinned image runs as `qa-<run>-mobsf` on `qa-<run>_mobsf`: an internal network (no route out) created with the gateway-isolation options
(the host has no address on its bridge either), with the run label and `deep-qa.tool=mobsf`; a read-only root, no capabilities, 6 GB, 2 CPUs, the lock's
`home` (`/mobsf-home`) as a memory folder, `MOBSF_API_ONLY=1`. It publishes no port. The one container that reaches into that network and out to the host is
the publisher `qa-<run>-pub-mobsf` (`publish.start(..., purpose="mobsf")`, on the run's plain `qa-<run>_publish` bridge): `publish.start` inspects every network
it joins and refuses one that is not this run's, internal and gateway-isolated, so a caller cannot skip the check.

- **The API key** is `secrets.token_hex(32)`, made for this one command. It goes into a mode-0600 file outside any `.deep-qa` folder that
  `docker run --env-file` reads (`MOBSF_API_KEY`); the file is deleted when the container has started. It is never on a command line, in the ledger,
  in the evidence or in an output, and the REST header is the only other place it is. For the length of the command the key is one more value of the scrubber
  (`secrets_scrub.hide`), so every writer masks it, and a text from the container is masked whole before it is cut.
- **The calls** are `POST /api/v1/upload` (the staged file, named `app.apk` or `app.ipa`), `scan`, `report_json` and `delete_scan`, to the publisher's loopback
  port, in that order. `ALLOWED_PATHS` is checked on every call: the dynamic, Frida and Corellium endpoints are never called. A MobSF that is not answering yet is
  waited for (5 minutes, a refused or closed connection only); any answer ends the wait. On every refused connection the engine is asked whether the container still runs
  (`docker inspect -f '{{.State.Running}} {{.State.ExitCode}}'`): a container that has exited ends the wait at once with `MobSF exited at start (exit N)` and the masked last lines of its log, so a broken start
  costs seconds and not the five minutes. For that the MobSF container alone is started **without** `docker run --rm` (the engine would delete a container that exited, and its exit code and
  log with it); the wrapper removes it by its labels at the end of the command, as before. An engine that answers "no such object/container" for it (it was removed by someone else) also ends the wait
  at once, as `MobSF exited at start (the container is already gone, so its exit code and log are too)`: that note has no log tail. An engine that cannot answer for any other reason counts as a container that still runs.
- **The memory folders.** The pinned jadx is mounted read-only at `/mobsf-home/.MobSF/tools/jadx/jadx-1.5.6`, inside the memory home `/mobsf-home`. The container runtime creates the mount point's parent
  folders as root, so `/mobsf-home/.MobSF` could belong to root and MobSF (the container's user) could not make `downloads` and its other folders there; MobSF 4.7.1's `get_mobsf_home` swallows that
  failure and returns nothing, and `settings.py` then dies with a `TypeError` seconds after the start. `/mobsf-home/.MobSF` is therefore a memory folder of its own, owned by the container's user
  (`MOBSF_HOME_FOLDER`, beside the migrations folder), with the jadx mount inside it. This cause is **derived from MobSF's source and not yet proven live**: the first live MobSF run after this change
  must confirm it (a MobSF that still exits at start shows the exit code and the masked tail of its log in the failed note, and the cause is then something else).
- **The report** is read at most 64 MiB (the declared size is checked before anything is read, and the reader stops one byte over), as strict UTF-8, nested at
  most 64 levels. It is then reduced to a closed list (`static_scan.reduce_mobsf`): the app's identity, and the findings of `code_analysis`, `android_api`,
  `manifest_analysis`, `network_security`, `certificate_analysis` and iOS `ats_analysis` with a normalised severity (MobSF's `warning` is `medium`, `info` is
  `low`; `good`, `secure` and unknown rows are no finding), at most 5000 findings, 50 files a rule and 20 lines a file. The strings, URLs, e-mail addresses,
  Firebase URLs, permissions text and the secrets MobSF found in the app are dropped: only the number of possible secrets is kept. Every string kept is masked by
  value and by shape on its decoded text (JSON is decoded by the parser, HTML entities are decoded too, up to three layers), then every string once more
  by value, keys included. A string with no secret keeps its own spelling.
- **Cleanup.** On every path, the publisher, the container and the network are removed by their run label before the command ends (SIGTERM and SIGHUP
  unwind too): the order is the publisher, the container, the network. The sandbox's own publisher, the shared `qa-<run>_publish` network (it is `sandbox.py down`'s) and
  every other run's containers are not touched. A failed scan leaves no evidence and a `failed` note with the masked reason and the last lines MobSF printed.

## A build with a test patch

A build made with `build_app.py build-android-debug --cleartext-sandbox` ([building.md](building.md)) allows cleartext HTTP to the loopback hosts of the scope in the copy that was built, and says so in
`runs/<run>/mobile/build.json` as `"test_patches": ["cleartext-loopback"]`. A static scan of that APK finds the exception that the patch made, so `static_import.py candidates` reads the file and, for the
rules the patch itself causes, writes the candidate as **`info`**, never `high`, with a title and text that start `Introduced by the test build (cleartext-loopback):`: MobSF's
`manifest_analysis.has_network_security` (the patch added a network security config) and a `network_security` row about clear text whose scope is a loopback host (the patch's own domain-config). The id and the
signature are unchanged, and the result of `candidates` lists `test_patches`. Everything the patch did not cause keeps its severity: an exported component, a debuggable flag, a pinning row, a base-config or
other-host row about clear text, MobSF's `clear_text_traffic` (it fires on the app's own `usesCleartextTraffic="true"`, which the patch never writes) and every mobsfscan rule (mobsfscan reads the owner's source,
not the patched copy). Triage a marked candidate as the test build's, not as a finding about the app.

The mark is tied to the file that was scanned: `mobsec_cmd.py mobsf` records the sha256 of the APK it scanned in `mobsf.json` (`scanned_sha256`, computed by the tool, not taken from MobSF's report), and the
mark applies only when that equals the `sha256` of `build.json`. A scan of any other APK of the run, the app's own release APK included, reads as before.

## Exit codes and notes

`0` ran, `2` usage (a bad run, a file outside the project or a link, an extension other than `.apk` for `--apk` and `.ipa` for `--ipa`), `4` a tool or image is
missing or the tool failed, `5` bad state or a file that could not be cleaned of a secret, `124` a time limit. Each tool leaves `{"scanner", "status", "exit",
"results", "seconds"}` (`error` when it failed, `skipped` with the reason when it did not run); `results` is the number of findings kept (mobsfscan, MobSF) or
of decompiled files (jadx).

## What this does not hold

- **jadx's tree is capped at 2 GiB, not what it costs in time.** A decompilation bomb fills the memory folder, ends as a failed note and keeps nothing; it can still
  use the container's CPUs and memory until the 30-minute limit.
- **The decompiled sources are scrubbed by value only.** A secret the app itself holds is in them; the evidence (`tree.txt`) holds file names alone.
- **Time and memory of MobSF** are the lock's (6 GB, 2 CPUs) and the runner's (the scan call waits 40 minutes); a scan that outlives them is a failed run, and its
  container is removed.

## What the live run settled (2026-12-12)

The three tools ran on the pinned demo APK (Damn Vulnerable Bank, MIT) and on the generated Expo repository; the recordings are under `tests/fixtures/{mobsfscan,mobsf,jadx}/live/`.

1. **mobsfscan in `python-slim`**: Semgrep's native binary and `python3 -m mobsfscan` work as written (6 results over jadx's tree of the APK, 0 over the Expo repository, about one second). The fallback
   (a host environment under `unshare -n`) was not needed.
2. **MobSF on a read-only root with a memory home**: it did not work as first built. Its entrypoint writes a Django migration for the static analyser into the application's own folder
   (`mobsf/StaticAnalyzer/migrations`, read-only here), so every scan answered 500 `no such table: StaticAnalyzer_recentscansdb`, and it tried to download its own jadx at every start. The fix is
   one more memory folder for that migration and the pinned jadx mounted read-only where MobSF 4.7.1 looks for it (`/mobsf-home/.MobSF/tools/jadx/jadx-1.5.6`). Then it starts in about 25 seconds and
   a scan of the APK takes about 30 seconds in all. The 512 MB home was large enough for the demo APK. `MOBSF_API_ONLY=1` leaves only the REST API.
3. **MobSF with no route out**: the scan completes. MobSF's lookups fail at once (`Temporary failure in name resolution`, `Internet Not Available. Skipping Update check`) and are not needed for the static
   analysis; Docker's embedded resolver on an internal network answers nothing outside, and nothing left the machine. MobSF reads `MOBSF_API_KEY` from its environment (`API Key read from environment
   variable`) and accepts it in the `Authorization` header.
4. **The shapes**: mobsfscan 1.2.0's SARIF carries `masvs/storage-9`, `owasp-mobile/m2` and `external/cwe/...` tags and a `masvs` property in each result (MASVS v1 ids), **no MASTG test id**; the importer
   reads it unchanged. jadx writes `sources/` and `resources/` under the output folder with `-r`.
5. **jadx**: it needs a writable `user.home`, which java takes from the password file (`/root` for uid 0), not from `$HOME`: `JADX_OPTS` now names `-Duser.home=/jadx-home`. It exits **3**, not 1, when
   it finished with errors (13 classes of the demo APK) and still writes the tree; a note counts 0, 1 and 3 as a run with a tree, and no file as a failure. With JDK 17, `debian-slim`, a read-only
   root and a memory home it decompiled the 652 classes in about seven seconds; `df`, `tr`, `cut` and `cp -a` behave as the script uses them.
