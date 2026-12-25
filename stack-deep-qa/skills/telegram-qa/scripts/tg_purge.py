"""The evidence policy of the Telegram test layer: message text is purged after the report.

    tg_purge.py purge --run R [--keep EVIDENCE ...] [--dry-run]

What a test account sends and what a bot answers is Telegram text. It stays in the run folder only as long as the run needs it, and after the report it goes (the owner allowed an LLM to read the test bot's
replies under Telegram's content-licensing terms on that one condition: `references/tos.md`). `purge` removes

- `runs/<run>/telegram/user/transcript.jsonl`, every `user/ops/<n>/result.json` and anything left in `user/io/` (the driver's own answer and arguments);
- the message text of every `evidence/telegram/*.json` whose evidence came from a transcript (`source.kind` is `transcript`), unless that file is the evidence of a CONFIRMED finding: its `transcript` and
  `excerpt` are taken out and `purged: true` is set (the file stays, so a finding that points at it still has its evidence file).

The evidence of the run's confirmed findings (`findings.is_confirmed`, read from `findings.jsonl`) stays whole, and `--keep` names further evidence files (`evidence/telegram/<name>.json`) that stay: it adds to that set and never replaces it. Every folder is opened by descriptor from the run folder with `O_NOFOLLOW`: a link on the way is refused and named (exit 5), and a folder that cannot be listed is a failure, never an empty one. The recorded
Bot API calls of the relay (`recorded.jsonl`), the seam, HTTP, rule and Mini App results hold the project's own text, not Telegram's: they are not touched. This is no importer: it deletes and rewrites files
(an importer never does). A removal that fails makes exit 5 and names the file, and the run is not reported purged. Exit codes: 0 purged, 2 usage, 5 a removal failed or the state is bad.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import re
import stat
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import loads_bounded, write_json_atomic  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
import findings  # noqa: E402
from masking import plain_text  # noqa: E402

SURFACE = "telegram"
EVIDENCE_SCHEMA = "deep-qa/tg-evidence@1"
EVIDENCE_NAME_RE = re.compile(r"evidence/telegram/[A-Za-z0-9._-]+\.json", re.ASCII)
TEXT_KEYS = ("transcript", "excerpt")          # what an evidence file of a transcript holds that is Telegram's text
MAX_EVIDENCE_BYTES = 4 * 1024 * 1024
MAX_FILES = 20000


class PurgeError(Exception):
    """A removal, a rewrite or a listing failed: `.failures` names the files and folders (never their content)."""

    def __init__(self, failures: Sequence[str]) -> None:
        super().__init__("; ".join(failures))
        self.failures = list(failures)


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _open_run(run_dir: Path) -> int:
    """A descriptor of the run folder itself, opened with `O_NOFOLLOW` at every component of its absolute path (`provision._open_dir_nofollow`, as `tg_relay` opens it)."""
    import provision
    return provision._open_dir_nofollow(os.path.abspath(str(run_dir)))


def _open_chain(run_fd: int, parts: Sequence[str], failures: List[str], base: str = "") -> Optional[int]:
    """The folder `parts` below the run folder, opened part by part from `run_fd` with `O_NOFOLLOW`. None when a part is not there (nothing to purge) and when a part is a link or not a folder (the
    folder is named in `failures`, and nothing below it is touched: a link is never followed to a file outside the run). The caller closes the descriptor."""
    fd = os.dup(run_fd)
    walked = []
    for part in parts:
        walked.append(part)
        try:
            nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
        except FileNotFoundError:
            os.close(fd)
            return None
        except OSError:
            os.close(fd)
            failures.append(base + "/".join(walked) + " (a link or not a folder)")
            return None
        os.close(fd)
        fd = nxt
    return fd


def _names(fd: int, rel: str, failures: List[str]) -> List[str]:
    """The names in an open folder, sorted. An unreadable folder, or one with more than `MAX_FILES` entries, is a failure that names it (never an empty list that would read as purged)."""
    try:
        with os.scandir(fd) as entries:
            names = [entry.name for entry in entries]
    except OSError:
        failures.append(rel + " (cannot be listed)")
        return []
    if len(names) > MAX_FILES:
        failures.append("%s (more than %d entries)" % (rel, MAX_FILES))
        return []
    return sorted(names)


def _remove(fd: int, name: str, rel: str, failures: List[str]) -> int:
    """Unlink `name` in the folder `fd` when it is a regular file or a link (a link is removed as a link, never followed); 1 when it was removed, 0 when it was not there, a failure otherwise."""
    try:
        info = os.lstat(name, dir_fd=fd)
    except FileNotFoundError:
        return 0
    except OSError:
        failures.append(rel)
        return 0
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
        failures.append(rel)
        return 0
    try:
        os.unlink(name, dir_fd=fd)
    except OSError:
        failures.append(rel)
        return 0
    return 1


def confirmed_evidence(run_dir: Path) -> Set[str]:
    """The evidence files of the confirmed findings of the run (`findings.is_confirmed`): `evidence/telegram/...` names only."""
    kept: Set[str] = set()
    try:
        rows = findings.load(run_dir)
    except (OSError, ValueError, findings.FindingError):
        raise PurgeError(["findings.jsonl cannot be read: the evidence of the confirmed findings cannot be told, nothing is purged"])
    for row in rows:
        if isinstance(row, dict) and findings.is_confirmed(row):
            kept |= {e for e in (row.get("evidence") or []) if isinstance(e, str) and EVIDENCE_NAME_RE.fullmatch(e)}
    return kept


class NotPurged(ValueError):
    """An evidence file whose text could not be judged, so it was neither stripped nor cleared: larger than `MAX_EVIDENCE_BYTES`, or not valid JSON. `str()` is the reason."""


def strip_evidence(fd: int, name: str) -> int:
    """Take the message text out of one evidence file (`name` in the open folder `fd`) that came from a transcript: 1 when it was rewritten, 0 when it holds none (another source, already purged, another
    schema, no plain file). NotPurged for a file that is larger than 4 MiB or is not valid JSON: such a file may hold message text that was not taken out, so it is a failure the caller names, never a quiet 0.
    The file is opened with `O_NOFOLLOW` and rewritten through a temporary file in the same folder and a rename, by descriptor."""
    try:
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return 0
    try:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode):
            return 0
        if info.st_size > MAX_EVIDENCE_BYTES:
            raise NotPurged("larger than %d MiB" % (MAX_EVIDENCE_BYTES // (1024 * 1024)))
        data = os.read(handle, MAX_EVIDENCE_BYTES + 1)
    finally:
        os.close(handle)
    if len(data) > MAX_EVIDENCE_BYTES:
        raise NotPurged("larger than %d MiB" % (MAX_EVIDENCE_BYTES // (1024 * 1024)))
    try:
        document = loads_bounded(data.decode("utf-8"), 32)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise NotPurged("not valid JSON") from None
    if not isinstance(document, dict) or document.get("schema") != EVIDENCE_SCHEMA:
        return 0
    source = document.get("source")
    if not (isinstance(source, dict) and source.get("kind") == "transcript") or not any(k in document for k in TEXT_KEYS):
        return 0
    for key in TEXT_KEYS:
        document.pop(key, None)
    document["purged"] = True
    temporary = ".%s.%d.tmp" % (name, os.getpid())
    out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
    try:
        try:
            view = memoryview((json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8"))
            while view:
                view = view[os.write(out, view):]
            os.fsync(out)
        finally:
            os.close(out)
        os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=fd)
        except OSError:
            pass
        raise
    return 1


def purge_transcripts(run_dir: Path, keep: Set[str]) -> int:
    """Remove the message text of a run (see the module text) except the evidence files named in `keep`; the number of files removed or rewritten. Every folder is opened by descriptor from the run folder
    with `O_NOFOLLOW`: a link anywhere on the way is refused (named, nothing below it touched), and every file is unlinked or rewritten relative to its folder's descriptor. A folder that is not there is
    nothing to purge; one that cannot be listed, or that holds more than `MAX_FILES` entries, is a failure. PurgeError when anything failed: the rest is still done, so the failures are all named at once."""
    run_dir = Path(run_dir)
    failures: List[str] = []
    count = 0
    try:
        run_fd = _open_run(run_dir)
    except (OSError, ValueError):
        raise PurgeError(["the run folder cannot be opened"])
    try:
        user = _open_chain(run_fd, (SURFACE, "user"), failures)
        if user is not None:
            try:
                count += _remove(user, "transcript.jsonl", "telegram/user/transcript.jsonl", failures)
                ops = _open_chain(user, ("ops",), failures, "telegram/user/")
                if ops is not None:
                    try:
                        for entry in _names(ops, "telegram/user/ops", failures):
                            folder = _open_chain(ops, (entry,), failures, "telegram/user/ops/")
                            if folder is not None:
                                try:
                                    count += _remove(folder, "result.json", "telegram/user/ops/%s/result.json" % entry, failures)
                                finally:
                                    os.close(folder)
                    finally:
                        os.close(ops)
                io = _open_chain(user, ("io",), failures, "telegram/user/")
                if io is not None:
                    try:
                        for name in ("args.json", "result.json"):
                            count += _remove(io, name, "telegram/user/io/" + name, failures)
                        files = _open_chain(io, ("files",), failures, "telegram/user/io/")
                        if files is not None:
                            try:
                                for name in _names(files, "telegram/user/io/files", failures):
                                    count += _remove(files, name, "telegram/user/io/files/" + name, failures)
                            finally:
                                os.close(files)
                    finally:
                        os.close(io)
            finally:
                os.close(user)
        evidence = _open_chain(run_fd, ("evidence", SURFACE), failures)
        if evidence is not None:
            try:
                for name in _names(evidence, "evidence/telegram", failures):
                    if "evidence/telegram/" + name in keep or not name.endswith(".json"):
                        continue
                    try:
                        kind = os.lstat(name, dir_fd=evidence).st_mode
                    except FileNotFoundError:
                        continue
                    except OSError:
                        failures.append("evidence/telegram/" + name)
                        continue
                    if not stat.S_ISREG(kind):                              # a link (or anything else) stands where evidence should: named, never followed, never skipped in silence
                        failures.append("evidence/telegram/%s (%s)" % (name, "a link" if stat.S_ISLNK(kind) else "not a plain file"))
                        continue
                    try:
                        count += strip_evidence(evidence, name)
                    except NotPurged as exc:                                 # not judged, so not known to be free of message text: named, and the run is not reported purged
                        failures.append("evidence/telegram/%s (%s)" % (name, exc))
                    except OSError:
                        failures.append("evidence/telegram/" + name)
            finally:
                os.close(evidence)
    finally:
        os.close(run_fd)
    if failures:
        raise PurgeError(failures)
    return count


def cmd_purge(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    for name in args.keep or []:
        if EVIDENCE_NAME_RE.fullmatch(name) is None:
            raise Stop(2, "--keep names an evidence file of this layer: evidence/telegram/<name>.json")
    try:
        keep = confirmed_evidence(run_dir) | set(args.keep or [])                    # `--keep` adds to the confirmed evidence, never replaces it
    except PurgeError as exc:
        raise Stop(5, plain_text(str(exc), 200))
    if args.dry_run:
        sys.stdout.write(json.dumps({"purge": "dry-run", "keep": sorted(keep)}) + "\n")
        return 0
    try:
        count = purge_transcripts(run_dir, keep)
    except PurgeError as exc:
        raise Stop(5, "message text could not be removed from: %s (the run is not purged)" % plain_text(", ".join(exc.failures[:10]), 300))
    sys.stdout.write(json.dumps({"purged": count, "kept": sorted(keep)}) + "\n")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tg_purge.py", allow_abbrev=False, description="Purge Telegram message text from a run after the report, except confirmed evidence.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("purge", help="remove the transcript, the operation results and the message text of unconfirmed evidence", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--keep", action="append", metavar="EVIDENCE", help="a further evidence file that stays whole (added to the evidence of the run's confirmed findings)")
    p.add_argument("--dry-run", action="store_true", help="say which evidence stays and change nothing")
    p.set_defaults(func=cmd_purge)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
