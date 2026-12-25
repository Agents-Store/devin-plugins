# Monkey with a seed

`monkey_cmd.py` (`scripts/monkey_cmd.py`) runs Android's Monkey on the app's package of the run's device with a seed, turns what it printed and what the device log shows into
`MOB-` finding candidates, and prints the commands that repeat a candidate by its seed. The same seed gives the same event sequence and not the same timing, so a replay that
does not crash is "not reproduced", never "fixed".

```bash
RUN=<run id>
python3 skills/mobile-qa/scripts/device.py reset --run "$RUN"
python3 skills/mobile-qa/scripts/monkey_cmd.py run --run "$RUN" --seed 1234 --count 500
python3 skills/mobile-qa/scripts/monkey_cmd.py run --run "$RUN" --seed 1234 --count 500 --throttle 800 --dry-run
python3 skills/mobile-qa/scripts/monkey_cmd.py replay --run "$RUN" --candidate MOB-0a1b2c3d --attempts 3
```

Reset the app first (`device.py reset`): a replay starts from a clean state, so a run that starts from another one may not repeat.

## The command

`run` is `adb -s <serial> shell monkey -p <package> -s <seed> --throttle <ms> -v -v --pct-syskeys 0 --pct-appswitch 5 --ignore-security-exceptions
--monitor-native-crashes <count>`, through `qa_guard.py run --target app:<package> --surface android --class active-scan` (`adbtool.guarded`). The class is the guard's own:
`tools.adb_class` reads `monkey` anywhere in an adb command as `active-scan`, so the scope's app target must list `active-scan` (the draft scope for an Android app does; without
it the guard refuses with `class-not-allowed`, exit 125).

- `-p` is always there. Monkey without it may start any package of the device, so a command for a name that is not a package is refused, and there is no option that names another one.
- `--seed` is a whole number from 0 to 2^63 - 1. `--count` is from 1 to 5000 (`MAX_MONKEY_EVENTS`).
- `--throttle` is at least `max(200, ceil(1000 / rps))` milliseconds, where `rps` is the declared rate of the scope's app target (2 requests a second in the draft scope: 500 ms). Left
  out, it is that value; a smaller one is exit 2. A run that would take more than four hours is exit 2.
- The timeout is `count x throttle x 1.5 / 1000 + 60` seconds.
- None of Monkey's other switches exist (`--ignore-crashes`, `--pct-*`, a second package): the run stops at the first crash or hang, which is the finding.

## The device log

The device log is never cleared: `logcat -c` changes the state of the device. Before the run, `run` reads the device clock through the guard at class `observe`: the time of the newest
line of `adb logcat -d -v threadtime -t 20` (`date` is not an observe command). After the run it dumps only the lines since then, `adb logcat -d -v threadtime -T '<that time>'`,
at class `observe`, cuts the dump to its last 4 MiB and masks it. A dump that fails is a warning on stderr, `logcat: false` and `hint: logcat-missing` in the summary and the note (the run is still
`ran`, but a native crash, which only the log shows, may be missing). A clock that cannot be read is exit 4 and Monkey does not run (the log could not be bounded).

## Results

`run` writes `runs/<run>/mobile/monkey/<n>/` (mode 0700): `logcat.txt` (masked), `monkey.json` (the seed, the count, the throttle and the command that ran), `run.log` (Monkey's output,
masked) and a ledger note of the scanner `monkey`; and `candidates/mobile-monkey-<n>.json` (`{candidates, skipped, files, over_limit, other, failure}`; `--out FILE` names
another file inside the run's `candidates/` or `verify/`). An id that another `candidates/mobile-*.json` already lists is left out of the new file.

| Oracle | Level | From |
|---|---|---|
| `crash` | 1 | `// CRASH: <process> (pid N)` in Monkey's output, or a `FATAL EXCEPTION` of the app's own process in the log |
| `anr` | 1 | `// NOT RESPONDING: <process> (pid N)` with its `ANR in` and `Reason:` lines |
| `native-crash` | 1 | a `Fatal signal N (SIGNAME)` of the app's own process in the log (Monkey's `** New native crash detected.` only points at it) |

- **The app's own process only.** The process is the package or one of its own processes (`package:name`). `// CRASH: com.android.systemui` is listed under `other` and is never a candidate; so
  is a native crash that the log does not name as the app's.
- **A failed run is not a result.** `adb` going offline, Monkey's `** System appears to have crashed` with no crash, hang or native crash of the app's own, and an output with no `Events
  injected:` line are `failure` (`adb-offline`, `system-crash`, `incomplete`): the ledger note is `failed` with the reason, and there is no candidate. A crash of the app's own that
  Monkey reports before that same line (it prints it whenever it stops early: UNVERIFIED) is a candidate, and the replays decide.
- **The signature** is the exception class plus the first frame inside the app's package, `java.lang.NullPointerException @ com.example.shop.cart.CartViewModel.total`; an ANR
  is `anr @ <component>: <kind of reason>`; a native crash is `SIGSEGV @ <library>!<symbol>`. No address, process id, line number or message is in it, so the same crash in two runs is one id
  (`MOB-` and 8 hex digits of the sha256 of `android|app|oracle|signature`). The screen is `app`.
- **A flood of forged log lines is bounded, and never crowds out the real crash.** The device log is read whole (its last 4 MiB), newest first, behind a cheap prefix test, and the real
  crash, which Monkey stops at, is the last in the dump. Only the building of text is capped: at most 50 distinct signatures of `Fatal signal` lines and 50 of `FATAL EXCEPTION`
  blocks get a hit (distinct ones are counted up to 20,000, so the count is a lower bound), the same signature is one hit however often it is logged, and what was left out is
  `truncated: N` in the summary and the ledger note, a warning on stderr and the hint `candidates-truncated` (a `monkey-still-running` hint takes the `hint` key, `truncated` stays its
  own field). A truncated run is a reason to read the log by hand. The native signature looks at the 400 log lines after the signal (up to the next `Fatal signal` line) for the tombstone of the same pid, `pid: N, ... >>> <package> <<<`, and the 40 lines from there for the first frame
  in the app's own files.
- **Evidence** is `evidence/android/<sig16>.json`: the oracle, the signature, a masked excerpt of at most 2 KB, the adb command that ran and `monkey` (the seed, the count and the
  throttle). The excerpt has no control or bidi character.
- **Hostile text.** Monkey's output and the log carry exception messages that the app controls. Both are read bounded (the last 4 MiB of each), masked before anything is written,
  and reach a field of a finding only as an identifier through `findings.normalize`; the message itself stays out of the title, the signature and `actual`. A message with a line
  break can still forge a marker line of Monkey's own, so a candidate is a hypothesis until the replays agree.

## Replay

`replay` prints one JSON document, `{"steps": [{"step": "reset", "argv": [...]}, {"step": "run", "argv": [...]}], "attempts", "needs", "signature", "note"}`. `steps` are in the order to
run them: `device.py reset` (to the `clean` snapshot when the device has one, else `pm clear`) and then `monkey_cmd.py run` with the candidate's own seed, count and throttle,
writing to `verify/monkey-replay-<id>.json`. There is no top-level `argv`, so a reader that expects one fails instead of skipping the reset. `replay` runs neither step, and the
arguments cannot change them: the three numbers are read from the candidate's evidence file (a bounded read of a plain file, checked against the candidate's id and against the
scope's current rate), never from an argument. A candidate that Monkey did not make, or whose evidence is missing or changed, is exit 2 and prints nothing.

The verifier runs the steps `--attempts` times (2 or 3; 3 by default) and counts itself. For every attempt it takes the signature of the candidate that carries the original's id in
`verify/monkey-replay-<id>.json` (None for an attempt with none), and the candidate stands when `monkey_cmd.verdict(signatures)` is true: at least 2 of 3 attempts show the same
signature. No crash in the replays means "not reproduced" and the candidate stays at the confidence it has; the event sequence repeats, the timing does not, and a crash that needs a
slow device or a lucky moment may not come back. The steps are executed without a shell, in order, from the project root, stopping at the first one that fails:

```bash
python3 skills/mobile-qa/scripts/monkey_cmd.py replay --run "$RUN" --candidate "$ID" | python3 -c 'import json, subprocess, sys; [sys.exit(r) for r in (subprocess.run(s["argv"], cwd=sys.argv[1]).returncode for s in json.load(sys.stdin)["steps"]) if r]' "$ROOT"
```

The pipe hides the exit code of `replay` itself: a replay that refuses prints nothing and the executor then fails on the empty input. Read that failure as a refused replay, run
`replay` alone and read its message. An attempt counts only when its `verify/monkey-replay-<id>.json` exists (`run` removes the file of the attempt before it, so a run that stopped early
leaves none); a missing file is a blocked replay, never a pass.

## A Monkey that is still running

A run that ended with an exit code other than 0 (the timeout of the guard, a crash, a refusal), or that was cut short by an exception (an interrupt, a signal, an `OSError`), may leave Monkey running on the device, where it would go on injecting events into the next
run. `run` then stops it: `adb shell pidof com.android.commands.monkey` names the pid, `adb shell kill <that pid>` stops exactly it, and a second `pidof` checks that it is gone. Both
commands go through `adbtool.guarded`; the guard's table classes them `mutate` (not `observe`: `pidof` is not on its read-only list), and the scope's app target lists `mutate`. An empty answer
means "no Monkey" only when `pidof` exited 0 or 1 with nothing on stderr and `adb get-state` (class `observe`) still says `device`; an adb client that failed exits 1 with nothing on stdout
too, so anything else is "could not be told", before the kill and after it. It never kills by a name pattern, and when `pidof` names several processes or an answer that is not a list of
process ids, nothing is killed. The run and this stop are one protected block: an interrupt, a signal or an `OSError` in either (also in the stop that follows a timeout) calls the stop again, best effort, writes a `failed` note (`the run was cut short (KeyboardInterrupt)`) and raises the exception
again. There is a window between `pidof` and `kill` (two adb round trips, tens to hundreds of milliseconds): if Monkey exits in it and the number is reused by another process of the device, the
kill hits that one. The emulator is disposable and the numbers are handed out in order, so a reuse inside the window is very unlikely; there is no stronger form, because the guard's table allows no kill by name and a pid cannot be pinned. A Monkey that is still there afterwards, or whose state could not be told, makes the
ledger note `failed`, with the hint code `monkey-still-running` and the reason in `monkey_stop`, and `run` says so on stderr: stop it on the device by hand or restart the emulator.

## What the live run settled (2026-12-12) and what it left open

Monkey ran on the API 35 emulator of the leased machine against the demo app (`-p com.app.damnvulnerablebank -s 1234 --throttle 200 -v -v ... 60`); the recording is `tests/fixtures/monkey/live/run-output.txt`.

- **The same seed gives the same events**: two runs from a reset app printed the same `:Sending ...` lines and the same `Events injected: 60`, and ended with `// Monkey finished`, exit 0 (the wording of the
  clean end is the recorded one). The run printed no crash, no ANR and no `System appears to have crashed`: the demo app did not crash under 60 events, so Monkey's own report lines (`// CRASH:`,
  `// Short Msg:`, `// NOT RESPONDING:`, `** New native crash detected.`), their exit codes and how often a crash repeats **stay as documented and unverified**: they need an app that crashes under Monkey.
- **The device log of a crash made on purpose** (`am crash`, `kill -SEGV` as root, a process stopped with `kill -STOP` and sent input; recordings `fixtures/android/live/logcat-{java-crash,native-crash,anr}.txt`):
  `am crash` gives `FATAL EXCEPTION: main` and `Process: <package>, PID: n` with `android.app.RemoteServiceException$CrashedByAdbException`, and the reader makes a `crash` candidate from it. `kill -SEGV` gives `Fatal signal 11
  (SIGSEGV), code 0 (SI_USER ...) in tid n (<name cut to 15 characters>), pid n (<name>)`; the process name there is cut (`nvulnerablebank`), the tombstone's `>>> <package> <<<` line names it, and **that line was
  34 to 42 log lines after the signal line** on this emulator (42, 34 and 35 in the second, third and fourth session; the recording kept is the fourth session's, 35) (one `crash_dump64: failed to get the guest state header` per thread), not within the 11 that the reader looked at, so the first live read found no candidate. The reader now
  looks 400 entries on, stopping at the next `Fatal signal` line, and only a tombstone whose `pid: N` is the pid of the signal line counts (a foreign process's crash cannot borrow the app's `>>> package <<<`
  line), and makes a `native-crash` candidate. A stopped process that is sent input gives `ANR in <package> (<package>/.MainActivity)` and `Reason: Input
  dispatching timed out` after about five seconds in the device log; **the reader makes no candidate from that**, because the ANR oracle is Monkey's `// NOT RESPONDING:` block (a log-only ANR is a possible later oracle).
- **The device log since the run began** was taken (`logcat: true` in the note): `adb logcat -d -v threadtime -T '<MM-DD HH:MM:SS.mmm>'` was accepted on API 35 with the time read from the newest line of
  `-t 20`. API 34 was not tried. The two streams of `adb shell monkey` came back as one text in the recorded order, with the wrapper's own `bash arg:` echo lines first (the importer ignores lines it does
  not know).
- `pidof` / `kill` of a Monkey that outlives its run were not exercised (no run ended with a non-zero code); they stay unverified.
