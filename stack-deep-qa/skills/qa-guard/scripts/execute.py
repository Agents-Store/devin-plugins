"""Running the wrapped tool: its own process group, the caller's streams, a timeout.

Standard library only. `execute` runs a command without a shell and returns its exit code (GNU
`timeout` conventions) with extra fields for the `action.end` log line; `kill_group` stops the tool
and everything it started. `qa_guard` re-exports `execute` as `_execute`.
"""
from __future__ import annotations

import os
import signal
import subprocess
from typing import Any, Dict, Optional, Sequence, Tuple

KILL_GRACE_S = 3.0


def kill_group(proc: "subprocess.Popen[bytes]") -> None:
    """Stop the tool and everything it started: TERM, a short grace, then KILL."""
    posix = os.name == "posix"
    try:
        if posix:
            os.killpg(proc.pid, signal.SIGTERM)
        else:  # pragma: no cover - Windows
            proc.terminate()
        proc.wait(timeout=KILL_GRACE_S)
    except subprocess.TimeoutExpired:
        pass
    except (ProcessLookupError, PermissionError):
        pass
    try:
        if posix:
            os.killpg(proc.pid, signal.SIGKILL)
        else:  # pragma: no cover - Windows
            proc.kill()
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()


def on_sigterm(signum: int, frame: Any) -> None:
    raise KeyboardInterrupt


def execute(cmd: Sequence[str], timeout: Optional[float], no_stdin: bool = False) -> Tuple[int, Dict[str, Any]]:
    """Run `cmd` without a shell, in its own process group, with the caller's streams; with `no_stdin` its standard input is `/dev/null`, whatever the caller's is.

    Returns the exit code (GNU `timeout` conventions) and extra fields for `action.end`."""
    env = dict(os.environ)
    env["DO_NOT_TRACK"] = "1"
    options: Dict[str, Any] = {"start_new_session": True} if os.name == "posix" else {}
    try:
        proc = subprocess.Popen(list(cmd), env=env, stdin=subprocess.DEVNULL if no_stdin else None, **options)
    except (FileNotFoundError, NotADirectoryError):
        return 127, {"error": "command not found"}
    except PermissionError:
        return 126, {"error": "command not executable"}
    except (OSError, ValueError) as exc:
        return 126, {"error": "cannot execute: %s" % (getattr(exc, "strerror", None) or type(exc).__name__)}
    try:
        previous = signal.signal(signal.SIGTERM, on_sigterm)
    except ValueError:                       # not the main thread
        previous = None
    try:
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_group(proc)
            return 124, {"timed_out": True}
        except KeyboardInterrupt:
            kill_group(proc)
            return 130, {"error": "interrupted"}
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
    return (code if code >= 0 else 128 - code), {}
