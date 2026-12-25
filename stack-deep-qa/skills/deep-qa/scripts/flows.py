"""The user flows of one run: `<run>/flows.json` is `{"schema": "deep-qa/flows@1", "flows": [...]}`.

A flow is `{id, surface, role, risk, class, title, steps: [{node, action, data}], status, result, spec}`. Every
step names a node of the app model, and `data` carries no credential value: a `${VAR}` reference is the way to
name one. The `spec` of an `android` or `ios` flow is its Maestro file, `mobile/flows/<name>.yaml` in the run folder
(the name is the one a report calls the flow by); the `spec` of a `telegram` flow is its flow file, `telegram/flows/<name>.yaml` in the run folder; the `spec` of any other flow is a relative path as before.
Flows are listed by their highest risk first. Writes hold a lock and replace the file atomically.
Exit codes: 0 ok, 2 usage or a flow that is refused, 5 unreadable or invalid state.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import re
from pathlib import Path
from typing import Callable, List, Optional, Sequence

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import app_model  # noqa: E402
from app_model import Exit, RISKS, risk_rank  # noqa: E402
from common import loads_bounded, paths, read_json, write_json_atomic  # noqa: E402
from locking import LockTimeout, locked  # noqa: E402
from masking import mask_text, mask_text_keep_refs  # noqa: E402
from targets import CLASSES  # noqa: E402

SCHEMA = "deep-qa/flows@1"
FLOWS_FILE = "flows.json"
STATUSES = ("planned", "running", "passed", "failed", "blocked", "skipped")
RISK_ORDER = RISKS
MAX_FLOWS = 2000
MAX_STEPS = 200
MAX_TEXT = 300
MAX_ARGUMENT = 65536
FLOW_KEYS = frozenset(("id", "surface", "role", "risk", "class", "title", "steps", "status", "result", "spec"))
_ROLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
MOBILE_SURFACES = ("android", "ios")
MOBILE_SPEC_RE = re.compile(r"mobile/flows/([a-z0-9][a-z0-9._-]{0,62})\.yaml")
TELEGRAM_SPEC_RE = re.compile(r"telegram/flows/([a-z0-9][a-z0-9._-]{0,62})\.yaml")


def flows_file(run_dir: Path) -> Path:
    return Path(run_dir) / FLOWS_FILE


def _well_formed(flow: object) -> bool:
    """Whether a stored flow has every field the commands read; `_check_flow` checks the values of a new one."""
    if not isinstance(flow, dict):
        return False
    steps = flow.get("steps")
    return (isinstance(flow.get("id"), str) and flow.get("surface") in paths.SURFACES and flow.get("class") in CLASSES
            and isinstance(flow.get("role"), str) and isinstance(flow.get("title"), str)
            and isinstance(flow.get("risk"), list) and all(r in RISKS for r in flow["risk"])
            and flow.get("status") in STATUSES and isinstance(steps, list)
            and all(isinstance(s, dict) and isinstance(s.get("node"), str) for s in steps))


def load(run_dir: Path) -> dict:
    """The run's flows document; an empty one when there is none; ValueError when the file is not one."""
    data = read_json(flows_file(run_dir), None)
    if data is None:
        return {"schema": SCHEMA, "flows": []}
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("flows"), list):
        raise ValueError("flows.json is not %s" % SCHEMA)
    for flow in data["flows"]:
        if not _well_formed(flow):
            raise ValueError("flows.json holds a flow that is not valid")
    return data


def _update(run_dir: Path, change: Callable[[dict], None]) -> None:
    with locked(flows_file(run_dir)):
        doc = load(run_dir)
        change(doc)
        write_json_atomic(flows_file(run_dir), doc)


def _text(value: object, label: str, limit: int = MAX_TEXT, required: bool = True) -> Optional[str]:
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value.strip()):
        raise Exit(2, "%s is text" % label)
    return mask_text(value)[:limit]


def _spec_path(value: object, surface: Optional[str] = None) -> Optional[str]:
    """The spec of a flow, or None for none. A mobile flow's is `mobile/flows/<name>.yaml`, a telegram flow's `telegram/flows/<name>.yaml`, the name a flow id may be; any other is a relative path."""
    if value is None:
        return None
    if (not isinstance(value, str) or not value or len(value) > MAX_TEXT or value.startswith("/") or "\\" in value
            or ":" in value or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or any(part in ("", "..") for part in value.split("/"))):
        raise Exit(2, "a spec is a relative path inside the run, without '..'")
    if surface in MOBILE_SURFACES:
        found = MOBILE_SPEC_RE.fullmatch(value)
        if found is None or ".." in found.group(1):
            raise Exit(2, "the spec of a %s flow is mobile/flows/<name>.yaml, the name in lower-case letters, digits, '.', '_' and '-'" % surface)
    if surface == "telegram":
        found = TELEGRAM_SPEC_RE.fullmatch(value)
        if found is None or ".." in found.group(1):
            raise Exit(2, "the spec of a telegram flow is telegram/flows/<name>.yaml, the name in lower-case letters, digits, '.', '_' and '-'")
    return value


def _check_flow(raw: dict, nodes: dict, taken: set) -> dict:
    unknown = sorted(set(raw) - FLOW_KEYS)
    if unknown:
        raise Exit(2, "unknown flow field %s" % ", ".join(mask_text(k)[:40] for k in unknown))
    fid = raw.get("id")
    if not isinstance(fid, str) or paths.FLOW_RE.fullmatch(fid) is None:
        raise Exit(2, "invalid flow id")
    if fid in taken:
        raise Exit(2, "flow %s exists" % fid)
    if raw.get("surface") not in paths.SURFACES:
        raise Exit(2, "surface must be one of %s" % ", ".join(paths.SURFACES))
    if raw.get("class") not in CLASSES:
        raise Exit(2, "class must be one of %s" % ", ".join(CLASSES))
    role = raw.get("role")
    if not isinstance(role, str) or _ROLE_RE.fullmatch(role) is None:
        raise Exit(2, "role is a short name of letters, digits, '.', '_' and '-': got %s" % json.dumps(mask_text(str(role))[:40]))
    risk = raw.get("risk", [])
    if not isinstance(risk, list):
        raise Exit(2, "risk is a list of %s" % ", ".join(RISKS))
    for word in risk:
        if word not in RISKS:
            raise Exit(2, "risk word %s is not one of %s" % (json.dumps(mask_text(str(word))[:40]), ", ".join(RISKS)))
    steps_in = raw.get("steps")
    if not isinstance(steps_in, list) or not 1 <= len(steps_in) <= MAX_STEPS:
        raise Exit(2, "a flow has 1 to %d steps" % MAX_STEPS)
    steps = []
    for i, step in enumerate(steps_in, 1):                         # steps are counted from 1, the way a person reads them
        if not isinstance(step, dict) or set(step) - {"node", "action", "data"}:
            raise Exit(2, "step %d is {node, action, data}" % i)
        if step.get("node") not in nodes:
            named = step.get("node")
            raise Exit(2, "step %d names the node %s, which is not in the app model (add it with app_model.py add --node-file or an importer first)"
                       % (i, json.dumps(mask_text(named if isinstance(named, str) else repr(named))[:80])))
        data = step.get("data")
        shown = json.dumps(data)
        if mask_text_keep_refs(shown) != shown:
            raise Exit(2, "step %d: data holds a secret value; write a ${VAR} reference instead" % i)
        steps.append({"node": step["node"], "action": _text(step.get("action"), "action", 100), "data": data})
    status = raw.get("status", "planned")
    if status not in STATUSES:
        raise Exit(2, "status must be one of %s" % ", ".join(STATUSES))
    return {"id": fid, "surface": raw["surface"], "role": role, "risk": sorted(set(risk), key=RISKS.index),
            "class": raw["class"], "title": _text(raw.get("title"), "title"), "steps": steps, "status": status,
            "result": _text(raw.get("result"), "result", required=False), "spec": _spec_path(raw.get("spec"), raw["surface"])}


def _root(args: argparse.Namespace) -> Path:
    return app_model._root(args)


def _json_argument(text: str, label: str = "--flow") -> dict:
    if len(text) > MAX_ARGUMENT:
        raise Exit(2, "%s is longer than %d characters" % (label, MAX_ARGUMENT))
    try:
        value = loads_bounded(text)
    except ValueError as exc:
        raise Exit(2, "%s is not valid JSON: %s" % (label, exc))
    if not isinstance(value, dict):
        raise Exit(2, "%s is a JSON object" % label)
    return value


def _json_file(path: str) -> dict:
    """The JSON object in `path`, read as at most MAX_ARGUMENT bytes of UTF-8: the way to pass text that came from a page."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_ARGUMENT + 1)
    except OSError:
        raise Exit(2, "cannot read --file") from None
    if len(data) > MAX_ARGUMENT:
        raise Exit(2, "--file is longer than %d bytes" % MAX_ARGUMENT)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Exit(2, "--file is not UTF-8") from None
    return _json_argument(text, "--file")


def cmd_add(args: argparse.Namespace) -> int:
    root = _root(args)
    run_dir = app_model.need_run(root, args.run)
    raw = _json_file(args.file) if args.file is not None else _json_argument(args.flow)
    nodes = app_model.load(root)["nodes"]
    added: List[dict] = []

    def change(doc: dict) -> None:
        if len(doc["flows"]) >= MAX_FLOWS:
            raise Exit(2, "a run holds at most %d flows" % MAX_FLOWS)
        flow = _check_flow(raw, nodes, {f["id"] for f in doc["flows"]})
        doc["flows"].append(flow)
        added.append(flow)

    _update(run_dir, change)
    sys.stdout.write(json.dumps({"id": added[0]["id"]}) + "\n")
    return 0


def ordered(flows: Sequence[dict]) -> List[dict]:
    """Highest risk first (a flow without risk last), then by id."""
    return sorted(flows, key=lambda f: (risk_rank(f["risk"]), f["id"]))


def cmd_list(args: argparse.Namespace) -> int:
    root = _root(args)
    chosen = ordered(load(app_model.need_run(root, args.run))["flows"])
    if args.status is not None:
        chosen = [f for f in chosen if f["status"] == args.status]
    if args.json:
        sys.stdout.write(json.dumps(chosen, indent=2) + "\n")
        return 0
    for f in chosen:
        sys.stdout.write("%-24s %-8s %-18s %-9s %s\n" % (f["id"], f["status"], ",".join(f["risk"]) or "-", f["class"],
                                                         f["title"]))
    return 0


def cmd_set(args: argparse.Namespace) -> int:
    root = _root(args)
    run_dir = app_model.need_run(root, args.run)
    if args.status not in STATUSES:
        raise Exit(2, "status must be one of %s" % ", ".join(STATUSES))
    result = _text(args.result, "result", required=False)

    def change(doc: dict) -> None:
        for flow in doc["flows"]:
            if flow["id"] == args.flow:
                spec = _spec_path(args.spec, flow["surface"])             # judged by the flow's own surface, before anything is changed
                flow["status"] = args.status
                if result is not None:
                    flow["result"] = result
                if spec is not None:
                    flow["spec"] = spec
                return
        raise Exit(2, "no such flow")

    _update(run_dir, change)
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    root = _root(args)
    for flow in load(app_model.need_run(root, args.run))["flows"]:
        if flow["id"] == args.flow:
            sys.stdout.write(json.dumps(flow, indent=2) + "\n")
            return 0
    raise Exit(2, "no such flow")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="flows.py", description="The user flows of a run.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("add", help="add a flow; its steps must name nodes of the app model")
    p.add_argument("--run", required=True)
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--flow", help="the flow as a JSON object (never build it from text of a page or a target)")
    source.add_argument("--file", help="a file holding the flow as a JSON object (write it with a file tool)")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("list", help="the flows, highest risk first")
    p.add_argument("--run", required=True)
    p.add_argument("--status", choices=STATUSES)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("set", help="set the status of a flow, and optionally its result and spec")
    p.add_argument("--run", required=True)
    p.add_argument("--flow", required=True)
    p.add_argument("--status", required=True, help="one of %s" % ", ".join(STATUSES))
    p.add_argument("--result", help="a finding id, or `spec defect: <short reason>` when the spec was wrong (set the status to blocked: the report counts it under blocked)")
    p.add_argument("--spec", help="a path relative to runs/<run>/web/project/, e.g. specs/<flow>.spec.ts; for an android or ios flow "
                   "mobile/flows/<name>.yaml and for a telegram flow telegram/flows/<name>.yaml in the run folder")
    p.set_defaults(func=cmd_set)

    p = sub.add_parser("show", help="print one flow")
    p.add_argument("--run", required=True)
    p.add_argument("--flow", required=True)
    p.set_defaults(func=cmd_show)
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
            sys.stderr.write("flows: %s\n" % mask_text(exc.message)[:500])
        return exc.code
    except (paths.StateDirError, LockTimeout, ValueError) as exc:
        sys.stderr.write("flows: %s\n" % mask_text(str(exc))[:500])
        return 5
    except OSError as exc:
        sys.stderr.write("flows: cannot read or write state: %s\n" % type(exc).__name__)
        return 5


if __name__ == "__main__":
    sys.exit(main())
