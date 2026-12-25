"""What every command wrapper around a pinned tool needs, in one place: the exit-code exception, the run and scope lookups,
a file argument that stays inside the project, the one tool-run folder numbering, and the `main` skeleton.

`api_cmd.py`, `zap_cmd.py`, `nuclei_cmd.py` and `dast_cmd.py` use it. Exit codes: 0 ok, 2 usage,
3 ask, 4 deny or unavailable, 5 bad state, 124 timeout, 125-127 as the guard reports them.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import os
import re
import signal
from pathlib import Path
from typing import Callable, Iterator, List, Mapping, Optional, Sequence, Tuple, Type
from urllib.parse import urlsplit

import common
from common import LockError, load_lock, paths
from masking import plain_text
import qa_guard
import secrets_scrub

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)
_PATH_CHARS_RE = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*", re.ASCII)
_QUERY_CHARS_RE = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=:@%/?-]*", re.ASCII)
_HOST_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", re.ASCII)
_CONTAINER_PATH_RE = re.compile(r"/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*", re.ASCII)


class Stop(Exception):
    """A command that cannot go on: carries the exit code."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def warn(text: str) -> None:
    sys.stderr.write("%s\n" % text)


def lock_or_stop() -> dict:
    """The tools lock (`common.load_lock`); Stop 5 when it is damaged. The one place a wrapper turns a lock error into an exit."""
    try:
        return load_lock()
    except LockError as exc:
        raise Stop(5, "tools.lock.json: %s" % exc)


def ledger_note(root: Path, run_id: str, detail: Mapping[str, object], *, surface: str) -> None:
    """`common.note`, with a note the guard could not write turned into the Stop a command ends with (its own code, 5)."""
    try:
        common.note(root, run_id, detail, surface=surface)
    except common.LedgerNoteError as exc:
        raise Stop(exc.code, exc.message)


def need_run(root: Path, run_id: str) -> Path:
    """The run folder; Stop 2 for an id that is not a run id or a run that does not exist."""
    try:
        folder = paths.run_dir(root, run_id)
    except ValueError:
        raise Stop(2, "invalid run id")
    if not folder.is_dir():
        raise Stop(2, "no such run: start one with state.py new-run")
    return folder


def flow_arg(value: Optional[str]) -> Optional[str]:
    """The `--flow` of a wrapper: None when absent, else the flow name; Stop 2 for a name the guard would not accept."""
    if value is None:
        return None
    if not isinstance(value, str) or paths.FLOW_RE.fullmatch(value) is None:
        raise Stop(2, "invalid flow: lower-case letters, digits, dots, dashes and underscores, as `qa_guard.py approve grant --flow` takes")
    return value


def need_scope(root: Path):
    """The project's parsed scope; Stop with the guard's own code when it is missing or invalid."""
    try:
        return qa_guard.need_scope(root)
    except qa_guard.Exit as exc:
        raise Stop(exc.code, exc.message or "scope.yml is not usable")


def file_arg(root: Path, value: str, what: str, limit: int) -> Path:
    """The regular file that the command-line option `what` names, resolved (links followed), at most `limit` bytes.

    Stop 2, always a usage error: the file does not exist or is not a regular file; it is larger than `limit`; or it lies
    **outside the project** `root` once its links are followed. A file outside the project is refused because the wrapper mounts
    or reads it for a container: an argument must not be able to hand a tool a file of this host's other folders."""
    base = Path(root).resolve()
    path = (base / value).resolve()
    if not path.is_file():
        raise Stop(2, "%s is not a file: %s" % (what, plain_text(value, 80)))
    try:
        path.relative_to(base)
    except ValueError:
        raise Stop(2, "%s is outside the project: %s (keep the file inside the project folder; a link that leads out does not count)"
                   % (what, plain_text(value, 80)))
    if path.stat().st_size > limit:
        raise Stop(2, "%s is larger than %d bytes" % (what, limit))
    return path


def split_url(url: object, what: str, query: bool = False) -> Tuple[str, str, Optional[int], str]:
    """`(scheme, host, port, path)` of a plain http(s) URL; ValueError otherwise (the callers turn it into a usage error).

    Refused: user-info, a fragment, a space or control character, a quote or backslash, a host that is not a name or an IPv4
    address, a path or query with a character that a plan, a list or a command line could not carry as written. The query is
    refused too unless `query` is set, and then it is kept, as written, at the end of `path` (a URL list of an app model has
    them: they are what a fuzzer attacks). The host is lower case, the port is None when it is the scheme's default, the path
    starts with `/`."""
    if not isinstance(url, str) or not url or len(url) > 2000 or any(ord(c) < 33 or ord(c) > 126 for c in url) or "\"" in url \
            or "\\" in url:
        raise ValueError("%s is an http(s) URL of plain characters" % what)
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ValueError("%s is not a URL" % what) from None
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not host or parts.username is not None or parts.password is not None \
            or (parts.query and not query) or parts.fragment or (not query and "?" in url) or "#" in url \
            or "@" in parts.netloc or _HOST_RE.fullmatch(host) is None:
        raise ValueError("%s is an http(s) URL with a host name or IPv4 address, and no user-info%s or fragment"
                         % (what, "" if query else ", query"))
    path = parts.path or "/"
    if _PATH_CHARS_RE.fullmatch(path) is None or _QUERY_CHARS_RE.fullmatch(parts.query) is None:
        raise ValueError("%s has a path with characters a plan cannot carry" % what)
    default = 443 if parts.scheme == "https" else 80
    return parts.scheme, host.lower(), None if port in (None, default) else port, path + ("?" + parts.query if parts.query else "")


def origin_of(url: str, what: str, query: bool = False) -> Tuple[str, str, int]:
    """`(scheme, host, port)` of a URL, the port always set (80 or 443 for the default one)."""
    scheme, host, port, _path = split_url(url, what, query)
    return scheme, host, port or (443 if scheme == "https" else 80)


def show_url(scheme: str, host: str, port: Optional[int], path: str) -> str:
    return "%s://%s%s%s" % (scheme, host, ":%d" % port if port else "", path)


def same_origin(url: str, target: str, what: str, query: bool = False) -> str:
    """`url` normalised, when it is on the origin of `target`; ValueError otherwise."""
    if origin_of(url, what, query) != origin_of(target, "the target"):
        raise ValueError("%s must be on the target's own origin: the guard allows that origin and no other" % what)
    return show_url(*split_url(url, what, query))


def proxy_parts(proxy: str) -> Tuple[str, int]:
    """`(host, port)` of an egress proxy `http://host:port`; ValueError for anything else (a path, user-info, a query)."""
    try:
        parts = urlsplit(proxy)
        port = parts.port
    except ValueError:
        raise ValueError("the proxy is http://host:port") from None
    if parts.scheme != "http" or not parts.hostname or port is None or parts.username is not None or parts.path not in ("", "/") \
            or parts.query or parts.fragment or _HOST_RE.fullmatch(parts.hostname) is None:
        raise ValueError("the proxy is http://host:port")
    return parts.hostname, port


def container_path(path: object, what: str) -> str:
    """`path` as a plain absolute path inside a container (letters, digits, `.`, `_`, `-` and `/`, no `..`); ValueError otherwise."""
    text = str(path)
    if _CONTAINER_PATH_RE.fullmatch(text) is None or ".." in text.split("/"):
        raise ValueError("%s is a plain absolute container path" % what)
    return text


def container_name(path: Path, what: str) -> str:
    """The file name a container path can carry; Stop 2 otherwise."""
    if _NAME_RE.fullmatch(path.name) is None:
        raise Stop(2, "%s has a name the container cannot take: rename %s" % (what, plain_text(path.name, 60)))
    return path.name


@contextlib.contextmanager
def unwind_on_signals() -> Iterator[None]:
    """Turn SIGTERM and SIGHUP into `SystemExit(128 + signal)` for the duration of the block, so that a command that is told to
    stop unwinds like one that raised: its `with` blocks and `finally` clauses run, which removes the private file that holds
    a credential and the container and proxy of the run. Python's default for these signals ends the process at once and skips
    all of them; only SIGKILL cannot be handled. The caller's handlers come back afterwards. Outside the main thread a handler
    cannot be installed, and the block runs as it is."""
    previous = {}
    unwinding = []

    def raise_exit(received, frame):
        if unwinding:                        # a second signal while the first one unwinds: the cleanup finishes first
            return
        unwinding.append(received)
        raise SystemExit(128 + int(received))

    try:
        for number in (signal.SIGTERM, signal.SIGHUP):
            previous[number] = signal.signal(number, raise_exit)
    except ValueError:                       # not the main thread
        pass
    try:
        yield
    finally:
        for number, handler in previous.items():
            # `signal.signal` returns None for a handler that was installed from C: that one comes back as the default
            signal.signal(number, signal.SIG_DFL if handler is None else handler)


def run_main(build_parser: Callable[[], argparse.ArgumentParser], argv: Optional[Sequence[str]],
             extra_exits: Optional[Mapping[Type[Exception], int]] = None) -> int:
    """The `main` of a command wrapper: parse, resolve `--root`, check the state folder, run `args.func(args, root, environ)`
    inside `secrets_scrub.active(root)` and `unwind_on_signals` and turn the failures into exit codes (`Stop` its own, a state-folder problem 5, a
    ValueError 2, an OSError 5, and `extra_exits` for the wrapper's own exceptions)."""
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root or ".").resolve()
    try:
        if not root.is_dir():
            raise Stop(2, "--root is not a directory")
        paths.check_state_dir(root)
        with unwind_on_signals(), secrets_scrub.active(root):
            return int(args.func(args, root, os.environ))
    except Stop as exc:
        warn(exc.message)
        return exc.code
    except paths.StateDirError as exc:
        warn(str(exc))
        return 5
    except ValueError as exc:
        warn(str(exc))
        return 2
    except OSError as exc:
        warn("cannot read or write state: %s" % type(exc).__name__)
        return 5
    except Exception as exc:  # the wrapper's own refusals
        for kind, code in (extra_exits or {}).items():
            if isinstance(exc, kind):
                warn(str(exc))
                return code
        raise


def out_dir(base: Path, create: bool) -> Tuple[int, Path]:
    """The next numbered folder `base/<n>/`; created (with `base`) only when `create` is set."""
    taken = [int(p.name) for p in base.iterdir() if p.name.isdigit()] if base.is_dir() else []
    n = max(taken, default=0) + 1
    if create:
        os.makedirs(str(base), mode=0o755, exist_ok=True)
        while True:
            try:
                os.mkdir(str(base / str(n)), 0o755)
                break
            except FileExistsError:
                n += 1
    return n, base / str(n)


def drop_wrapper_folder(folder: Path, allowed: Sequence[str]) -> None:
    """Remove `folder` when everything in it is a name of `allowed`: what a wrapper that wrote its own files into the numbered folder (its
    `invocation.json`, a config, a copy of the spec) does when the run is refused before the tool started, so that a refusal leaves no
    folder behind. An allowed name is a plain file, or a folder that holds only plain files (the Hurl inputs). A folder with any other
    entry, a link, or a folder inside an allowed one is left exactly as it is; nothing outside `folder` is touched, and nothing is
    removed from it unless all of it can go."""
    folder = Path(folder)
    try:
        entries = [(entry.name, entry.is_symlink(), entry.is_dir(follow_symlinks=False)) for entry in os.scandir(str(folder))]
    except OSError:
        return
    doomed: List[Path] = []
    for name, is_link, is_folder in entries:
        if name not in allowed or is_link:
            return
        if is_folder:
            try:
                inner = [(e.name, e.is_symlink() or not e.is_file(follow_symlinks=False)) for e in os.scandir(str(folder / name))]
            except OSError:
                return
            if any(bad for _name, bad in inner):
                return
            doomed.extend(folder / name / inner_name for inner_name, _bad in inner)
        doomed.append(folder / name)
    try:
        for path in doomed:
            if path.is_dir() and not path.is_symlink():
                os.rmdir(str(path))
            else:
                os.unlink(str(path))
        os.rmdir(str(folder))
    except OSError:
        pass


def drop_empty_folder(folder: Path) -> None:
    """Remove `folder` when it is empty and leave it alone otherwise: what a wrapper does with the numbered folder it created when its run was
    refused before anything was written into it (the scanner lock of the run was held), so that a refusal leaves no new folder behind. Never
    removes a folder with files in it, and never anything but the one folder."""
    try:
        os.rmdir(str(folder))
    except OSError:
        pass
