"""What a `maestro_cmd.py test` run left behind, turned into `MOB-` finding candidates.

`candidates(folder, *, run_dir)` reads one output folder of `maestro_cmd.py test` (`runs/<run>/mobile/maestro/<n>/`) and returns
`{candidates, skipped, files, over_limit, other}`. A passing flow gives nothing. What it reads, in this order:

- `report.xml`, Maestro's JUnit file: one `testcase` per flow with a `status`. A failed case whose failing step is an assertion is a
  `maestro-assertion` candidate (oracle level 2: the flow said what must be true). A case that failed on anything else (an element that
  was not found, a timeout) is a locator or a wait: the agent may adjust those in the flow, never an assertion, so it is listed under
  `other` and never becomes a candidate.
- `artifacts/**/<flow>/`: `manifest.json` (the index of the flow's files), `commands.json` (the failing step), `logs/crash-report.txt`
  (oracle `crash`) and `logs/anr-report.txt` (oracle `anr`), both level 1: the app broke, whatever the flow asserted.
- `logcat.txt`, the masked capture of `adb logcat -d` that `maestro_cmd.py test` took after the run: a `FATAL EXCEPTION` of the app's own
  process (oracle `logcat-fatal`, level 1). Only a process that started after the capture's first start of the app counts (the clean
  start): a crash that came before it, and the fatal exception of any other process, are not the app's.
- `typed.json`, which `maestro_cmd.py test` wrote from the flows' own text: which flows put a role variable into `inputText`.

A candidate id is `MOB-` and 8 hex digits of the sha256 of `android|screen|oracle|signature`; its evidence is
`evidence/android/<sig16>.json` (`evidence/ios/...` and the surface `ios` for a run on an iOS simulator; the failing step, a masked excerpt of at most 2 KB) and, for a flow that typed no role value, the
screenshot of the failing step under `evidence/android/<sig16>/`. A screenshot cannot be scrubbed by text, so a flow that typed a role
value keeps no image, and neither does a flow `typed.json` does not list (no sidecar means no image). Screens: Maestro names none, so
the screen is the flow's name; a fatal exception from the logcat has the screen `app`.

Everything read is tool output, so untrusted: the XML is read with the standard library only after a `<!DOCTYPE` or `<!ENTITY` was refused,
and is bounded in size, nesting and cases; invalid UTF-8 is read with replacement; a file that is a link or not regular is skipped; every text
passes `secrets_scrub.scrub` (`masking.mask_text` plus the value of every role and target secret). `monkey_candidates(output, logcat, ...)` reads what
`monkey_cmd.py run` captured instead (see its own text). `passed_flows(junit)` is the list of
flow names that passed, for `codify` (a flow's name is its file's stem, `maestro_cmd.check_flow` sees to that). Exit codes: 0 ok, 2 usage, 5
nothing could be read.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import confine_out, paths, write_json_atomic  # noqa: E402
import devstate  # noqa: E402
import findings  # noqa: E402
import importkit  # noqa: E402
import secrets_scrub  # noqa: E402
import termtext  # noqa: E402
import xmlsafe  # noqa: E402

SURFACE = "android"
IOS_SURFACE = "ios"
REPORT_FILE = "report.xml"
LOGCAT_FILE = "logcat.txt"
TYPED_FILE = "typed.json"
TYPED_SCHEMA = "deep-qa/maestro-typed@1"
EVIDENCE_SCHEMA = "deep-qa/android-evidence@1"
LIMITS = {"xml_bytes": 4 * 1024 ** 2, "xml_depth": 12, "xml_elements": 100000, "cases": 5000, "json_bytes": 8 * 1024 ** 2, "json_depth": 32,
          "commands": 20000, "text_bytes": 256 * 1024, "logcat_bytes": 4 * 1024 ** 2, "image_bytes": 5 * 1024 ** 2, "flow_dirs": 500,
          "monkey_bytes": 4 * 1024 ** 2, "monkey_lines": 120, "log_hits": 50, "log_signatures": 20000}
MAX_CANDIDATES = 500
MAX_OTHER = 100
MAX_IMAGES = 2
MAX_EVIDENCE_BYTES = 100 * 1024 ** 2              # every image of the run's android evidence, as copies, together
EXCERPT_BYTES = 2048
SIGNATURE_CHARS = 200
TITLE_CHARS = 120
TEXT_CHARS = 300
FAILURE_CHARS = 200                                  # the cut of a failed flow's message (`failed_cases`)
FATAL_LINES = 40
SEVERITY = {"maestro-assertion": "high", "crash": "high", "anr": "medium", "logcat-fatal": "high", "native-crash": "high"}
LEVEL = {"maestro-assertion": 2, "crash": 1, "anr": 1, "logcat-fatal": 1, "native-crash": 1}
MONKEY_ORACLES = ("crash", "anr", "native-crash")
MONKEY_SCREEN = "app"
FAILED_STATUSES = ("ERROR", "FAILED", "FAILURE")
PASSED_STATUSES = ("SUCCESS", "PASSED")
PROBLEM_TAGS = ("failure", "error", "skipped")
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg")
PURGE_SUFFIXES = IMAGE_SUFFIXES + (".gif", ".webp", ".mp4", ".mov")        # pictures and recordings: none can be scrubbed by text
MAX_DEPTH_DIRS = 4

visible = termtext.visible          # one stripper (plan 5, PF-7): the escape sequences, controls and format characters are cut, `\n`, `\r` and `\t` stay; masking runs on THIS text, never on the raw one


_FILE_NAME = re.compile(r"[^A-Za-z0-9._-]")
_EXCEPTION = re.compile(r"[\w.$]+(?:Exception|Error)\b.*")
# The lines between a `Fatal signal` line and the tombstone's `>>> package <<<` line: the live emulator put 42 of them there (one `crash_dump64: failed to get the guest state header` per thread of the
# app, live run of 2026-12-12); the search stops at the next `Fatal signal` line.
NATIVE_OWNER_WINDOW = 400
_LOGCAT_LINE = re.compile(r"^\d\d-\d\d \d\d:\d\d:\d\d\.\d+\s+(\d+)\s+\d+\s+([VDIWEFS])\s+(.+?)\s*:\s?(.*)$")
_CAMEL_TYPING = re.compile(r"^input(?:Text|Random\w*)(?:Command)?$")


_Skip = importkit.Skip
_chain_plain = importkit._chain_plain


def _read_plain(path: Path, limit: int, *, truncate: bool = False, base: Optional[Path] = None) -> bytes:
    return importkit.read_plain(path, limit, base=base, truncate=truncate)


def _text(path: Path, limit: int, base: Optional[Path] = None) -> str:
    return _read_plain(path, limit, truncate=True, base=base).decode("utf-8", "replace")


def _json(path: Path, base: Optional[Path] = None) -> object:
    return importkit.read_json(path, base=base)


def _dict(value: object) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> List[Any]:
    return value if isinstance(value, list) else []


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


# ---------------------------------------------------------------- the JUnit file

# A run whose device was lost leaves this file in its output folder (`maestro_cmd.py test`); `candidates` builds nothing from such a folder: a flow that lost its device proved nothing about the app,
# whatever the report says (its text is the app's, so it is never read for this).
LOST_MARKER = ".device-lost"


@dataclass
class Case:
    name: str
    status: str
    message: str
    problem: Optional[str]             # failure, error or skipped: the child that says it

    @property
    def failed(self) -> bool:
        return self.problem in ("failure", "error") or self.status.upper() in FAILED_STATUSES

    @property
    def passed(self) -> bool:
        return not self.failed and self.problem is None and self.status.upper() in PASSED_STATUSES


def read_junit(path: Path) -> Tuple[List[Case], int]:
    """`(cases, cases beyond the limit)` of a JUnit file; `_Skip` for a file that is a link, too big, holds a `<!DOCTYPE` or `<!ENTITY`, nests deeper than
    `LIMITS["xml_depth"]`, holds too many elements or is not XML. `xmlsafe` reads it (the standard library, after those checks); invalid UTF-8 is replaced."""
    text = _read_plain(path, LIMITS["xml_bytes"]).decode("utf-8", "replace")
    stack: List[Dict[str, Any]] = []
    cases: List[Case] = []
    over = 0
    try:
        for event, element, _depth in xmlsafe.events(text, max_depth=LIMITS["xml_depth"], max_elements=LIMITS["xml_elements"]):
            tag = xmlsafe.local(element.tag)
            if event == "start":
                stack.append({"tag": tag, "attrib": dict(element.attrib), "problem": None, "message": ""})
                continue
            node = stack.pop()
            if tag in PROBLEM_TAGS and stack:
                stack[-1]["problem"] = stack[-1]["problem"] or tag
                stack[-1]["message"] = stack[-1]["message"] or (element.get("message") or element.text or "")
            elif tag == "testcase":
                if len(cases) >= LIMITS["cases"]:
                    over += 1
                else:
                    attrib = node["attrib"]
                    name = _str(attrib.get("name")) or _str(attrib.get("id")) or _str(attrib.get("classname"))
                    cases.append(Case(name, _str(attrib.get("status")), node["message"], node["problem"]))
            element.clear()
    except xmlsafe.XmlRefused as exc:
        raise _Skip(str(exc)) from None
    return cases, over


def passed_flows(junit: Path) -> List[str]:
    """The names of the flows that passed, from a JUnit file, sorted. A flow's name is its file's stem (`maestro_cmd.check_flow` requires it), so
    `codify` matches a name with the flows' `spec` basenames. ValueError for a file that cannot be read."""
    try:
        cases, _over = read_junit(Path(junit))
    except _Skip as exc:
        raise ValueError("the JUnit file cannot be read: %s" % exc) from None
    return sorted({case.name for case in cases if case.passed and case.name})


def flow_outcomes(junit: Path) -> Dict[str, bool]:
    """Every flow name a JUnit file mentions, with whether it passed: `True` only when every case of that name passed (a flow with a failed, skipped or
    unknown case is `False`). `codify` reads it to see what the newest report says of a flow, a pass
    or a failure. ValueError for a file that cannot be read."""
    try:
        cases, _over = read_junit(Path(junit))
    except _Skip as exc:
        raise ValueError("the JUnit file cannot be read: %s" % exc) from None
    outcomes: Dict[str, bool] = {}
    for case in cases:
        if case.name:
            outcomes[case.name] = outcomes.get(case.name, True) and case.passed
    return outcomes


def failed_count(junit: Path) -> int:
    """How many cases of a JUnit file failed; ValueError for a file that cannot be read (`maestro_cmd.py test` counts its results with it)."""
    try:
        cases, _over = read_junit(Path(junit))
    except _Skip as exc:
        raise ValueError("the JUnit file cannot be read: %s" % exc) from None
    return sum(1 for case in cases if case.failed)


def failed_cases(junit: Path, limit: int = 10) -> List[Tuple[str, str]]:
    """`[(flow name, message)]` of the failed cases of a JUnit file, in the report's order, at most `limit`: the message is the failure's own text made visible, masked
    (`secrets_scrub`) and cut to `FAILURE_CHARS` characters on one line. `maestro_cmd.py test` prints them, so that a failed run says which flow failed and why. ValueError for a file that cannot be read."""
    try:
        cases, _over = read_junit(Path(junit))
    except _Skip as exc:
        raise ValueError("the JUnit file cannot be read: %s" % exc) from None
    return [(case.name or "(unnamed)", _clip(case.message, FAILURE_CHARS)) for case in cases if case.failed][:max(limit, 0)]


# ---------------------------------------------------------------- text, signatures and excerpts

def _clip(text: object, limit: int = TEXT_CHARS) -> str:
    return importkit.clip(text, limit)


signature = importkit.signature


def _excerpt(text: str) -> str:
    """`text` masked, then cut to `EXCERPT_BYTES` bytes (masking first, so that a cut never leaves half of a secret)."""
    masked = secrets_scrub.scrub(visible(text.replace("\r\n", "\n")))
    return masked.encode("utf-8")[:EXCERPT_BYTES].decode("utf-8", "ignore")


# ---------------------------------------------------------------- one flow's artifacts

@dataclass
class Step:
    index: int
    command: str
    args: str
    status: str
    message: str


def _commands(folder: Path, base: Path) -> List[Dict[str, Any]]:
    try:
        document = _json(folder / "commands.json", base)
    except _Skip:
        return []
    return [_dict(entry) for entry in _list(document)[:LIMITS["commands"]]]


def _command_name(entry: Dict[str, Any]) -> Tuple[str, Any]:
    command = _dict(entry.get("command"))
    for key in command:
        return key, command[key]
    return "", None


def failing_step(entries: Sequence[Dict[str, Any]]) -> Optional[Step]:
    """The first command of `commands.json` that failed, or None."""
    for position, entry in enumerate(entries):
        meta = _dict(entry.get("metadata"))
        if _str(meta.get("status")).upper() != "FAILED" and not _dict(meta.get("error")):
            continue
        name, args = _command_name(entry)
        index = meta.get("sequenceNumber")
        message = _str(_dict(meta.get("error")).get("message"))
        return Step(index if isinstance(index, int) and not isinstance(index, bool) else position, name,
                    _clip(json.dumps(args, sort_keys=True, separators=(",", ":")), 200), "FAILED", message)
    return None


def typed_a_role_value(entries: Sequence[Dict[str, Any]]) -> bool:
    """Whether `commands.json` shows a typing command with a role variable or a hidden value in it (a second look next to `typed.json`, which is from the
    flow's own text: `commands.json` is scrubbed before it is read, so a value shows as `***`)."""
    for entry in entries:
        name, args = _command_name(entry)
        if _CAMEL_TYPING.match(name) is None:
            continue
        shown = json.dumps(args, sort_keys=True)
        if "MAESTRO_" in shown or secrets_scrub.MASK in shown or secrets_scrub.scrub_values(shown) != shown:
            return True
    return False


def _flow_dirs(base: Path) -> Dict[str, Path]:
    """`{flow name: folder}` for the folders below `base` that hold Maestro's files of one flow, never following a link; with the same name twice
    (two sessions), the one that sorts last."""
    found: Dict[str, Path] = {}
    try:
        if stat.S_ISLNK(os.lstat(str(base)).st_mode):
            return found
    except OSError:
        return found
    stack = [(base, 0)]
    visited = 0
    while stack and visited < LIMITS["flow_dirs"]:
        here, depth = stack.pop()
        try:
            names = sorted(os.listdir(str(here)))
        except OSError:
            continue
        if any(name in ("commands.json", "manifest.json", "logs") for name in names) and depth > 0:
            found[here.name] = here
        if depth < MAX_DEPTH_DIRS:
            for name in reversed(names):
                child = here / name
                try:
                    plain_dir = stat.S_ISDIR(os.lstat(str(child)).st_mode)
                except OSError:
                    continue
                if plain_dir:
                    visited += 1
                    stack.append((child, depth + 1))
    return found


def _screenshots(flow_dir: Path, step: Optional[Step], base: Path) -> List[Path]:
    """The screenshots of a flow's failing step: those the manifest names, else every picture in `screenshots/`. The ones for the failing step come
    first; at most `MAX_IMAGES`. A name that leaves the flow's folder is dropped."""
    names: List[str] = []
    try:
        manifest = _dict(_json(flow_dir / "manifest.json", base))
        names = [n for n in _list(_dict(manifest.get("files")).get("screenshots")) if isinstance(n, str)]
    except _Skip:
        pass
    if not names:
        try:
            _chain_plain(base, flow_dir / "screenshots" / "x")
            names = ["screenshots/" + n for n in sorted(os.listdir(str(flow_dir / "screenshots")))]
        except (OSError, _Skip):
            names = []
    found: List[Path] = []
    for name in names:
        parts = name.replace("\\", "/").split("/")
        if name.startswith("/") or ".." in parts or not name.lower().endswith(IMAGE_SUFFIXES):
            continue
        found.append(flow_dir.joinpath(*parts))
    if step is not None:
        mark = "step-%03d" % step.index
        found.sort(key=lambda p: mark not in p.name)
    return found[:MAX_IMAGES]


# ---------------------------------------------------------------- the collector

class _Collector:
    def __init__(self, run_dir: Path, folder: Path) -> None:
        self.run_dir = run_dir
        self.folder = folder
        self.root = secrets_scrub.root_of(run_dir)
        self.flows = _flow_dirs(folder / "artifacts")
        self.typed = self._typed_flows()
        self.built: Dict[str, dict] = {}
        self.other: List[dict] = []
        self.skipped = 0
        self.files = 0
        self.over = 0
        dev = self._device()
        self.surface = IOS_SURFACE if dev is not None and dev.backend == "mac-ssh" else SURFACE            # a run on an iOS simulator is the ios surface: its evidence lives under `evidence/ios`
        self.evidence_bytes = _tree_bytes(run_dir / "evidence" / self.surface)
        self.package = dev.app if dev is not None else None
        self.env = ({"device": "iOS %d simulator" % dev.api} if dev.backend == "mac-ssh" else {"device": "%s api %d" % (dev.serial, dev.api)}) if dev is not None else {}

    def _device(self) -> Optional["devstate.Device"]:
        if self.root is None:
            return None
        try:
            return devstate.load(self.root, self.run_dir.name)
        except devstate.DeviceStateError:
            return None

    def _typed_flows(self) -> Optional[Dict[str, bool]]:
        """`{flow: typed a role value}` from the sidecar, or None when there is none or it cannot be read (then no image is kept)."""
        try:
            document = _dict(_json(self.folder / TYPED_FILE))
        except _Skip:
            return None
        flows = _dict(document.get("flows"))
        if document.get("schema") != TYPED_SCHEMA or not all(isinstance(v, bool) for v in flows.values()):
            return None
        return {str(k): v for k, v in flows.items()}

    def images_allowed(self, flow: str, entries: Sequence[Dict[str, Any]]) -> bool:
        return self.typed is not None and self.typed.get(flow) is False and not typed_a_role_value(entries)

    # ---- one candidate
    def add(self, oracle: str, flow: str, screen: str, sig: str, *, title: str, expected: str, actual: str, step: Optional[Step], excerpt: str,
            images: Sequence[Path], monkey: Optional[Dict[str, Any]] = None) -> None:
        key = importkit.sha16(self.surface, screen, oracle, sig)
        cid = "MOB-" + key[:8]
        if cid in self.built:
            return
        if len(self.built) >= MAX_CANDIDATES:
            self.over += 1
            return
        evidence = self._write_evidence(key, cid, oracle, flow, screen, sig, step, excerpt, images, monkey)
        steps = ["run flow %s" % flow] if flow else ["run the flows and read the device's logcat"]
        if monkey is not None:
            steps = ["run Monkey on the app's package with seed %d, %d events and a throttle of %d ms" % (
                monkey["seed"], monkey["count"], monkey["throttle"]), "replay it: monkey_cmd.py replay --candidate %s" % cid]
        if step is not None:
            steps.append(_clip("step %d: %s %s" % (step.index, step.command, step.args), 200))
        raw: Dict[str, Any] = {"title": title[:TITLE_CHARS], "surface": self.surface, "kind": "bug", "severity": SEVERITY[oracle], "oracle": oracle,
                               "route": screen, "signature": sig, "oracle_level": LEVEL[oracle], "steps": steps, "evidence": evidence,
                               "reproductions": {"passed": 1, "attempts": 1}, "confidence": "low"}
        if flow and paths.FLOW_RE.fullmatch(flow):
            raw["flow"] = flow
        if self.env:
            raw["env"] = dict(self.env)
        if monkey is not None:
            raw["env"] = {**raw.get("env", {}), "seed": monkey["seed"]}
        for name, value in (("expected", expected), ("actual", actual)):
            if value:
                raw[name] = value
        try:
            item = findings.normalize(raw)
        except findings.FindingError as exc:
            self.other.append({"flow": flow, "message": _clip("candidate refused: %s" % exc), "step": None})
            return
        item["id"] = cid
        self.built[cid] = item

    def _write_evidence(self, key: str, cid: str, oracle: str, flow: str, screen: str, sig: str, step: Optional[Step], excerpt: str,
                        images: Sequence[Path], monkey: Optional[Dict[str, Any]] = None) -> List[str]:
        names = ["evidence/%s/%s.json" % (self.surface, key)]
        copied = self._copy_images(key, images)
        document = {"schema": EVIDENCE_SCHEMA, "id": cid, "oracle": oracle, "flow": flow, "screen": screen, "signature": sig,
                    "step": None if step is None else {"index": step.index, "command": step.command, "args": step.args, "status": step.status,
                                                       "message": _clip(step.message)},
                    "excerpt": _excerpt(excerpt), "images": copied}
        if monkey is not None:                                         # what `monkey_cmd.py replay` reads: the seed, the count and the throttle, and the command that ran
            document["monkey"] = {name: monkey[name] for name in ("seed", "count", "throttle")}
            document["command"] = list(monkey["command"])
        target = self.run_dir / "evidence" / self.surface / (key + ".json")
        target.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(target, secrets_scrub.scrub_json(document))
        return names + copied

    def _copy_images(self, key: str, images: Sequence[Path]) -> List[str]:
        out: List[str] = []
        taken: Set[str] = set()
        for source in images:
            name = _FILE_NAME.sub("_", source.name)[:100].strip(".") or "image.png"
            while name in taken:
                name = "x" + name
            try:
                _chain_plain(self.folder, source)
                info = os.lstat(str(source))
                if not stat.S_ISREG(info.st_mode) or info.st_size > LIMITS["image_bytes"] or self.evidence_bytes + info.st_size > MAX_EVIDENCE_BYTES \
                        or secrets_scrub.file_holds_value(source):
                    self.skipped += 1
                    continue
                target = self.run_dir / "evidence" / self.surface / key / name
                target.parent.mkdir(parents=True, exist_ok=True)
                _copy(source, target)
                self.evidence_bytes += info.st_size
            except (OSError, _Skip):
                self.skipped += 1
                continue
            taken.add(name)
            out.append("evidence/%s/%s/%s" % (self.surface, key, name))
        return out

    # ---- the files
    def read_report(self) -> None:
        try:
            cases, over = read_junit(self.folder / REPORT_FILE)
        except _Skip:
            self.skipped += 1
            return
        self.files += 1
        self.over += over
        for case in cases:
            if case.failed:
                self.failed_case(case)

    def failed_case(self, case: Case) -> None:
        flow_dir = self.flows.get(case.name)
        entries = _commands(flow_dir, self.folder) if flow_dir is not None else []
        step = failing_step(entries)
        message = (step.message if step is not None and step.message else case.message) or "failed"
        is_assertion = (step is not None and step.command.lower().startswith("assert")) or message.lstrip().startswith("Assertion is false")
        if not is_assertion:
            if len(self.other) < MAX_OTHER:
                self.other.append({"flow": _clip(case.name, 100), "message": _clip(message), "step": None if step is None else step.index})
            return
        first = next((line for line in visible(message).split("\n") if line.strip()), "")
        sig = signature("%s: %s" % (step.command, first) if step is not None and step.command else first)
        images = _screenshots(flow_dir, step, self.folder) if flow_dir is not None and self.images_allowed(case.name, entries) else []
        self.add("maestro-assertion", case.name, case.name, sig, title="maestro-assertion: %s" % sig, expected="the flow's assertion holds",
                 actual=_clip(first), step=step, excerpt=message, images=images)

    def read_flow_logs(self) -> None:
        for name, flow_dir in sorted(self.flows.items()):
            entries = _commands(flow_dir, self.folder)
            step = failing_step(entries)
            for oracle, file in (("crash", "crash-report.txt"), ("anr", "anr-report.txt")):
                try:
                    text = _text(flow_dir / "logs" / file, LIMITS["text_bytes"], self.folder)
                except _Skip:
                    continue
                if not text.strip():
                    continue
                self.files += 1
                lines = [ln for ln in visible(text).split("\n") if ln.strip()]
                if oracle == "crash":
                    found = next((m.group(0) for ln in lines for m in [_EXCEPTION.search(ln)] if m), lines[0])
                else:
                    found = next((ln for ln in lines if ln.startswith("ANR in")), lines[0])
                sig = signature(found)
                images = _screenshots(flow_dir, step, self.folder) if self.images_allowed(name, entries) else []
                self.add(oracle, name, name, sig, title="%s: %s" % (oracle, sig),
                         expected="the app keeps running" if oracle == "crash" else "the app keeps responding",
                         actual=_clip(found), step=step, excerpt=text, images=images)

    def read_logcat(self) -> None:
        if self.package is None:
            return
        try:
            text = _text(self.folder / LOGCAT_FILE, LIMITS["logcat_bytes"])
        except _Skip:
            return                                       # a second look at the run, not a result: it does not count as a file read
        for block in logcat_fatals(text, self.package):
            sig = signature(block["exception"])
            self.add("logcat-fatal", "", "app", sig, title="logcat-fatal: %s" % sig, expected="the app's process never ends with an uncaught exception",
                     actual=_clip(block["exception"]), step=None, excerpt=block["text"], images=[])


def _tree_bytes(folder: Path) -> int:
    total = 0
    for here, _dirs, files in os.walk(str(folder), followlinks=False):
        for name in files:
            try:
                info = os.lstat(os.path.join(here, name))
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def _copy(source: Path, target: Path) -> None:
    fd = os.open(str(source), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as handle, open(str(target), "wb") as out:
        os.chmod(str(target), 0o600)
        for block in iter(lambda: handle.read(1 << 20), b""):
            out.write(block)


def logcat_fatals(text: str, package: str) -> List[Dict[str, str]]:
    """The uncaught exceptions of the app's own process in a `logcat -v threadtime` capture, as `{exception, text}`. The clean start is the first
    `Start proc <pid>:<package>/` line: a process counts from its own start line on, so a crash before it and every other process are left out."""
    start = re.compile(r"Start proc (\d+):%s/" % re.escape(package))
    pids: Set[str] = set()
    lines: List[Tuple[str, str, str]] = []
    found: List[Dict[str, str]] = []
    for raw in text.split("\n"):
        match = _LOGCAT_LINE.match(raw.rstrip("\r"))
        if match is None:
            continue
        pid, _level, tag, message = match.groups()
        lines.append((pid, tag, message))
    index = 0
    while index < len(lines):
        pid, tag, message = lines[index]
        index += 1
        begun = start.search(message) if tag == "ActivityManager" else None
        if begun:
            pids.add(begun.group(1))
            continue
        if tag != "AndroidRuntime" or pid not in pids or not message.startswith("FATAL EXCEPTION"):
            continue
        block = [message]
        while index < len(lines) and len(block) < FATAL_LINES and lines[index][0] == pid and lines[index][1] == "AndroidRuntime":
            block.append(lines[index][2])
            index += 1
        exception = next((m.group(0) for ln in block[1:] for m in [_EXCEPTION.search(ln)] if m), block[1] if len(block) > 1 else message)
        found.append({"exception": exception, "text": "\n".join(block)})
    return found


def purge_images(folder: Path) -> int:
    """Delete the pictures and recordings (png, jpg, jpeg, gif, webp, mp4, mov) that a run left under `artifacts/` and `debug/` and that may show a typed role value:
    those of a flow `typed.json` lists as typed, and every one when `typed.json` is missing or unreadable (default deny). A picture under `artifacts/` is kept only
    when a folder on its way is named for a flow the sidecar lists as clean; `debug/` has no flow folders, so its pictures are kept only when no flow typed a role value.
    A link is removed, never followed. Returns how many files were deleted."""
    folder = Path(folder)
    try:
        document = _dict(_json(folder / TYPED_FILE, folder))
        flows = _dict(document.get("flows"))
        valid = document.get("schema") == TYPED_SCHEMA and all(isinstance(v, bool) for v in flows.values())
    except _Skip:
        valid, flows = False, {}
    clean = {n for n, v in flows.items() if v is False} if valid else set()
    typed = {n for n, v in flows.items() if v is True} if valid else set()
    deleted = 0
    for sub in ("artifacts", "debug"):
        base = folder / sub
        try:
            if stat.S_ISLNK(os.lstat(str(base)).st_mode):
                continue
        except OSError:
            continue
        for here, _dirs, files in os.walk(str(base), followlinks=False):
            parts = set(Path(here).relative_to(base).parts)
            keep = valid and ((not typed) if sub == "debug" else bool(parts & clean) and not parts & typed)
            for name in files:
                if keep or not name.lower().endswith(PURGE_SUFFIXES):
                    continue
                try:
                    os.unlink(os.path.join(here, name))
                    deleted += 1
                except OSError:
                    pass
    return deleted


def candidates(folder: Path, *, run_dir: Path) -> dict:
    """The candidates of one output folder of `maestro_cmd.py test`: `{candidates, skipped, files, over_limit, other}`. `files` counts the results that were
    read (the report and the app's own reports, not the logcat), `skipped` those that were not (and the images that were not copied), `over_limit` what the limits cut, `other` the failures that are not an
    assertion (a locator or a wait: not candidates)."""
    run_dir, folder = Path(run_dir), Path(folder)
    marker = folder / LOST_MARKER
    if marker.is_file() and not marker.is_symlink():
        return {"candidates": [], "skipped": 0, "files": 0, "over_limit": 0, "lost": True,
                "other": [{"flow": "", "message": "the run lost its device: nothing is read from it", "step": None}]}
    with secrets_scrub.active(secrets_scrub.root_of(run_dir)):
        collector = _Collector(run_dir, folder)
        collector.read_report()
        collector.read_flow_logs()
        collector.read_logcat()
        built = sorted(collector.built.values(), key=lambda c: (findings.SEVERITIES.index(c["severity"]), c["oracle"], c["signature"]))
        return {"candidates": built, "skipped": collector.skipped, "files": collector.files, "over_limit": collector.over,
                "other": sorted(collector.other, key=lambda o: (o["flow"], o["message"]))}


# ---------------------------------------------------------------- Monkey

_MK_CRASH = re.compile(r"//\s*CRASH:\s+(\S+)\s+\(pid\s+\d+\)")
_MK_ANR = re.compile(r"//\s*NOT RESPONDING:\s+(\S+)\s+\(pid\s+\d+\)")
_MK_NATIVE = re.compile(r"\*\* New native crash detected\.")
_MK_SYSTEM = re.compile(r"\*\* System appears to have crashed\b")
_MK_EVENTS = re.compile(r"^\s*Events injected: \d+", re.M)
_MK_OFFLINE = re.compile(r"(?:adb: )?(?:error: )?(?:device (?:offline|unauthorized|'[^']{0,80}' not found)|no devices/emulators found|closed)")
_CLASS = re.compile(r"[A-Za-z_$][\w$]*(?:\.[\w$]+)*", re.ASCII)
_FRAME = re.compile(r"\s*at\s+([\w$.<>]+)\(")
_COMPONENT = re.compile(r"[\w.$]+/[\w.$]+", re.ASCII)
_SIGNAL = re.compile(r"Fatal signal \d+ \((SIG[A-Z0-9]+)\)")
_SIGNAL_PROCESS = re.compile(r"\bpid \d+ \(([^)]*)\)")
_SIGNAL_OWNER = re.compile(r"\bpid: (\d+),.*>>> (\S+) <<<")             # a tombstone's own line: its pid and its process, both on the one line
_SIGNAL_PID = re.compile(r"\bpid (\d+) \(")
_NATIVE_FRAME = re.compile(r"#\d+\s+pc\s+[0-9a-fA-F]+\s+(\S+)(?:\s+\(([\w$.<>:~@-]+?)(?:\+\d+)?\))?")
_EVIDENCE_FILE = re.compile(r"evidence/android/[0-9a-f]{16}\.json")


def _visible(text: str) -> str:
    """`text` with every escape sequence, control and format character cut (`termtext.visible`) and every white space but the line break written as one space: text an app wrote never
    carries a bidi override or an escape into a file that a reader opens."""
    return re.sub(r"[ ]{2,}", " ", re.sub(r"[^\S\n]", " ", termtext.visible(text)))


def _own_process(name: str, app: str) -> bool:
    """Whether a process name is the app's: its package, or one of its own processes (`package:name`)."""
    return name == app or (name.startswith(app + ":") and re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", name[len(app) + 1:], re.ASCII) is not None)


def _java_signature(exception: str, frames: Sequence[str], app: str) -> str:
    """The exception class plus the first frame inside the app's package, written `Class @ package.Type.method`. Only identifiers get in: the message, the
    addresses, the process ids and the line numbers (everything that changes between two runs, and every word an app controls) stay out."""
    name = exception if _CLASS.fullmatch(exception) else "exception"
    frame = next((f for f in frames if f.startswith(app + ".")), None)
    return ("%s @ %s" % (name, frame) if frame else name)[:SIGNATURE_CHARS]


def monkey_params(command: Sequence[str]) -> Optional[Dict[str, int]]:
    """`{seed, count, throttle}` of an `adb ... shell monkey ...` command line (the count is its last word), or None when it has none of the three."""
    words = [str(w) for w in command]
    try:
        rest = words[words.index("monkey") + 1:]
        found = {"seed": int(rest[rest.index("-s") + 1]), "count": int(rest[-1]), "throttle": int(rest[rest.index("--throttle") + 1])}
    except (ValueError, IndexError):
        return None
    return found


def _int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def monkey_evidence(run_dir: Path, candidate: Dict[str, Any]) -> Dict[str, Any]:
    """What `monkey_cmd.py replay` repeats a Monkey candidate by: `{seed, count, throttle, signature}`, read from the candidate's own evidence file (never from the
    agent's arguments). ValueError for a candidate that Monkey did not make, an evidence file that is missing, a link, bigger than the limit, not JSON, of another id
    or without three integers. The ranges are the caller's to check."""
    run_dir = Path(run_dir)
    cid, oracle = candidate.get("id"), candidate.get("oracle")
    if not isinstance(cid, str) or oracle not in MONKEY_ORACLES or not isinstance(candidate.get("signature"), str):
        raise ValueError("that candidate was not made by monkey_cmd.py run (its oracle is not crash, anr or native-crash)")
    names = [n for n in _list(candidate.get("evidence")) if isinstance(n, str) and _EVIDENCE_FILE.fullmatch(n)]
    if len(names) != 1 or names[0][len("evidence/android/"):][:8] != cid[4:]:
        raise ValueError("the candidate names no evidence file of its own")
    try:
        document = _dict(_json(run_dir / names[0], run_dir))
    except _Skip as exc:
        raise ValueError("the candidate's evidence file cannot be read: %s" % exc) from None
    monkey = _dict(document.get("monkey"))
    if document.get("schema") != EVIDENCE_SCHEMA or document.get("id") != cid or document.get("oracle") != oracle or set(monkey) != {"seed", "count", "throttle"} \
            or not all(_int(v) for v in monkey.values()):
        raise ValueError("the candidate's evidence file holds no seed, count and throttle to replay by")
    return {"seed": monkey["seed"], "count": monkey["count"], "throttle": monkey["throttle"], "signature": candidate["signature"]}


def _block(lines: Sequence[str], at: int) -> List[str]:
    """The `//` lines that follow the header at `at` (a Monkey report of a crash or a hang), without their `//`, at most `LIMITS["monkey_lines"]`."""
    body: List[str] = []
    for line in lines[at + 1:at + 1 + LIMITS["monkey_lines"]]:
        text = line.strip()
        if not text.startswith("//") or _MK_CRASH.match(text) or _MK_ANR.match(text):
            break
        body.append(re.sub(r"^//[ \t]?", "", text))
    return body


def _monkey_blocks(lines: Sequence[str], app: str) -> Tuple[List[Dict[str, str]], List[str]]:
    """`(the app's own crashes and hangs, the other processes that Monkey named)` from Monkey's output."""
    own: List[Dict[str, str]] = []
    others: List[str] = []
    for at, line in enumerate(lines):
        text = line.strip()
        crash, hang = _MK_CRASH.match(text), _MK_ANR.match(text)
        found = crash or hang
        if found is None:
            continue
        process = found.group(1)
        if not _own_process(process, app):
            others.append(process)
            continue
        body = _block(lines, at)
        if crash:
            short = next((m.group(1).strip() for ln in body for m in [re.match(r"Short Msg:\s*(.*)$", ln)] if m), "")
            frames = [m.group(1) for ln in body for m in [_FRAME.match(ln)] if m]
            own.append({"oracle": "crash", "signature": _java_signature(short, frames, app), "text": "\n".join([text] + body)})
        else:
            where = next((m.group(1) for ln in body for m in [re.match(r"ANR in \S+ \(([^)]*)\)", ln)] if m), "")
            reason = next((m.group(1) for ln in body for m in [re.match(r"Reason:\s*(.*)$", ln)] if m), "")
            head = " ".join(re.sub(r"[^A-Za-z ]", "", re.split(r"[(:]", reason, 1)[0]).split())[:60] or "unknown reason"
            component = where if _COMPONENT.fullmatch(where) else "unknown"
            own.append({"oracle": "anr", "signature": "anr @ %s: %s" % (component, head), "text": "\n".join([text] + body)})
    return own, others


def _logcat_entries(text: str) -> List[Tuple[str, str, str, str]]:
    entries = []
    for raw in text.split("\n"):
        match = _LOGCAT_LINE.match(raw.rstrip("\r"))
        if match is not None:
            entries.append((match.group(1), match.group(3), match.group(4), raw.rstrip("\r")))
    return entries


def _keep(sig: str, seen: Set[str], kept: List[str]) -> bool:
    """Whether a signature gets a hit of its own: the first `LIMITS["log_hits"]` distinct ones do. Distinct signatures are only counted up to `LIMITS["log_signatures"]`, so that
    the set stays small however many a hostile app forges; `kept` and `seen` are the caller's. False for a signature seen before or past the cap."""
    if sig in seen:
        return False
    if len(seen) < LIMITS["log_signatures"]:
        seen.add(sig)
    if len(kept) >= LIMITS["log_hits"]:
        return False
    kept.append(sig)
    return True


def _logcat_java(entries: Sequence[Tuple[str, str, str, str]], app: str) -> Tuple[List[Dict[str, str]], int]:
    """`(hits, truncated)`: the uncaught exceptions of the app's own processes in a logcat dump, newest first. A `FATAL EXCEPTION` block names its process (`Process: <name>,
    PID: <n>`), so the process need not have been started after the dump began. The blocks are found by a cheap prefix test over the whole dump; the signature of each is read
    from the newest back, the text of a hit is built only for the first `LIMITS["log_hits"]` distinct signatures, and `truncated` counts the distinct ones that were left out
    (at least that many: an app that forges thousands of blocks, and the real crash that came last, which Monkey stops at, is still read first)."""
    blocks: List[Tuple[int, int]] = []
    index = 0
    while index < len(entries):
        pid, tag, message, _raw = entries[index]
        start = index
        index += 1
        if tag != "AndroidRuntime" or not message.startswith("FATAL EXCEPTION"):
            continue
        while index < len(entries) and index - start < FATAL_LINES and entries[index][0] == pid and entries[index][1] == "AndroidRuntime":
            index += 1
        blocks.append((start, index))
    found: List[Dict[str, str]] = []
    seen: Set[str] = set()
    kept: List[str] = []
    distinct = 0
    for start, end in reversed(blocks):
        block = [(entries[i][2], entries[i][3]) for i in range(start, end)]
        process = next((m.group(1) for line, _raw in block for m in [re.match(r"Process:\s*([^,\s]+)", line)] if m), "")
        if not _own_process(process, app):
            continue
        lines = [line for line, _raw in block[1:] if not line.startswith("Process:")]
        head = next((line for line in lines if not _FRAME.match(line)), "")
        exception = re.split(r"[:\s]", head.strip(), 1)[0]
        frames = [m.group(1) for line in lines for m in [_FRAME.match(line)] if m]
        sig = _java_signature(exception, frames, app)
        fresh = sig not in seen
        if _keep(sig, seen, kept):
            found.append({"signature": sig, "text": "\n".join(raw for _line, raw in block)})
        elif fresh:
            distinct += 1
    return found, distinct


def _logcat_native(entries: Sequence[Tuple[str, str, str, str]], app: str) -> Tuple[List[Dict[str, str]], int]:
    """`(hits, truncated)`: the fatal signals of the app's own processes in a logcat dump, newest first: `Fatal signal N (SIGNAME) ... pid P (<process>)`, owned when the
    process is the app's, or when the tombstone right after it says `>>> <process> <<<`. The signature is the signal and the first frame in the app's own files (its library
    and symbol, never the address). Every signal line is read, from the newest back, behind a cheap substring test; only the first `LIMITS["log_hits"]` distinct signatures get
    their text built, and `truncated` counts the distinct ones left out (at least that many). The real crash is the last in the dump, so a flood of forged lines before it never
    crowds it out."""
    found: List[Dict[str, str]] = []
    seen: Set[str] = set()
    kept: List[str] = []
    distinct = 0
    for at in range(len(entries) - 1, -1, -1):
        message = entries[at][2]
        if "Fatal signal" not in message:
            continue
        signal = _SIGNAL.search(message)
        if signal is None:
            continue
        named = _SIGNAL_PROCESS.search(message)
        own = named is not None and _own_process(named.group(1), app)
        owner_at = None
        if not own:
            signal_pid = _SIGNAL_PID.search(message)
            for offset, (_p, _t, text, _r) in enumerate(entries[at + 1:at + 1 + NATIVE_OWNER_WINDOW], start=at + 1):
                if "Fatal signal" in text:
                    break                                       # the next crash begins: its tombstone is not this one's
                found_owner = _SIGNAL_OWNER.search(text)
                if found_owner is not None and signal_pid is not None and found_owner.group(1) == signal_pid.group(1):
                    own = _own_process(found_owner.group(2), app)      # only the tombstone of this very process: a foreign crash never borrows the app's `>>> package <<<`
                    owner_at = offset
                    break
        if not own:
            continue
        frame = None
        begin = at + 1 if owner_at is None else owner_at
        for _p, _t, text, _r in entries[begin:begin + 40]:
            parsed = _NATIVE_FRAME.search(text)
            if parsed is not None and ("/%s-" % app in parsed.group(1) or "/%s/" % app in parsed.group(1)):
                frame = parsed
                break
        sig = signal.group(1)
        if frame is not None:
            library = re.sub(r"[^\w.+-]", "_", frame.group(1).rsplit("/", 1)[-1])
            sig = "%s @ %s%s" % (sig, library, "!" + frame.group(2) if frame.group(2) else "")
        sig = sig[:SIGNATURE_CHARS]
        fresh = sig not in seen
        if _keep(sig, seen, kept):
            last = (at + 40) if owner_at is None else (owner_at + 40)
            found.append({"signature": sig, "text": "\n".join(r for _p, _t, _m, r in entries[at:last])})
        elif fresh:
            distinct += 1
    return found, distinct


def monkey_candidates(output: str, logcat: str, *, app: str, run_dir: Path, command: Optional[Sequence[str]] = None) -> dict:
    """The candidates of one Monkey run: `{candidates, skipped, files, over_limit, other, failure, truncated}`.

    `output` is what `adb shell monkey -v -v` printed (stdout and stderr together), `logcat` the dump of the device log since the run began, `command` the adb command
    line that ran (the seed, the count and the throttle of the evidence come from it; a candidate made without it cannot be replayed). Both texts are tool output
    and untrusted: they are cut to their last `LIMITS["monkey_bytes"]` and `LIMITS["logcat_bytes"]` characters, masked, and reach a field of a finding only as an
    identifier (the exception class, the first frame in the app's package, a component, a library and a symbol) through `findings.normalize`.

    Oracles, all level 1: `crash` (`// CRASH:` of the app's process, or a `FATAL EXCEPTION` of it in the log), `anr` (`// NOT RESPONDING:`), `native-crash`
    (a fatal signal of the app's process in the log, which Monkey's `** New native crash detected.` only points at). The signature is the exception class plus the
    first frame inside the app's package (an ANR: its component and the kind of reason; a native crash: the signal, library and symbol), with no address, process id,
    line number or message, so that the same crash in two runs is one id. A process other than the app's own (`// CRASH: com.android.systemui`) is listed under
    `other` and never becomes a candidate.

    `failure` is None, or why the run is not a result and gives no candidate: `adb-offline` (the device went away), `system-crash` (`** System appears to have
    crashed` with no crash, hang or native crash of the app's own before it: Monkey also prints that line when it stops on the app's own crash), `incomplete`
    (no `Events injected:` line and nothing of the app's own: Monkey did not reach its end). `truncated` counts the distinct signatures of the device log that were read and
    not kept (the log gives at most `LIMITS["log_hits"]` of each kind, newest first); 0 when nothing was left out."""
    run_dir = Path(run_dir)
    with secrets_scrub.active(secrets_scrub.root_of(run_dir)):
        collector = _Collector(run_dir, run_dir / "mobile" / "monkey")
        text = secrets_scrub.scrub(visible(output[-LIMITS["monkey_bytes"]:]))
        lines = text.replace("\r\n", "\n").split("\n")
        log = secrets_scrub.scrub(visible(logcat[-LIMITS["logcat_bytes"]:]))
        entries = _logcat_entries(log)
        own, others = _monkey_blocks(lines, app)
        native, native_left = _logcat_native(entries, app)
        marker = _MK_NATIVE.search(text) is not None
        events = _MK_EVENTS.search(text) is not None
        failure: Optional[str] = None
        truncated = 0
        if any(_MK_OFFLINE.fullmatch(line.strip()) for line in lines):
            failure = "adb-offline"
        elif _MK_SYSTEM.search(text) is not None and not own and not native:
            failure = "system-crash"
        elif not events and not own and not native:
            failure = "incomplete"
        collector.files = 1 if text.strip() else 0
        if log.strip():
            collector.files += 1
        for process in sorted(set(others))[:MAX_OTHER]:
            collector.other.append({"flow": "", "message": _clip("a crash or hang of another process was ignored: %s" % process, 200), "step": None})
        if marker and not native:
            collector.other.append({"flow": "", "message": "a native crash was reported and the device log names no fatal signal of the app's own process: not a candidate",
                                    "step": None})
        if failure is None:
            params = monkey_params(command) if command else None
            monkey = None if params is None else {**params, "command": [str(w) for w in command or ()]}
            sources: List[Tuple[str, str, str]] = [(b["oracle"], b["signature"], b["text"]) for b in own]
            java, java_left = _logcat_java(entries, app)
            truncated = java_left + native_left
            sources += [("crash", b["signature"], b["text"]) for b in java]
            sources += [("native-crash", b["signature"], b["text"]) for b in native]
            for oracle, sig, block in sources:
                expected = {"crash": "the app keeps running", "anr": "the app keeps responding", "native-crash": "the app's native code does not crash"}[oracle]
                collector.add(oracle, "", MONKEY_SCREEN, sig, title="%s: %s" % (oracle, sig), expected=expected, actual=sig, step=None, excerpt=_visible(block), images=[],
                              monkey=monkey)
        built = sorted(collector.built.values(), key=lambda c: (findings.SEVERITIES.index(c["severity"]), c["oracle"], c["signature"]))
        return {"candidates": built, "skipped": collector.skipped, "files": collector.files, "over_limit": collector.over,
                "other": sorted(collector.other, key=lambda o: (o["flow"], o["message"])), "failure": failure, "truncated": truncated}


# ---------------------------------------------------------------- command line

def _need_folder(run_dir: Path, raw: str) -> Path:
    """The folder `--dir` names: a real folder inside `runs/<run>/mobile/maestro/`, links followed."""
    base = os.path.realpath(str(run_dir / "mobile" / "maestro"))
    target = os.path.realpath(os.path.abspath(raw))
    if target == base or not target.startswith(base + os.sep) or not os.path.isdir(target):
        raise ValueError("--dir is a folder of maestro_cmd.py test inside runs/<run>/mobile/maestro/")
    return Path(target)


def listed_elsewhere(run_dir: Path, out: Path) -> Set[str]:
    """The ids of the other `candidates/mobile-*.json` files: `findings.find_candidate` refuses an id that two files carry."""
    ids: Set[str] = set()
    for other in sorted((run_dir / "candidates").glob("mobile-*.json")):
        if other.name == out.name:
            continue
        try:
            document = _dict(importkit.read_json(other))
        except (_Skip, ValueError):
            continue
        ids |= {c.get("id") for c in _list(document.get("candidates")) if isinstance(c, dict) and isinstance(c.get("id"), str)}
    return ids


def cmd_candidates(args: argparse.Namespace) -> int:
    root = args.root_path
    run_dir = paths.run_dir(root, args.run)
    if not run_dir.is_dir():
        sys.stderr.write("no such run: %s\n" % args.run)
        return 2
    folder = _need_folder(run_dir, args.dir)
    default = "mobile-%s.json" % _FILE_NAME.sub("_", folder.name)
    out = confine_out(run_dir, args.out or str(run_dir / "candidates" / default))
    result = candidates(folder, run_dir=run_dir)
    already = listed_elsewhere(run_dir, out)
    kept = [c for c in result["candidates"] if c["id"] not in already]
    dropped = len(result["candidates"]) - len(kept)
    result["candidates"] = kept
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(out, result)
    return importkit.finish({"out": str(out), "candidates": len(kept), "already_listed": dropped, "other": len(result["other"]),
                             "skipped": result["skipped"], "files": result["files"], "over_limit": result["over_limit"]}, hint="run maestro_cmd.py test first")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mobile_results.py", allow_abbrev=False, description="What a Maestro run left behind, as MOB- finding candidates.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("candidates", help="turn one output folder of maestro_cmd.py test into candidates", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--dir", required=True, metavar="DIR", help="the output folder maestro_cmd.py test printed (runs/<run>/mobile/maestro/<n>)")
    p.add_argument("--out", metavar="FILE", help="default: candidates/mobile-<n>.json in the run folder; any path must lie in the run's candidates/ or verify/")
    p.set_defaults(func=cmd_candidates)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root or ".").resolve()
    args.root_path = root
    try:
        paths.check_state_dir(root)
        with secrets_scrub.active(root):
            return int(args.func(args))
    except paths.StateDirError as exc:
        sys.stderr.write("%s\n" % exc)
        return 5
    except ValueError as exc:
        sys.stderr.write("%s\n" % exc)
        return 2
    except OSError as exc:
        sys.stderr.write("cannot read or write state: %s\n" % type(exc).__name__)
        return 5


if __name__ == "__main__":
    sys.exit(main())
