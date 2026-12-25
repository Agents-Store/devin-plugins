"""The human-approved baseline behind the rug-pull rule: what an MCP server's tools, prompts and resources looked like when a person said "this is right".

`accept --run R [--name N] --yes` writes `.deep-qa/mcp-baseline/<name>.json` (`schema: deep-qa/mcp-baseline@1`, `tools: {name: sha256}`, the same for prompts and resources, `spec_revision`)
from the inventory of run R. It is the one command here that writes into the project, so `--yes` is the human's own decision and the hook asks for it (`guard.CONSENT`); without it
the command prints what it would write, and exits 3. `--yes` belongs to `accept` alone: `mcp_baseline.py --yes` and `mcp_baseline.py --yes accept` do not parse. A first baseline and an
adoption of a changed listing are the same command; the plan it prints shows what changed (`added`, `removed`, `changed`), so the decision is made on that.

An inventory that is not complete (a list that stopped, a file that is missing or unreadable) is refused: a baseline taken from half a listing would approve the half. `show` prints
the stored baseline; `diff` compares it with the inventory of a run and writes nothing. `mcp_lint.py scan` reads the baseline and turns a changed hash into a `rug-pull` candidate.

This script starts no process and opens no socket. It is not an importer (it writes into the project, outside any run), so it has no entry in `tools.IMPORTER_PATHS`.

Exit codes: 0 ok, 2 usage, 3 needs `--yes`, 4 refused (an incomplete inventory, nothing to accept, or no baseline to `show` or `diff`: `diff` first prints `{"name", "baseline": null, "first": true}`), 5 bad state.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import paths, write_json_atomic  # noqa: E402
import mcp_lint  # noqa: E402
import secrets_scrub  # noqa: E402


class Exit(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _say(payload: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")


def _folder(root: Path) -> Path:
    """`.deep-qa/mcp-baseline/`, which must be a real folder when it exists (a link would take the baseline out of the project)."""
    folder = paths.state_dir(root) / mcp_lint.BASELINE_DIR
    if folder.is_symlink() or (folder.exists() and not folder.is_dir()):
        raise Exit(5, "%s is not a plain folder" % folder.relative_to(root))
    return folder


def _inventory(root: Path, run: str, name: Optional[str]) -> Dict[str, Any]:
    run_dir = paths.run_dir(root, run)
    if not run_dir.is_dir():
        raise Exit(2, "no such run: %s" % run)
    folder = run_dir / "mcp"
    listing, failed, files, era = mcp_lint.read_inventory(folder)
    chosen = name or mcp_lint.server_name(run_dir)
    if chosen is None:
        raise Exit(2, "no name for the baseline: pass --name (the run has no endpoint.json and no server name)")
    mcp_lint.baseline_path(root, chosen)                      # ValueError (a usage error) for a name that is not a plain word
    return {"listing": listing, "failed": failed, "files": files, "era": era, "name": chosen, "run_dir": run_dir}


def _complete(found: Dict[str, Any]) -> None:
    if not found["files"]:
        raise Exit(4, "the run has no inventory: run mcp_cmd.py inventory first")
    if found["failed"]:
        first = found["failed"][0]
        raise Exit(4, "the inventory is not complete (%s: %s): a baseline taken from part of a listing would approve the part" % (first["source"], first["why"]))


def cmd_accept(args: argparse.Namespace) -> int:
    root = args.root_path
    found = _inventory(root, args.run, args.name)
    _complete(found)
    name = found["name"]
    try:
        previous = mcp_lint.read_baseline(root, name)
    except ValueError as exc:
        raise Exit(5, str(exc))
    document = mcp_lint.baseline_of(mcp_lint.masked_listing(found["listing"]), spec_revision=found["era"].get("spec_revision"), server=name, run=args.run)
    diff = mcp_lint.compare(previous, document) if previous is not None else None
    plan = {"name": name, "path": str(mcp_lint.baseline_path(root, name).relative_to(root)), "tools": len(document["tools"]), "prompts": len(document["prompts"]),
            "resources": len(document["resources"]), "spec_revision": document["spec_revision"], "first": previous is None, "diff": diff}
    if not args.yes:
        _say(dict(plan, needs="--yes"))
        raise Exit(3, "accept needs --yes, after the human agreed that this listing is right: it writes %s" % plan["path"])
    folder = _folder(root)
    folder.mkdir(parents=True, exist_ok=True)
    write_json_atomic(mcp_lint.baseline_path(root, name), document)
    _say(dict(plan, written=True))
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    root = args.root_path
    name = args.name or (mcp_lint.server_name(paths.run_dir(root, args.run)) if args.run else None)
    if name is None:
        raise Exit(2, "pass --name, or --run of a run that has an endpoint")
    try:
        document = mcp_lint.read_baseline(root, name)
    except ValueError as exc:
        raise Exit(5, str(exc))
    if document is None:
        raise Exit(4, "no baseline named %s: mcp_baseline.py accept --run R --yes writes one" % name)
    _say({"name": name, "server": document.get("server"), "run": document.get("run"), "spec_revision": document.get("spec_revision"), "tools": document["tools"],
          "prompts": document.get("prompts", {}), "resources": document.get("resources", {})})
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    root = args.root_path
    found = _inventory(root, args.run, args.name)
    try:
        previous = mcp_lint.read_baseline(root, found["name"])
    except ValueError as exc:
        raise Exit(5, str(exc))
    if previous is None:
        _say({"name": found["name"], "baseline": None, "first": True})                    # stdout says it is a first run: the exit stays 4, so a script that checks it is not surprised
        raise Exit(4, "no baseline named %s: nothing to compare (a first run reports no rug pull); mcp_baseline.py accept --run R --yes writes one" % found["name"])
    diff = mcp_lint.compare(previous, mcp_lint.baseline_of(mcp_lint.masked_listing(found["listing"])))
    _say({"name": found["name"], "complete": not found["failed"], "failed_runs": found["failed"], **diff})
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mcp_baseline.py", allow_abbrev=False, description="The human-approved baseline of an MCP server's listing (the rug-pull rule's reference).")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("accept", help="write the baseline from a run's inventory (needs --yes)", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--name", metavar="NAME", help="the baseline's name (default: the target's name in the scope)")
    p.add_argument("--yes", action="store_true", help="the human agreed that this listing is right")
    p.set_defaults(func=cmd_accept)
    p = sub.add_parser("show", help="print the stored baseline", allow_abbrev=False)
    p.add_argument("--run")
    p.add_argument("--name", metavar="NAME")
    p.set_defaults(func=cmd_show)
    p = sub.add_parser("diff", help="compare a run's inventory with the baseline; writes nothing", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--name", metavar="NAME")
    p.set_defaults(func=cmd_diff)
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
    except Exit as exc:
        sys.stderr.write("%s\n" % exc)
        return exc.code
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
