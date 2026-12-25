"""Every adb command line of the device wrapper: always `adb -s <serial> ...`, and, for what touches the app, the guard's `run`.

`adb_argv` names the serial of `runs/<run>/device.json` first and takes no option of its own, so a command cannot name another
device, another server (`-H`, `-L`) or no device at all. `guarded` wraps the same argv in `qa_guard.py run --target app:<package>
--surface android --class <class>`; the class is the one the guard's own table gives (`tools.required_class`: `observe` for a read
only form, `mutate` for everything else it does not know, `active-scan` for Monkey), so the wrapper and the gate always agree.
Starting the emulator, the tunnels and `adb reverse` are the run's infrastructure and are not wrapped (`device.py`).
"""
from __future__ import annotations

import json
import sys

sys.dont_write_bytecode = True

from pathlib import Path
from typing import List, Sequence

import common
import tools
from devstate import Device, check_serial

ADB = "adb"


def adb_argv(dev: Device, *args: str) -> List[str]:
    """`adb -s <serial> ARGS`; ValueError for a serial that is not `emulator-<n>`, no argument, or an argument list that starts with an option."""
    check_serial(dev.serial)
    words = [str(a) for a in args]
    if not words or words[0].startswith("-"):
        raise ValueError("adb takes a command after the serial, never an option of its own")
    return [ADB, "-s", dev.serial] + words


def required_class(argv: Sequence[str]) -> str:
    found = tools.required_class(list(argv))
    return found if found is not None else "mutate"


def guarded(root: Path, run_id: str, dev: Device, args: Sequence[str], *, timeout: float) -> List[str]:
    """The guard's command line for one adb command on the run's device, at the class the command needs."""
    argv = adb_argv(dev, *args)
    return common.guarded(Path(root), "app:" + dev.app, required_class(argv), run_id, "android", timeout, argv)


REASON_KEYS = ("tool", "required_class", "argument", "argument_detail", "detail")       # what the guard's refusal says besides its reason, in the order it is shown
REASON_LIMIT = 280


def guard_reason(code: int, text: str) -> str:
    """What the guard said when it ended a wrapped command with one of its own exit codes (`common.GUARD_CODES`: 124 to 127), for the wrapper's `err`: the reason and detail of its JSON answer
    (`class-too-low: tool=maestro; required_class=mutate; detail=...`, read from the last line of `text` that holds one: the guard writes it to standard error, which the step's log shares), else the
    last lines of `text`. Empty for any other code. The caller masks it (`scanrun.finish` does) and nothing here is a secret value the guard did not already mask."""
    if code not in common.GUARD_CODES:
        return ""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            answer = json.loads(line)
        except ValueError:
            continue
        if isinstance(answer, dict) and isinstance(answer.get("reason"), str):
            parts = ["%s=%s" % (key, answer[key]) for key in REASON_KEYS if isinstance(answer.get(key), (str, int)) and str(answer[key]).strip()]
            return (answer["reason"] + (": " + "; ".join(parts) if parts else ""))[:REASON_LIMIT]
    return " ".join(text.split())[-REASON_LIMIT:]
