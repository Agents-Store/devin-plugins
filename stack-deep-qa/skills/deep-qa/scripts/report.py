"""The run report: `report.md`, `findings.sarif` and JUnit XML, built from the run folder.

Everything printed from a finding, a task reason, the doctor cache or the ledger is untrusted text. It
is flattened to one line: runs of CR, LF and tab become one space, then every character of the Unicode
categories Cc, Cf, Cs, Zl and Zp (controls, bidi and zero-width marks, surrogates, line and paragraph
separators) is removed, and the text is cut to 200 characters. In a Markdown line it is escaped as
well: a backslash is put before each of `\\ [ ] ( ) ! * _ ` # ~ |`, and `<` and `>` become `&lt;`
and `&gt;`, so no link, image, emphasis, heading or HTML tag can come out of it. The only free text
the script does not write is the verdict, which the agent adds in the user's language under the marker.
Exit codes: 0 ok, 2 bad input, 5 invalid findings, unreadable or unwritable state, or a broken ledger
(the three files are still written in that case).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import calendar
import json
import math
import os
import re
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from common import paths, read_bounded_json, read_json, write_json_atomic  # noqa: E402
import findings  # noqa: E402
import flows  # noqa: E402
import ledger  # noqa: E402
import secrets_scrub  # noqa: E402
import sarif  # noqa: E402
import state  # noqa: E402
import termtext  # noqa: E402
from findings import Exit, SEVERITIES, emit, is_confirmed, resolve_run  # noqa: E402

TOOL_VERSION = "1.0.0"
MAX_CELL = 200
MAX_BLOCKED = 50                        # blocked origins listed
MAX_CANDIDATE_FILES = 200
MAX_CANDIDATE_BYTES = 32 * 1024 * 1024  # as api-qa reads candidates
MAX_CANDIDATE_DEPTH = 64
VERDICT_MARKER = "<!-- verdict: written by the agent in the user's language -->"
# the noncharacters U+FFFE and U+FFFF (XML cannot carry them); escape sequences, controls and format characters go through `termtext.visible`
_NONCHARS_RE = re.compile("[\ufffe\uffff]+")
_BREAKS_RE = re.compile(r"[\r\n\t]+")
_MARKDOWN_RE = re.compile(r"([\\\[\]()!*_`#~|])")
_STRIPPED_CATEGORIES = frozenset(("Cc", "Cf", "Cs", "Zl", "Zp"))
# the scanners of the "Dynamic scanners" section; every other is static (the mobile ones: `mobsfscan`, `mobsf` and `jadx` read the APK, and are static)
# Plan 5 (the scanner note names are fixed, ruling PF-34): dynamic `inspector conformance mcp-probe cli-run tui-test bats fuzz tg-seams tg-http tg-miniapp telethon tg-relay`;
# static (not listed here) `mcp-lint cli-discover tg-rules`.
# (the plan 4 mobile scanners stay last: the plan 4 test pins the tail)
DYNAMIC_SCANNERS = ("zap", "nuclei", "dalfox", "role-matrix",
                    "inspector", "conformance", "mcp-probe", "cli-run", "tui-test", "bats", "fuzz", "tg-seams", "tg-http", "tg-miniapp", "telethon", "tg-relay",
                    "maestro", "monkey", "traffic")
COVERAGE_EXEMPT = ("role-matrix",)             # scanners whose notes never decide a surface: the other engines of that surface write none
MAX_FAILED_NAMES = 5

HEADINGS: Dict[str, Dict[str, str]] = {
    "en": {
        "title": "Deep QA report", "coverage": "Coverage", "findings": "Findings", "unconfirmed": "Unconfirmed",
        "observations": "Observations", "generated": "Generated tests", "cost": "Cost", "policy": "Policy",
        "none": "none", "yes": "yes", "no": "no", "unknown": "unknown",
        "th_surface": "Surface", "th_detected": "Detected", "th_capability": "Capability", "th_status": "Status",
        "th_reason": "Reason", "th_id": "ID", "th_severity": "Severity", "th_title": "Title", "th_repro": "Repro",
        "th_evidence": "Evidence",
        "st_checked": "checked", "st_blocked": "blocked", "st_failed": "failed", "st_skipped": "skipped",
        "st_not_run": "not run",
        "r_policy": "blocked by policy", "r_not_detected": "not detected",
        "r_no_skill": "no surface skill in this version", "r_not_planned": "not planned",
        "r_not_finished": "not finished",
        "confirmed": "Confirmed", "checked": "Checked", "not_done": "Not done",
        "tokens": "Tokens", "unmeasured": "unmeasured", "spend": "Spend", "confirmed_count": "Confirmed findings",
        "cost_per_bug": "Cost per confirmed bug", "na": "n/a",
        "policy_blocked": "Blocked by policy", "policy_refused": "Refused actions", "policy_denied": "Denied checks",
        "ledger": "Ledger", "ledger_intact": "intact", "ledger_broken": "broken at entry",
        "flows": "Flows", "blocked_origins": "Blocked origins", "scanners": "Static scanners",
        "dynamic_scanners": "Dynamic scanners",
        "th_count": "Flows", "th_origin": "Origin", "th_method": "Method", "th_scanner": "Scanner",
        "th_results": "Results", "th_seconds": "Seconds", "flows_unreadable": "flows.json is unreadable",
        "scan_ran": "ran, exit", "scan_failed": "failed, exit", "scan_refused": "refused, exit", "scan_skipped": "skipped",
        "scan_replay_of": "replay of", "hint_driver_start": "try an API 34 emulator: device.py up --api 34",
        "r_scanners_failed": "every scanner failed:",
        "limit_replay": "limit: a candidate whose request is not a GET cannot be replayed from its evidence in this version, so it is never confirmed and stays unconfirmed",
        "limit_matrix": "role matrix: %d of %d operations have no cells (%d with several path parameters, %d with no owner recorded)",
        "limit_matrix_unreadable": "role matrix could not be read: its cell counts are not shown",
        "redirect_risk": "residual risk, IP-literal redirect: the guard reads command lines, not responses, so only the browser's host-resolver rule and the sandbox network stop a redirect from an allowed host to an IP literal",
        "machines": "Machines", "th_lease": "Lease", "th_kind": "Kind", "th_lifetime": "Lifetime", "th_eur": "EUR", "th_state": "State",
        "lease_deleted": "deleted", "lease_running": "RUNNING", "lease_minutes": "min",
        "lease_running_note": "a rented machine has no deletion entry in the ledger and may still be running and billed: run lease.py sweep, delete it with lease.py delete, and check the provider console",
    },
    "ru": {
        "title": "Отчёт глубокого QA", "coverage": "Покрытие", "findings": "Находки",
        "unconfirmed": "Неподтверждённые", "observations": "Наблюдения", "generated": "Созданные тесты",
        "cost": "Стоимость", "policy": "Политика",
        "none": "нет", "yes": "да", "no": "нет", "unknown": "неизвестно",
        "th_surface": "Поверхность", "th_detected": "Найдена", "th_capability": "Возможность",
        "th_status": "Статус", "th_reason": "Причина", "th_id": "ID", "th_severity": "Серьёзность",
        "th_title": "Название", "th_repro": "Повтор", "th_evidence": "Доказательства",
        "st_checked": "проверено", "st_blocked": "заблокировано", "st_failed": "сбой", "st_skipped": "пропущено",
        "st_not_run": "не запускалось",
        "r_policy": "заблокировано политикой", "r_not_detected": "не обнаружено",
        "r_no_skill": "в этой версии нет навыка для поверхности", "r_not_planned": "не запланировано",
        "r_not_finished": "не завершено",
        "confirmed": "Подтверждено", "checked": "Проверено", "not_done": "Не сделано",
        "tokens": "Токены", "unmeasured": "не измерено", "spend": "Расход", "confirmed_count": "Подтверждённых находок",
        "cost_per_bug": "Стоимость одного подтверждённого бага", "na": "н/д",
        "policy_blocked": "Заблокировано политикой", "policy_refused": "Отклонённые действия",
        "policy_denied": "Отклонённые проверки",
        "ledger": "Журнал", "ledger_intact": "цел", "ledger_broken": "нарушен на записи",
        "flows": "Потоки", "blocked_origins": "Заблокированные источники", "scanners": "Статические сканеры",
        "dynamic_scanners": "Динамические сканеры",
        "th_count": "Потоков", "th_origin": "Источник", "th_method": "Метод", "th_scanner": "Сканер",
        "th_results": "Результатов", "th_seconds": "Секунд", "flows_unreadable": "flows.json не читается",
        "scan_ran": "выполнен, код", "scan_failed": "сбой, код", "scan_refused": "отклонён, код", "scan_skipped": "пропущен",
        "scan_replay_of": "повтор", "hint_driver_start": "попробуйте эмулятор API 34: device.py up --api 34",
        "r_scanners_failed": "все сканеры завершились сбоем:",
        "limit_replay": "ограничение: кандидат, чей запрос не GET, в этой версии нельзя повторить по его доказательствам, поэтому он не подтверждается и остаётся неподтверждённым",
        "limit_matrix": "матрица ролей: у %d из %d операций нет ячеек (%d с несколькими параметрами пути, %d без записанного владельца)",
        "limit_matrix_unreadable": "матрицу ролей не удалось прочитать: числа ячеек не показаны",
        "machines": "Машины", "th_lease": "Аренда", "th_kind": "Вид", "th_lifetime": "Время жизни", "th_eur": "EUR", "th_state": "Состояние",
        "lease_deleted": "удалена", "lease_running": "РАБОТАЕТ", "lease_minutes": "мин",
        "lease_running_note": "у арендованной машины нет записи об удалении в журнале: она может ещё работать и оплачиваться; запустите lease.py sweep, удалите её через lease.py delete и проверьте консоль провайдера",
        "redirect_risk": "остаточный риск, редирект на IP-адрес: охрана читает командные строки, а не ответы, поэтому редирект с разрешённого хоста на IP-адрес останавливают только правило разрешения имён браузера и сеть песочницы",
    },
}


# ---------------------------------------------------------------- untrusted text

def _flat(value: object, limit: int = MAX_CELL) -> str:
    """One line of at most `limit` characters, without any character of the categories Cc, Cf, Cs, Zl, Zp."""
    text = _NONCHARS_RE.sub("", termtext.visible(_BREAKS_RE.sub(" ", value if isinstance(value, str) else "")))
    if not text.isascii():
        text = "".join(c for c in text if unicodedata.category(c) not in _STRIPPED_CATEGORIES)
    text = text.strip()
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _md(value: object) -> str:
    """`_flat` text that is safe inside a Markdown table cell or line.

    A backslash is put before each of `\\ [ ] ( ) ! * _ ` # ~ |`; `<` becomes `&lt;` and `>` becomes `&gt;`."""
    return _MARKDOWN_RE.sub(r"\\\1", _flat(value)).replace("<", "&lt;").replace(">", "&gt;")


# ---------------------------------------------------------------- inputs

def _cache(root: Path, name: str) -> Optional[dict]:
    try:
        data = read_json(paths.cache_dir(root) / name, None)
    except (ValueError, OSError):
        return None
    return data if isinstance(data, dict) else None


def _detected(root: Path) -> Set[str]:
    data = _cache(root, "surfaces.json")
    listed = data.get("surfaces") if data else None
    names = {s.get("surface") for s in listed if isinstance(s, dict)} if isinstance(listed, list) else set()
    return {n for n in names if n in paths.SURFACES} | {"security"}


def _capabilities(root: Path) -> Optional[Dict[str, dict]]:
    """The doctor's capability entries by surface; None when the cache is absent or malformed.

    The doctor reports the security surface as two entries, `security-static` and `security-dynamic`; the report has one
    row for the surface, so they are folded: the surface is as capable as its static half, and `limited` when the dynamic half
    is not ready (the dynamic reason is kept). A cache with a single `security` entry (an older doctor) is read as it is."""
    data = _cache(root, "doctor.json")
    caps = data.get("capabilities") if data else None
    if not isinstance(caps, dict):
        return None
    found = {k: v for k, v in caps.items() if isinstance(v, dict)}
    static, dynamic = found.pop("security-static", None), found.pop("security-dynamic", None)
    if static is not None and "security" not in found:
        folded = dict(static)
        if static.get("status") == "ok" and isinstance(dynamic, dict) and dynamic.get("status") != "ok":
            folded["status"] = "limited"
            folded["reason"] = "dynamic: %s" % dynamic.get("reason") if isinstance(dynamic.get("reason"), str) else "dynamic: not ready"
        found["security"] = folded
    return found


def _good_entries(path: Path, verified: "ledger.VerifyResult") -> List[dict]:
    """The ledger entries before the first break (all of them when the chain is intact)."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    entries = []
    for raw in data.split(b"\n")[:verified.entries]:
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            break
        if isinstance(obj, dict):
            entries.append(obj)
    return entries


def _tasks(plan: Mapping) -> List[dict]:
    return [t for t in plan.get("tasks", []) if isinstance(t, dict) and t.get("surface") in paths.SURFACES
            and isinstance(t.get("id"), str)]


def _number(value: object) -> float:
    """A positive finite number as a float; anything else counts as zero."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
        return float(value)
    return 0.0


# ---------------------------------------------------------------- machines

LEASE_EVENTS = ("lease.created", "lease.deleted")


def _stamp(value: object) -> Optional[float]:
    try:
        return float(calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ"))) if isinstance(value, str) else None
    except ValueError:
        return None


def _machines(entries: List[dict]) -> List[Dict[str, object]]:
    """One row per rented machine of the run, from its `lease.created` and `lease.deleted` ledger entries: id, kind, minutes it lived (None while
    it has no deletion entry), EUR (what the deletion entry says it cost, else what the creation reserved) and whether it is `running`."""
    rows: Dict[str, Dict[str, object]] = {}
    for e in entries:
        event = e.get("event")
        if event not in LEASE_EVENTS:
            continue
        detail = e.get("detail") if isinstance(e.get("detail"), dict) else {}
        raw = detail.get("lease")
        key = raw if isinstance(raw, str) and paths.ID_RE.fullmatch(raw) else "(unnamed %s)" % e.get("seq")
        row = rows.setdefault(key, {"id": key, "kind": _flat(detail.get("kind"), 40) or "-", "created": None, "deleted": None, "eur": 0.0})
        if event == "lease.created":
            row["created"] = _stamp(e.get("ts"))
            row["eur"] = _number(e.get("eur"))
        else:
            row["deleted"] = _stamp(e.get("ts"))
            row["eur"] = _number(e.get("eur"))
    for row in rows.values():
        created, deleted = row["created"], row["deleted"]
        row["running"] = deleted is None
        row["minutes"] = None if deleted is None or created is None else max(0, int(round((deleted - created) / 60.0)))   # type: ignore[operator]
    return list(rows.values())


# ---------------------------------------------------------------- coverage

def _scanner_note(entry: Mapping) -> Optional[Tuple[str, Mapping]]:
    """`(scanner, detail)` of a ledger entry that is a scanner's note, else None."""
    detail = entry.get("detail")
    if entry.get("event") != "note" or not isinstance(detail, dict) or not isinstance(detail.get("scanner"), str):
        return None
    return detail["scanner"], detail


def _failed_scanners(entries: List[dict], surface: str) -> List[str]:
    """The scanners of `surface` when none of them produced a result and at least one failed or was refused, else `[]`.

    The notes counted are the ones written on `surface` (the ledger entry's own surface), one per scanner: the latest, so a scan
    that failed and was run again counts as it ended. A note that is `skipped` (the scanner did not apply or was not installed)
    and a replay (`"replay": true`: it re-checks one candidate, it is not a scan of the surface) decide nothing. A note without a
    `status` is one written before the field existed and counts as a run. The role matrix (`COVERAGE_EXEMPT`) is one check among
    the API engines (Schemathesis, CATS, Hurl), which write no notes yet, so its failure cannot say that "every scanner" of the
    `api` surface failed: it keeps its row under Dynamic scanners and decides nothing here."""
    latest: Dict[str, str] = {}
    for entry in entries:
        found = _scanner_note(entry)
        if found is None or entry.get("surface") != surface:
            continue
        name, detail = found
        if "skipped" in detail or detail.get("replay") is True or name in COVERAGE_EXEMPT:
            continue
        latest[name] = detail.get("status") if isinstance(detail.get("status"), str) else "ran"
    if not latest or any(status not in ("failed", "refused") for status in latest.values()):
        return []
    return sorted(latest)


def _coverage(root: Path, plan: Mapping, entries: List[dict], text: Mapping[str, str]) -> List[Dict[str, str]]:
    detected = _detected(root)
    caps = _capabilities(root)
    refused = {e.get("surface") for e in entries if e.get("event") == "blocked_by_policy"}
    tasks = _tasks(plan)
    rows = []
    for surface in paths.SURFACES:
        mine = [t for t in tasks if t["surface"] == surface]
        cap = (caps or {}).get(surface, {})
        status = cap.get("status")
        row = {"surface": surface, "detected": text["yes"] if surface in detected else text["no"],
               "capability": status if status in ("ok", "limited", "unavailable") else text["unknown"]}
        done = any(t.get("status") == "done" for t in mine)
        if done:
            names = _failed_scanners(entries, surface)
            if names:       # the task is done, but no scanner of the surface produced a result: that is no check
                shown = ", ".join(_flat(n, 40) for n in names[:MAX_FAILED_NAMES]) + (", ..." if len(names) > MAX_FAILED_NAMES else "")
                row["status"], row["reason"] = "failed", "%s %s" % (text["r_scanners_failed"], shown)
            else:
                row["status"], row["reason"] = "checked", ""
        elif surface in refused:
            row["status"], row["reason"] = "blocked", text["r_policy"]
        else:
            row["status"], row["reason"] = "not_run", ""
            for code in ("blocked", "failed", "skipped"):
                hit = next((t for t in mine if t.get("status") == code), None)
                if hit is not None:
                    row["status"], row["reason"] = code, _flat(hit.get("reason"))
                    break
            if row["status"] == "not_run":
                if surface not in detected:
                    row["reason"] = text["r_not_detected"]
                elif status == "unavailable" and isinstance(cap.get("reason"), str) and cap["reason"].strip():
                    row["reason"] = _flat(cap["reason"])
                elif caps is None or cap.get("skill_installed") is not True:
                    row["reason"] = text["r_no_skill"]
                else:
                    row["reason"] = text["r_not_finished"] if mine else text["r_not_planned"]
        rows.append(row)
    return rows


# ---------------------------------------------------------------- flows, blocked origins, scanners

def _flow_counts(run: Path) -> Optional[Dict[str, int]]:
    """Flows by status; None when flows.json is not a flows document."""
    try:
        doc = flows.load(run)
    except (ValueError, OSError):
        return None
    counts: Dict[str, int] = {}
    for flow in doc["flows"]:
        counts[flow["status"]] = counts.get(flow["status"], 0) + 1
    return {status: counts[status] for status in flows.STATUSES if status in counts}


def _blocked_origins(run: Path) -> List[Tuple[str, str]]:
    """The (origin, method) pairs the browser requests were blocked on, from `candidates/web-*.json`.

    Files that are links, too large, too deep or not JSON are left out; the pairs are masked, sorted,
    de-duplicated and cut to MAX_BLOCKED."""
    folder = run / "candidates"
    if not folder.is_dir() or folder.is_symlink():
        return []
    found = set()
    for path in sorted(folder.glob("web-*.json"))[:MAX_CANDIDATE_FILES]:
        if path.is_symlink() or not path.is_file():
            continue
        try:
            doc = read_bounded_json(path, MAX_CANDIDATE_BYTES, MAX_CANDIDATE_DEPTH)
        except (ValueError, OSError):
            continue
        listed = doc.get("blocked") if isinstance(doc, dict) else None
        for item in listed if isinstance(listed, list) else []:
            if isinstance(item, dict) and isinstance(item.get("origin"), str):
                method = item.get("method")
                found.add((secrets_scrub.scrub(item["origin"]), secrets_scrub.scrub(method) if isinstance(method, str) else ""))
    return sorted(found)[:MAX_BLOCKED]


def _scanner_rows(entries: List[dict], text: Mapping[str, str], dynamic: bool) -> List[Tuple[str, str, str, str]]:
    """One row per ledger `note` that names a scanner: name, outcome, results, seconds. `dynamic` picks the notes of `DYNAMIC_SCANNERS`
    (a replay shows as `replay of <scanner>`), else every other scanner's."""
    rows = []
    for e in entries:
        found = _scanner_note(e)
        if found is None or (found[0] in DYNAMIC_SCANNERS) != dynamic:
            continue
        name, detail = found
        if detail.get("replay") is True:
            name = "%s %s" % (text["scan_replay_of"], name)
        if "skipped" in detail:
            rows.append((name, "%s: %s" % (text["scan_skipped"], detail["skipped"]), "-", "-"))
            continue
        status = detail.get("status")
        if status in ("failed", "refused"):         # it did not scan: no results figure, and the reason after the exit code
            reason = detail.get("error")
            outcome = "%s %s" % (text["scan_failed" if status == "failed" else "scan_refused"], detail.get("exit"))
            if isinstance(reason, str) and reason:
                outcome += ": " + reason
            if detail.get("hint") == "driver-start":        # the one hint a note carries: a code, so that every language shows it in its own words
                outcome += " (%s)" % text["hint_driver_start"]
            rows.append((name, outcome, "-", str(detail.get("seconds", "-"))))
            continue
        outcome = "%s %s" % (text["scan_ran"], detail.get("exit"))
        rows.append((name, outcome, str(detail.get("results", "-")), str(detail.get("seconds", "-"))))
    return rows


def _matrix_limit(run: Optional[Path], text: Mapping[str, str]) -> Optional[str]:
    """The line about the role matrix's operations without cells, from the run's own matrix; None when the run has none."""
    if run is None or not (run / "api" / "matrix" / "matrix.json").exists():
        return None
    try:
        found = _role_matrix().coverage(_role_matrix().load(run))
        total, without, several = int(found["operations"]), int(found["without_cells_total"]), int(found["multi_parameter"])
    except Exception:                       # a matrix the report cannot read is said so; it never stops the report
        return text["limit_matrix_unreadable"]
    return text["limit_matrix"] % (without, total, several, without - several)


def _role_matrix():
    """The api skill's matrix module, imported only when a run has a matrix (the report does not need the API engines otherwise)."""
    folder = str(Path(__file__).resolve().parents[2] / "api-qa" / "scripts")
    if folder not in sys.path:
        sys.path.append(folder)                 # last: it must never shadow a deep-qa module that a later import looks for
    import role_matrix
    return role_matrix


def _scan_cell(value: object) -> str:
    return _md(value if isinstance(value, str) else str(value))


# ---------------------------------------------------------------- Markdown

def _severity_key(f: Mapping) -> Tuple[int, str]:
    return SEVERITIES.index(f["severity"]), f["id"]


def _repro(f: Mapping) -> str:
    r = f["reproductions"]
    return "%d/%d" % (r["passed"], r["attempts"])


def _line(f: Mapping) -> str:
    return "- %s [%s] %s: %s (%s)" % (f["id"], f["severity"], f["surface"], _md(f["title"]), _repro(f))


def _render(run_id: str, rows: List[Dict[str, str]], found: List[dict], entries: List[dict],
            verified: "ledger.VerifyResult", text: Mapping[str, str], run: Optional[Path] = None) -> str:
    confirmed = sorted((f for f in found if is_confirmed(f)), key=_severity_key)
    unconfirmed = [f for f in found if f["kind"] in ("bug", "security") and f["status"] != "muted"
                   and not is_confirmed(f)]
    observations = [f for f in found if f["kind"] == "observation" and f["status"] != "muted"]
    none = text["none"]

    counts = ["%d %s" % (sum(1 for f in confirmed if f["severity"] == s), s) for s in SEVERITIES
              if any(f["severity"] == s for f in confirmed)]
    checked = [r["surface"] for r in rows if r["status"] == "checked"]
    not_done = [r["surface"] for r in rows if r["status"] in ("blocked", "failed", "skipped")]
    summary = "%s: %s. %s: %d. %s: %s. %s: %s." % (
        text["confirmed"], ", ".join(counts) or none, text["observations"], len(observations),
        text["checked"], ", ".join(checked) or none, text["not_done"], ", ".join(not_done) or none)

    out = ["# %s %s" % (text["title"], run_id), "", VERDICT_MARKER, summary, "", "## " + text["coverage"], "",
           "| %s |" % " | ".join(text["th_" + k] for k in ("surface", "detected", "capability", "status", "reason")),
           "|---|---|---|---|---|"]
    for r in rows:
        out.append("| %s | %s | %s | %s | %s |" % (r["surface"], r["detected"], r["capability"],
                                                   text["st_" + r["status"]], _md(r["reason"])))
    out += ["", "- " + text["redirect_risk"]]

    counts_by_status = _flow_counts(run) if run is not None else {}
    out += ["", "## " + text["flows"], ""]
    if counts_by_status is None:
        out.append(text["flows_unreadable"])
    elif counts_by_status:
        out += ["| %s | %s |" % (text["th_status"], text["th_count"]), "|---|---|"]
        out += ["| %s | %d |" % (_md(status), n) for status, n in counts_by_status.items()]
    else:
        out.append(none)

    blocked = _blocked_origins(run) if run is not None else []
    out += ["", "## " + text["blocked_origins"], ""]
    if blocked:
        out += ["| %s | %s |" % (text["th_origin"], text["th_method"]), "|---|---|"]
        out += ["| %s | %s |" % (_md(origin), _md(method)) for origin, method in blocked]
    else:
        out.append(none)

    for heading, dynamic in (("scanners", False), ("dynamic_scanners", True)):
        scanners = _scanner_rows(entries, text, dynamic)
        out += ["", "## " + text[heading], ""]
        if scanners:
            out += ["| %s | %s | %s | %s |" % tuple(text["th_" + k] for k in ("scanner", "status", "results", "seconds")),
                    "|---|---|---|---|"]
            out += ["| %s |" % " | ".join(_scan_cell(c) for c in row) for row in scanners]
        else:
            out.append(none)
        if dynamic:                                  # what a dynamic run cannot see past, stated whether or not a scanner ran
            limits = [text["limit_replay"], _matrix_limit(run, text)]
            out += [""] + ["- " + line for line in limits if line is not None]

    out += ["", "## " + text["findings"], ""]
    if confirmed:
        out += ["| %s |" % " | ".join(text["th_" + k] for k in ("id", "severity", "surface", "title", "repro", "evidence")),
                "|---|---|---|---|---|---|"]
        for f in confirmed:
            links = ", ".join("[%s](%s)" % (p, p) for p in f.get("evidence", []))
            out.append("| %s | %s | %s | %s | %s | %s |" % (f["id"], f["severity"], f["surface"], _md(f["title"]),
                                                           _repro(f), links))
    else:
        out.append(none)
    out += ["", "## " + text["unconfirmed"], ""] + ([_line(f) for f in unconfirmed] or [none])
    out += ["", "## " + text["observations"], ""] + ([_line(f) for f in observations] or [none])

    generated = []
    for e in entries:
        if e.get("event") == "test.generated":
            detail = e.get("detail")
            path = detail.get("path") if isinstance(detail, dict) else None
            generated.append("- %s: %s" % (_md(e.get("surface")) or "-",
                                          _md(path) if isinstance(path, str) and path.strip() else "(no path)"))
    out += ["", "## " + text["generated"], ""] + (generated or [none])

    machines = _machines(entries)
    if machines:
        out += ["", "## " + text["machines"], "",
                "| %s |" % " | ".join(text["th_" + k] for k in ("lease", "kind", "lifetime", "eur", "state")), "|---|---|---|---|---|"]
        for m in machines:
            life = text["lease_running"] if m["running"] else ("%d %s" % (m["minutes"], text["lease_minutes"]) if m["minutes"] is not None else text["unknown"])
            out.append("| %s | %s | %s | %.2f | %s |" % (_md(m["id"]), _md(m["kind"]), life, m["eur"],
                                                         text["lease_running"] if m["running"] else text["lease_deleted"]))
        if any(m["running"] for m in machines):
            out += ["", "- " + text["lease_running_note"]]

    tokens = sum(int(_number(e.get("tokens"))) for e in entries)
    shown_tokens = "%d" % tokens if tokens > 0 else text["unmeasured"]               # tokens nobody logged are not 0 (g125)
    usd = sum(_number(e.get("usd")) for e in entries)
    eur = sum(_number(e.get("eur")) for e in entries if e.get("event") not in LEASE_EVENTS) + sum(m["eur"] for m in machines)   # type: ignore[misc]
    per_bug = "USD %.2f" % (usd / len(confirmed)) if confirmed else text["na"]
    out += ["", "## " + text["cost"], "", "- %s: %s" % (text["tokens"], shown_tokens),
            "- %s: USD %.2f / EUR %.2f" % (text["spend"], usd, eur),
            "- %s: %d" % (text["confirmed_count"], len(confirmed)),
            "- %s: %s" % (text["cost_per_bug"], per_bug)]

    def count(event: str) -> int:
        return sum(1 for e in entries if e.get("event") == event)

    denied = sum(1 for e in entries if e.get("event") == "action.check" and e.get("verdict") == "deny")
    out += ["", "## " + text["policy"], "", "- %s: %d" % (text["policy_blocked"], count("blocked_by_policy")),
            "- %s: %d" % (text["policy_refused"], count("action.refused")),
            "- %s: %d" % (text["policy_denied"], denied)]
    state_text = text["ledger_intact"] if verified.ok else "%s %s" % (text["ledger_broken"], verified.bad_seq)
    out += ["", "%s: %s" % (text["ledger"], state_text), ""]
    return "\n".join(out)


# ---------------------------------------------------------------- JUnit

def junit_xml(plan: dict, findings: List[dict]) -> str:
    """One testsuite per surface, one testcase per task; a confirmed finding is a failure that never vanishes."""
    tasks = _tasks(plan)
    root = ET.Element("testsuites")
    totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    for surface in paths.SURFACES:
        suite = ET.SubElement(root, "testsuite", {"name": "deep-qa." + surface})
        cases: List[Tuple[ET.Element, bool]] = []
        for task in (t for t in tasks if t["surface"] == surface):
            case = ET.SubElement(suite, "testcase", {"classname": surface, "name": _flat(task["id"])})
            status, reason = task.get("status"), _flat(task.get("reason"))
            if status in ("skipped", "blocked"):
                ET.SubElement(case, "skipped", {"message": reason})
            elif status == "failed":
                ET.SubElement(case, "error", {"message": reason})
            elif status != "done":
                ET.SubElement(case, "skipped", {"message": "not finished"})
            cases.append((case, status == "done"))
        mine = sorted((f for f in findings if f.get("surface") == surface and is_confirmed(f)), key=_severity_key)
        if mine:
            target = next((case for case, done in cases if done), None)
            if target is None:
                target = ET.SubElement(suite, "testcase", {"classname": surface, "name": "findings"})
            for f in mine:
                failure = ET.SubElement(target, "failure", {"message": _flat("%s %s" % (f["id"], f["title"])),
                                                            "type": f["severity"]})
                failure.text = _flat(f["title"])
        counts = {"tests": len(suite.findall("testcase")), "failures": len(suite.findall(".//failure")),
                  "errors": len(suite.findall(".//error")), "skipped": len(suite.findall(".//skipped"))}
        for key, value in counts.items():
            suite.set(key, str(value))
            totals[key] += value
    for key, value in totals.items():
        root.set(key, str(value))
    ET.indent(root)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


# ---------------------------------------------------------------- build

def _write_text(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _build(root: Path, run_id: str, lang: str) -> Tuple[Dict[str, str], "ledger.VerifyResult"]:
    with secrets_scrub.active(root):
        return _build_scrubbed(root, run_id, lang)


def _build_scrubbed(root: Path, run_id: str, lang: str) -> Tuple[Dict[str, str], "ledger.VerifyResult"]:
    run = paths.run_dir(root, run_id)
    text = HEADINGS.get(lang, HEADINGS["en"])
    plan = state.load_plan(run)
    found = findings.load(run)
    ledger_path = run / "ledger.jsonl"
    verified = ledger.verify(ledger_path)
    entries = _good_entries(ledger_path, verified)
    report = _render(run_id, _coverage(root, plan, entries, text), found, entries, verified, text, run)
    document = secrets_scrub.scrub_json(sarif.findings_to_sarif(found, tool_version=TOOL_VERSION))
    junit = secrets_scrub.scrub_values(junit_xml(plan, found))
    report = secrets_scrub.scrub_values(report)         # a finding stored before a role got its value still loses it here

    (run / "junit").mkdir(exist_ok=True)
    _write_text(run / "report.md", report)
    write_json_atomic(run / "findings.sarif", document)
    _write_text(run / "junit" / "deep-qa.xml", junit)
    base = "%s/runs/%s" % (paths.STATE_DIR, run_id)
    return {"report": base + "/report.md", "sarif": base + "/findings.sarif",
            "junit": base + "/junit/deep-qa.xml"}, verified


def build(root: Path, run_id: str, *, lang: str = "en") -> dict:
    """Write the three outputs of a run; returns their paths relative to `root`. An invalid findings file
    stops before anything is written (ValueError); a broken ledger is reported in the report, not raised."""
    return _build(Path(root), run_id, lang)[0]


# ---------------------------------------------------------------- CLI

def cmd_build(args: argparse.Namespace) -> int:
    root, _ = resolve_run(args)
    written, verified = _build(root, args.run, args.lang)
    emit(written)
    if not verified.ok:
        raise Exit(5, "the ledger is broken (%s); the report was written without the entries after the break"
                   % verified.message)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="report.py", description="deep-qa run report, SARIF and JUnit")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("build", help="write report.md, findings.sarif and junit/deep-qa.xml of a run")
    p.add_argument("--run", required=True)
    p.add_argument("--lang", default="en", help="heading language: en or ru (anything else falls back to en)")
    p.set_defaults(func=cmd_build)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    try:
        return int(args.func(args))
    except Exit as exc:
        if exc.message:
            sys.stderr.write("report: %s\n" % exc.message)
        return exc.code
    except OSError as exc:
        sys.stderr.write("report: cannot read or write state: %s\n" % type(exc).__name__)
        return 5
    except (ValueError, RuntimeError) as exc:
        sys.stderr.write("report: cannot build the report: %s\n" % exc)
        return 5


if __name__ == "__main__":
    sys.exit(main())
