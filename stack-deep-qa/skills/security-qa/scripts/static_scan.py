"""Static security scanners: eight open-source tools run in containers without a network, over a read-only copy of the project.

The tools are Opengrep (SAST, with our own rules), OSV-Scanner and Trivy (dependencies and misconfiguration), Syft
(an SBOM), zizmor (GitHub Actions workflows), Betterleaks and TruffleHog (secrets), and mobsfscan (mobile SAST, run only for a project
with an Android or iOS surface: it runs in the `python-slim` image with its hash-pinned virtual environment mounted read-only, and
`mobsec_cmd.py mobsfscan` runs it on a folder of the run, such as jadx's output). None of them touches a target,
so none needs a scope. Every container runs as `provision.docker_argv` builds it: `--network none`, a read-only root,
no capabilities, the project mounted `:ro` at `/src`, one folder mounted `:rw` at `/out`. The one networked run is
`update-db`: it downloads the vulnerability databases of Trivy and OSV-Scanner into `DEEP_QA_TOOLS_DIR`, and needs the
human's `--yes`; the scans then read those databases offline.

What a scanner wrote never goes to the run folder as it is. Each scanner writes into a private folder outside the
project (mode 0700, removed when the scan ends, even on failure), and `scrub_secrets` copies from there into
`runs/<run>/evidence/security/<tool>/`: SARIF loses every `snippet`, `contextRegion`, fix and logical location and
has its message texts masked; TruffleHog rows are rebuilt from an allowlist, so `Raw`, `RawV2`, `Redacted`,
`ExtraData`, `StructuredData` and `SecretParts` can never come through. A scanner that fails leaves nothing in evidence.

Every scanner container carries the run label (`deep-qa.run=<run>`), so `sandbox.py status` lists it and `down` removes it;
a scan that the runner stops at its timeout (exit 124) removes the containers of its run at once. (Static scans do not go through
`qa_guard.py run`: it needs a target and a scope, and these touch none.)

`run` prints `{"run", "scanners", "failed"}`: `failed` lists the tools whose row is `failed` (an exit 137 is named a kill for memory, 124 a timeout) and each
has a stderr line that says which command to run again; the exit code stays 0 (the rows carry the verdict). A scan that ran adds `files_in_scope`, and Opengrep
`rules` and `files_scanned`, TruffleHog `chunks_scanned` and `bytes_scanned`, to its row and note, so that "ran, 0 results" says how much it read. Trivy runs
`--scanners vuln,misconfig`: licences are not scanned.

Each scanner leaves one ledger `note`: `{"scanner", "status", "exit", "results", "seconds"}` (`status` is `ran`, or `failed`
for an exit outside 0 and 1 or a missing report file: a failed scan counts as not run, keeps nothing in evidence and has an
`error` with the masked reason), or `{"scanner", "skipped"}` with the reason when it is not installed. Exit codes: 0 done, 2 usage, 3 needs `--yes`, 4 a tool, image or database is
missing or a download failed, 5 bad state, 124, 125, 126, 127 as the runner reports them.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import html
import json
import os
import re
import shutil
import stat
import time
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import image_present, loads_bounded, paths, read_bounded_json, write_json_atomic  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
from masking import mask_text  # noqa: E402
import secrets_scrub  # noqa: E402
import provision  # noqa: E402
import sandbox  # noqa: E402
from provision import Mount  # noqa: E402
from secret_file import private_dir  # noqa: E402

SCANNERS = ("opengrep", "osv-scanner", "syft", "trivy", "zizmor", "betterleaks", "trufflehog", "mobsfscan")
SKILL_DIR = _HERE.parent
RULES_DIR = SKILL_DIR / "assets" / "opengrep"
EVIDENCE = ("evidence", "security")
MAX_OUTPUT_BYTES = 64 * 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024
MAX_DEPTH = 64
MAX_ROWS = 200000
TIMEOUTS = {"opengrep": 1800.0}
DEFAULT_TIMEOUT = 900.0
UPDATE_TIMEOUT = 1800.0
# a tool whose report is its standard output: `run` writes what it printed into the raw folder under this name
STDOUT_REPORTS = {"zizmor": "zizmor.sarif", "trufflehog": "trufflehog.ndjson"}
# the file each scanner always writes when it ran; TruffleHog prints nothing when it found nothing, so none is expected of it
REPORT_FILES = {"opengrep": "opengrep.sarif", "osv-scanner": "osv.sarif", "syft": "sbom.cdx.json", "trivy": "trivy.sarif",
                "zizmor": "zizmor.sarif", "betterleaks": "betterleaks.sarif", "trufflehog": None, "mobsfscan": "mobsfscan.sarif"}
# what each tool needs from the project, and the folder of the vulnerability database it reads
LOCKFILES = frozenset((
    "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb", "Pipfile.lock",
    "poetry.lock", "uv.lock", "pdm.lock", "requirements.txt", "go.mod", "go.sum", "Cargo.lock", "Gemfile.lock",
    "composer.lock", "gradle.lockfile", "packages.lock.json", "mix.lock", "pubspec.lock"))
SKIP_DIRS = frozenset(("node_modules", ".git", ".deep-qa", ".venv", "venv", "vendor", "dist", "build", "__pycache__"))
MAX_WALK_ENTRIES = 20000
MAX_WALK_DEPTH = 6
# what the scan record keeps of a tool's own summary (F17, A1): Opengrep's `Ran N rules on M files` and TruffleHog's `finished scanning` line
_OPENGREP_SUMMARY = re.compile(r"(?:Ran\s+[0-9]{1,9}\s+rules?\s+on|Scanned)\s+([0-9]{1,9})\s+files?", re.I | re.ASCII)
_TRUFFLEHOG_COUNT = {"chunks": re.compile(r"\bchunks\W{1,3}([0-9]{1,15})(?![0-9])", re.ASCII), "bytes": re.compile(r"\bbytes\W{1,3}([0-9]{1,15})(?![0-9])", re.ASCII)}
DB_DIR = {"trivy": "trivy-db", "osv-scanner": "osv-db"}
NEEDS_LOCKFILE = ("osv-scanner", "syft", "trivy")
# SARIF keys that can hold the matched text, a fix that quotes it, or file contents; dropped wherever they occur
DROP_KEYS = frozenset(("snippet", "contextRegion", "fixes", "insertedContent", "logicalLocations", "contents"))
MASKED_TEXT_HOLDERS = frozenset(("message", "shortDescription", "fullDescription", "help"))
# the only TruffleHog fields that are kept
TRUFFLEHOG_KEEP = ("SourceType", "SourceName", "DetectorType", "DetectorName", "DetectorDescription", "DecoderName",
                   "Verified")

# MobSF's report is read as a document of this schema only after it was reduced here: `reduce_mobsf` keeps a closed list of sections and fields
MOBSF_SCHEMA = "deep-qa/mobsf-report@1"
MOBSF_RAW = "mobsf.report.json"                  # what `mobsec_cmd.py mobsf` writes into its private folder
MOBSF_EVIDENCE = "mobsf.json"                    # what `scrub_dir` keeps
MOBSFSCAN_VENV = ".venv"                         # inside the install of the `mobsfscan` lock entry
CONTAINER_VENV = "/venv"
SYSTEM_PATH = "/usr/local/bin:/usr/bin:/bin"                  # what the python and Debian images need of their own PATH: no system-administration folder

RUNNER = provision.RUNNER            # patchable, as in provision.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)


def _warn(text: str) -> None:
    sys.stderr.write("%s\n" % text)


# ---------------------------------------------------------------- the container commands

def _image_tool(name: str) -> str:
    """The lock entry whose image runs the scanner: Opengrep is a release binary that runs in the Debian image, mobsfscan a Python
    package that runs in the `python-slim` image."""
    return {"opengrep": "debian-slim", "mobsfscan": provision.FORWARDER_TOOL}.get(name, name)


def _container_env(name: str, lock: Optional[dict] = None) -> Dict[str, str]:
    """Constants that go into the container: `HOME` is a writable folder (the root is read-only, and a user without
    a passwd entry gets `/`), and each tool's own switch that turns its update check or its network off. A tool whose lock entry has a `home`
    gets that memory folder as `HOME` from `provision.docker_argv`, and is not given `/tmp` here: the second `-e HOME` would win ."""
    env: Dict[str, str] = {}
    if lock is None or "home" not in lock["tools"].get(name, {}):
        env["HOME"] = "/tmp"
    if name == "mobsfscan":
        env.update(_mobsfscan_env(lock))
    if name == "osv-scanner":
        env["OSV_SCANNER_LOCAL_DB_CACHE_DIRECTORY"] = "/db"
    if name == "syft":
        env["SYFT_CHECK_FOR_APP_UPDATE"] = "false"
    return env


def _mobsfscan_env(lock: Optional[dict]) -> Dict[str, str]:
    """What the mobsfscan container reads: the virtual environment's `site-packages` on `PYTHONPATH` and its `bin` first on `PATH` (mobsfscan finds
    Semgrep by name, and the pinned one is the one in that folder), and Semgrep's own switches against metrics and version checks."""
    version = lock["tools"]["mobsfscan"]["python"] if lock is not None else "3.12"
    env = {"PYTHONPATH": "%s/lib/python%s/site-packages" % (CONTAINER_VENV, version),
           "PATH": "%s/bin:%s" % (CONTAINER_VENV, SYSTEM_PATH)}
    env.update({key: value for key, value in provision.TELEMETRY_OFF.items() if key.startswith("SEMGREP_")})
    return env


def _with_env(argv: List[str], ref: str, env: Mapping[str, str]) -> List[str]:
    """`argv` with `-e NAME=value` pairs for the constants of `env` in front of the image reference."""
    at = argv.index(ref)
    pairs: List[str] = []
    for key in sorted(env):
        pairs += ["-e", "%s=%s" % (key, env[key])]
    return argv[:at] + pairs + argv[at:]


def _run_docker(tool: str, args: Sequence[str], *, lock: dict, mounts: Sequence[Mount], env: Mapping[str, str],
                network: str = "none", entrypoint: Optional[str] = None, run: Optional[str] = None,
                tmpfs: Sequence[str] = (), profile: Optional[str] = None) -> List[str]:
    """The `docker run` command; with `run` the container carries the run label, so `sandbox.py status` lists it and `down`
    (or a timed-out scan) removes it. `profile` is the lock entry that shapes the container when it is not `tool`'s own."""
    argv = provision.docker_argv(tool, args, lock=lock, network=network, mounts=mounts, entrypoint=entrypoint,
                                 labels={sandbox.LABEL: run} if run else None, tmpfs=tmpfs, profile=profile)
    return _with_env(argv, provision.image_ref(tool, lock), env)


def _rule_files() -> List[Path]:
    return sorted(RULES_DIR.glob("*.json"))


def scanner_argv(name: str, *, root: Path, out: Path, lock: dict, environ: Mapping[str, str],
                 run: Optional[str] = None) -> List[str]:
    """The `docker run` command of one scanner: no network, a read-only root, `root` at `/src` read-only, `out` at
    `/out` read-write. Nothing here needs the tool to be installed; `run` checks that."""
    if name not in SCANNERS:
        raise ValueError("unknown scanner %r: one of %s" % (name, ", ".join(SCANNERS)))
    mounts = [Mount(Path(root), "/src", "ro"), Mount(Path(out), "/out", "rw")]
    entrypoint: Optional[str] = None
    if name == "opengrep":
        # Opengrep 2.1.0 reads a rule file given by name, but `--config <folder>` takes `.yaml` and `.yml` files only
        # (Rule_file.is_valid_rule_filename), so each of our `.json` rules is a `--config` of its own. It has no
        # `--metrics` flag and never contacts a server.
        mounts += [Mount(provision.install_dir("opengrep", lock, environ), "/tools/opengrep", "ro"),
                   Mount(RULES_DIR, "/rules", "ro")]
        args: List[str] = ["/tools/opengrep/opengrep", "scan"]
        for rule in _rule_files():
            args += ["--config", "/rules/%s" % rule.name]
        args += ["--sarif", "-o", "/out/opengrep.sarif", "/src"]
    elif name == "osv-scanner":
        mounts.append(Mount(provision.tools_dir(environ) / DB_DIR[name], "/db", "ro"))
        args = ["scan", "source", "-r", "--offline", "--format", "sarif", "--output-file", "/out/osv.sarif", "/src"]
    elif name == "syft":
        args = ["scan", "dir:/src", "-o", "cyclonedx-json=/out/sbom.cdx.json"]
    elif name == "trivy":
        # `vuln,misconfig` and no `license`: a licence is no security finding, and the importer cannot tell its rows from advisories
        mounts.append(Mount(provision.tools_dir(environ) / DB_DIR[name], "/cache", "ro"))
        args = ["fs", "--scanners", "vuln,misconfig", "--format", "sarif", "-o", "/out/trivy.sarif",
                "--cache-dir", "/cache", "--skip-db-update", "--skip-java-db-update", "--skip-check-update",
                "--offline-scan", "--disable-telemetry", "--skip-version-check", "/src"]
    elif name == "zizmor":
        # the whole project, not its workflows folder: zizmor writes each file's path relative to the input it was given, so
        # `/src/.github/workflows` would name the file `ci.yml` and lose where it is (it finds the workflows itself)
        args = ["--offline", "--format", "sarif", "/src"]
    elif name == "mobsfscan":
        # The hash-pinned virtual environment is mounted read-only; Python is the image's own (`python3 -m mobsfscan`, because the environment's
        # scripts name the interpreter by a host path), and the environment's `bin` is first on PATH so that the pinned Semgrep is the one found. Semgrep
        # writes its settings and log to the memory folder `home`. mobsfscan exits 1 for a finding unless `--no-fail`: a crash is told apart by the
        # missing report file instead.
        mounts.append(Mount(provision.install_dir("mobsfscan", lock, environ) / MOBSFSCAN_VENV, CONTAINER_VENV, "ro"))
        entrypoint = "python3"
        args = ["-B", "-m", "mobsfscan", "--sarif", "-o", "/out/mobsfscan.sarif", "--no-fail", "/src"]
    elif name == "betterleaks":
        # `--redact=100` hides the value in the findings the report is built from; `scrub_secrets` does not rely on it
        args = ["dir", "/src", "--report-format", "sarif", "--report-path", "/out/betterleaks.sarif", "--no-banner",
                "--redact=100"]
    else:
        # the image's own entrypoint is a bash wrapper that runs its last argument through `bash -c`: bypass it
        entrypoint = "trufflehog"
        args = ["filesystem", "/src", "--json", "--no-verification", "--no-update"]
    # The project's own `.deep-qa/` (runs, raw tool output, evidence) is the plugin's state, not the project's code: an empty
    # memory folder hides it from the scanner. Only when it exists: the engine cannot create a mount point inside a
    # read-only mount (a live check), and a project without the folder has nothing to hide.
    hidden = ["/src/%s" % paths.STATE_DIR] if (Path(root) / paths.STATE_DIR).is_dir() else []
    return _run_docker(_image_tool(name), args, lock=lock, mounts=mounts, env=_container_env(name, lock),
                       entrypoint=entrypoint, run=run, tmpfs=hidden, profile=name)


# ---------------------------------------------------------------- scrubbing what a scanner wrote

def _scrub_node(node: object) -> object:
    if isinstance(node, dict):
        out: Dict[str, object] = {}
        for key, value in node.items():
            if key in DROP_KEYS:
                continue
            if key in MASKED_TEXT_HOLDERS and isinstance(value, dict):
                value = {k: secrets_scrub.scrub(v) if k in ("text", "markdown") and isinstance(v, str) else v
                         for k, v in value.items()}
            out[key] = _scrub_node(value)
        return out
    if isinstance(node, list):
        return [_scrub_node(item) for item in node]
    return node


def _scrub_sarif(path: Path, dest: Path, name: Optional[str] = None) -> int:
    document = read_bounded_json(path, MAX_OUTPUT_BYTES, MAX_DEPTH)
    if not isinstance(document, dict) or not isinstance(document.get("runs"), list):
        raise ValueError("%s is not a SARIF document with a runs list" % path.name)
    clean = secrets_scrub.scrub_json(_scrub_node(document))          # every other string loses a role's secret value too
    write_json_atomic(dest / (name or path.name), clean)
    return sum(len(run["results"]) for run in clean["runs"]  # type: ignore[index]
               if isinstance(run, dict) and isinstance(run.get("results"), list))


def _trufflehog_row(row: object) -> Optional[dict]:
    """The allowlisted copy of one TruffleHog result, or None when it is not a result with a detector and a file."""
    if not isinstance(row, dict) or not isinstance(row.get("DetectorName"), str):
        return None
    data = row.get("SourceMetadata")
    data = data.get("Data") if isinstance(data, dict) else None
    where = data.get("Filesystem") if isinstance(data, dict) else None
    file, line = (where.get("file"), where.get("line")) if isinstance(where, dict) else (None, None)
    if not isinstance(file, str):
        return None
    has_line = isinstance(line, int) and not isinstance(line, bool)      # TruffleHog leaves out a zero or unknown line
    kept: Dict[str, object] = {}
    for key in TRUFFLEHOG_KEEP:
        value = row.get(key)
        if isinstance(value, str):
            kept[key] = secrets_scrub.scrub(value)
        elif isinstance(value, (bool, int)):
            kept[key] = value
    location: Dict[str, object] = {"file": file}
    if has_line:
        location["line"] = line
    kept["SourceMetadata"] = {"Data": {"Filesystem": location}}
    return kept


def _scrub_trufflehog(path: Path, dest: Path) -> Tuple[int, int]:
    with open(str(path), "rb") as handle:
        data = handle.read(MAX_OUTPUT_BYTES + 1)
    lines = data[:MAX_OUTPUT_BYTES].split(b"\n")
    if len(data) > MAX_OUTPUT_BYTES:
        lines = lines[:-1]                                  # the last line was cut: it is not a whole row
    rows: List[str] = []
    skipped = 1 if len(data) > MAX_OUTPUT_BYTES else 0
    for raw in lines:
        if not raw.strip():
            continue
        try:
            if len(raw) > MAX_LINE_BYTES or len(rows) >= MAX_ROWS:
                raise ValueError("too large")
            row = _trufflehog_row(loads_bounded(raw.decode("utf-8"), MAX_DEPTH))
        except (ValueError, UnicodeDecodeError):
            row = None
        if row is None:
            skipped += 1
            continue
        rows.append(json.dumps(row, sort_keys=True, separators=(",", ":")))
    if rows:
        (dest / path.name).write_text("\n".join(rows) + "\n", encoding="utf-8")
    return len(rows), skipped


def _copy_sbom(path: Path, dest: Path) -> int:
    document = read_bounded_json(path, MAX_OUTPUT_BYTES, MAX_DEPTH)
    components = document.get("components") if isinstance(document, dict) else None
    if not isinstance(components, list):
        raise ValueError("%s is not a CycloneDX document" % path.name)
    text = Path(path).read_text(encoding="utf-8")
    (dest / path.name).write_text(secrets_scrub.scrub_values(text), encoding="utf-8")
    return len(components)


# ---------------------------------------------------------------- MobSF's report: a closed list of what is kept

MOBSF_MAX_FINDINGS = 5000
MOBSF_MAX_FILES = 50                                 # files named by one rule
MOBSF_MAX_LINES = 20                                 # lines named in one file
MOBSF_SEVERITY = {"high": "high", "critical": "critical", "warning": "medium", "medium": "medium", "info": "low", "low": "low"}
# the sections of the report that become findings; everything else (the strings, URLs, e-mail addresses, Firebase URLs, the secrets the scan
# found in code, the trackers, the permissions' texts, the store listing, the app's own icon and screenshots) is dropped, and only the number of
# possible secrets is kept: a secret that a tool found in an app is the app's, and the report must not become a second copy of it
MOBSF_APP_KEYS = ("app_name", "package_name", "bundle_id", "version_name", "version_code", "version", "build", "sha256", "target_sdk", "min_sdk",
                  "max_sdk", "min_os_version", "platform")
_MOBSF_MASTG = re.compile(r"MASTG-TEST-[0-9]{4}", re.ASCII)
_MOBSF_CWE = re.compile(r"CWE-?([0-9]{1,6})(?![0-9])", re.I | re.ASCII)
_MOBSF_LINE = re.compile(r"[0-9]{1,7}", re.ASCII)
_MOBSF_PLATFORM = re.compile(r"[a-z]{2,10}", re.ASCII)


def _mtext(value: object, limit: int) -> str:
    """One string of the report, masked on its decoded text: JSON has decoded it already (a `\\u002d` is a hyphen here), and MobSF's strings are HTML,
    so the entities are decoded too (`&quot;`, `&#x2d;`, `&amp;#45;`, up to three layers) and the value pass and the shape pass run on that
    text as well: a value spelled with entities is found, and the string is kept in its decoded form only when that found one. One line, at most
    `limit` characters."""
    if not isinstance(value, str):
        return ""
    text = secrets_scrub.scrub(value)
    plain = text
    for _layer in range(3):
        decoded = html.unescape(plain)
        if decoded == plain:
            break
        plain = decoded
    if plain != text:
        masked = secrets_scrub.scrub(plain)
        if masked != plain:
            text = masked
    return " ".join(text.split())[:limit]


def _mdict(value: object) -> Dict[str, object]:
    return value if isinstance(value, dict) else {}


def _mlist(value: object) -> List[object]:
    return value if isinstance(value, list) else []


def _mlines(value: object) -> List[int]:
    """The line numbers MobSF writes for a file (`"12,40"` or `"12"`), at most `MOBSF_MAX_LINES` of them."""
    found: List[int] = []
    if isinstance(value, str):
        for part in value.split(",")[:MOBSF_MAX_LINES * 4]:
            part = part.strip()
            if _MOBSF_LINE.fullmatch(part) and int(part) > 0 and int(part) not in found:
                found.append(int(part))
    return sorted(found)[:MOBSF_MAX_LINES]


def _mobsf_meta(metadata: Dict[str, object]) -> Dict[str, object]:
    """The `cwe`, `masvs` and `mastg` of one rule's metadata (the MASTG id only when some text of it names one)."""
    out: Dict[str, object] = {}
    cwe = _MOBSF_CWE.search(metadata.get("cwe")) if isinstance(metadata.get("cwe"), str) else None
    if cwe:
        out["cwe"] = "CWE-%d" % int(cwe.group(1))
    masvs = _mtext(metadata.get("masvs"), 60)
    if masvs:
        out["masvs"] = masvs
    for value in metadata.values():
        found = _MOBSF_MASTG.search(value) if isinstance(value, str) else None
        if found:
            out["mastg"] = found.group(0)
            break
    return out


def _mobsf_rules(section: object, name: str) -> List[Dict[str, object]]:
    """The findings of a rule table: `{rule: {files: {path: "12,40"}, metadata: {description, severity, cwe, masvs, ...}}}` (`code_analysis` of an
    Android report keeps it under `findings`)."""
    table = _mdict(section)
    if isinstance(table.get("findings"), dict):
        table = _mdict(table.get("findings"))
    out: List[Dict[str, object]] = []
    for rule, body in list(table.items())[:MOBSF_MAX_FINDINGS]:
        body = _mdict(body)
        metadata = _mdict(body.get("metadata"))
        severity = MOBSF_SEVERITY.get(str(metadata.get("severity", "")).lower())
        if severity is None or not isinstance(rule, str):
            continue                                # `good`, `secure`, `hotspot` and anything unknown are no finding
        files = []
        for path, lines in list(_mdict(body.get("files")).items())[:MOBSF_MAX_FILES]:
            shown = _mtext(path, 300)
            if shown:
                files.append({"file": shown, "lines": _mlines(lines)})
        item: Dict[str, object] = {"section": name, "rule": _mtext(rule, 100) or "-", "severity": severity,
                                   "description": _mtext(metadata.get("description"), 500), "files": files}
        item.update(_mobsf_meta(metadata))
        out.append(item)
    return out


def _mobsf_list(entries: object, name: str, rule: str, text: str, where: str) -> List[Dict[str, object]]:
    """The findings of a list section: manifest findings, network findings and ATS findings are lists of objects."""
    out: List[Dict[str, object]] = []
    for entry in _mlist(entries)[:MOBSF_MAX_FINDINGS]:
        entry = _mdict(entry)
        severity = MOBSF_SEVERITY.get(str(entry.get("severity", "")).lower())
        if severity is None:
            continue
        label = entry.get(rule)
        scope = entry.get("scope")
        if not isinstance(label, str):
            label = scope[0] if isinstance(scope, list) and scope and isinstance(scope[0], str) else name
        title = _mtext(entry.get(text), 300) or _mtext(label, 300)
        component = entry.get("name") if isinstance(entry.get("name"), str) else where
        out.append({"section": name, "rule": _mtext(label, 100) or name, "severity": severity,
                    "description": _mtext(entry.get("description"), 500) or title, "files": [{"file": _mtext(component, 300) or where, "lines": []}]})
    return out


def _mobsf_certificate(entries: object) -> List[Dict[str, object]]:
    """The certificate findings are lists `[severity, title, description]`."""
    out: List[Dict[str, object]] = []
    for entry in _mlist(entries)[:MOBSF_MAX_FINDINGS]:
        if not isinstance(entry, list) or len(entry) < 2 or not isinstance(entry[0], str):
            continue
        severity = MOBSF_SEVERITY.get(entry[0].lower())
        if severity is None:
            continue
        title = _mtext(entry[1], 100) or "certificate"
        out.append({"section": "certificate_analysis", "rule": title, "severity": severity,
                    "description": _mtext(entry[2], 500) if len(entry) > 2 else title, "files": [{"file": "certificate", "lines": []}]})
    return out


def reduce_mobsf(document: object) -> Dict[str, object]:
    """The evidence document of one MobSF report (`MOBSF_SCHEMA`): the app's identity, the findings of the sections named above (each with its
    rule, a normalised severity, a masked description, CWE, MASVS and MASTG ids when MobSF gives them, and the files and lines), and a count of
    what was dropped. Every string is masked by value and by shape on its decoded text. ValueError for a document that is not a report."""
    report = _mdict(document)
    if not report or not any(key in report for key in ("code_analysis", "android_api", "manifest_analysis", "network_security",
                                                      "certificate_analysis", "ats_analysis", "package_name", "bundle_id")):
        raise ValueError("not a MobSF report")
    app: Dict[str, object] = {}
    for key in MOBSF_APP_KEYS:
        value = report.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            app[key] = value
        elif isinstance(value, str) and (key != "platform" or _MOBSF_PLATFORM.fullmatch(value)):
            app[key] = _mtext(value, 100)
    found: List[Dict[str, object]] = []
    found += _mobsf_rules(report.get("code_analysis"), "code_analysis")
    found += _mobsf_rules(report.get("android_api"), "android_api")
    found += _mobsf_list(_mdict(report.get("manifest_analysis")).get("manifest_findings"), "manifest_analysis", "rule", "title", "AndroidManifest.xml")
    found += _mobsf_list(_mdict(report.get("network_security")).get("network_findings"), "network_security", "scope", "description", "network_security_config")
    found += _mobsf_certificate(_mdict(report.get("certificate_analysis")).get("certificate_findings"))
    found += _mobsf_list(_mdict(report.get("ats_analysis")).get("ats_findings"), "ats_analysis", "issue", "issue", "Info.plist")
    secrets = report.get("secrets")
    dropped = {"possible_secrets": len(secrets) if isinstance(secrets, (list, dict)) else 0,
               "findings_over_limit": max(0, len(found) - MOBSF_MAX_FINDINGS)}
    return {"schema": MOBSF_SCHEMA, "app": app, "findings": found[:MOBSF_MAX_FINDINGS], "dropped": dropped}


def _scrub_mobsf(path: Path, dest: Path) -> int:
    document = read_bounded_json(path, MAX_OUTPUT_BYTES, MAX_DEPTH)
    clean = secrets_scrub.scrub_json(reduce_mobsf(document))          # every string once more by value, keys included
    write_json_atomic(dest / MOBSF_EVIDENCE, clean)
    return len(clean["findings"])  # type: ignore[arg-type]


def scrub_dir(tool: str, raw_dir: Path, dest: Path, root: Optional[Path] = None,
              environ: Optional[Mapping[str, str]] = None, rename: Optional[Mapping[str, str]] = None) -> Tuple[int, int]:
    """Copy what `tool` wrote into `raw_dir` to `dest`, without anything that can hold a secret value (MobSF's report, `mobsf.report.json` of the tool
    `mobsf`, is reduced to a closed list of fields first: `reduce_mobsf`): returns
    `(results kept, files or rows skipped)`. A file that is a link, too large, too deep or not what its name says is
    skipped; nothing of it is copied. The secret values of the project are hidden in the copy: pass its `root` (and the
    `environ` the `${VAR}` of its roles are read from, default the process's), or call inside `secrets_scrub.active(root)`
    (`NoProject` otherwise). `rename` maps a raw SARIF file name to the name it is kept under (`{"mobsfscan.sarif": "mobsfscan-1.sarif"}`), so that
    a second report of one tool sits beside the first; no mapping keeps every name."""
    if root is not None:
        with secrets_scrub.active(root, environ):
            return scrub_dir(tool, raw_dir, dest, rename=rename)
    secrets_scrub.require_project()
    raw_dir = Path(raw_dir)
    kept = skipped = 0
    created = False
    for path in sorted(raw_dir.iterdir()):
        if path.is_symlink() or not path.is_file():
            skipped += 1
            continue
        if not created:
            os.makedirs(str(dest), mode=0o755, exist_ok=True)
            created = True
        try:
            if tool == "mobsf" and path.name == MOBSF_RAW:
                kept += _scrub_mobsf(path, dest)
            elif path.suffix == ".sarif":
                kept += _scrub_sarif(path, dest, (rename or {}).get(path.name))
            elif path.suffix == ".ndjson":
                count, bad = _scrub_trufflehog(path, dest)
                kept, skipped = kept + count, skipped + bad
            elif path.name.endswith(".cdx.json"):
                kept += _copy_sbom(path, dest)
            else:
                skipped += 1
        except (ValueError, OSError):
            skipped += 1
    return kept, skipped


def scrub_secrets(tool: str, raw_dir: Path, dest: Path) -> int:
    """`scrub_dir` for a caller that only wants the number of results kept."""
    return scrub_dir(tool, raw_dir, dest)[0]


# ---------------------------------------------------------------- what applies

def find_lockfile(root: Path) -> Optional[str]:
    """The first lockfile of a supported ecosystem in the project (relative path), looking at most six folders deep
    and at 20000 entries, and never inside a dependency or state folder."""
    root = Path(root)
    seen = 0
    for folder, dirs, files in os.walk(str(root)):
        depth = len(Path(folder).relative_to(root).parts)
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS) if depth < MAX_WALK_DEPTH else []
        for name in sorted(files):
            seen += 1
            if name in LOCKFILES:
                return (Path(folder) / name).relative_to(root).as_posix()
        seen += len(dirs)
        if seen > MAX_WALK_ENTRIES:
            return None
    return None


def _holds_workflow(folder: Path) -> bool:
    try:
        return folder.is_dir() and any(p.suffix in (".yml", ".yaml") for p in folder.iterdir())
    except OSError:
        return False


def find_workflows(root: Path) -> Optional[str]:
    """The first `.github/workflows` folder of the project that holds a `.yml` or `.yaml` file (relative path): the project's own first, then the walk of
    `find_lockfile` (six folders deep, 20000 entries, never inside a dependency or state folder), so that a project of several packages is found too."""
    root = Path(root)
    if _holds_workflow(root / ".github" / "workflows"):
        return ".github/workflows"
    seen = 0
    for folder, dirs, files in os.walk(str(root)):
        depth = len(Path(folder).relative_to(root).parts)
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS) if depth < MAX_WALK_DEPTH else []
        here = Path(folder)
        if here.name == "workflows" and here.parent.name == ".github" and any(Path(n).suffix in (".yml", ".yaml") for n in files):
            return here.relative_to(root).as_posix()
        seen += len(files) + len(dirs)
        if seen > MAX_WALK_ENTRIES:
            return None
    return None


def has_workflows(root: Path) -> bool:
    return find_workflows(root) is not None


def scope_files(folder: Path) -> Optional[int]:
    """The number of regular files a scanner can read in `folder` (links and special files are not counted), never looking inside a dependency or state
    folder, or None once the walk passed `MAX_WALK_ENTRIES` entries: a count that was cut is no count. It tells how much a clean scan covered."""
    folder = Path(folder)
    seen = count = 0
    for here, dirs, files in os.walk(str(folder)):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        seen += len(files) + len(dirs)
        if seen > MAX_WALK_ENTRIES:
            return None
        for name in files:
            try:
                if stat.S_ISREG(os.lstat(os.path.join(here, name)).st_mode):
                    count += 1
            except OSError:
                continue
    return count


def mobile_surfaces(root: Path) -> List[str]:
    """The mobile surfaces (`android`, `ios`) of the project: what `detect.py --write` cached for it, else a fresh `detect.detect` (at most four folders
    deep, as the detector is). Empty when the project has none."""
    import detect                                                       # the detector is a deep-qa script: imported where it is used
    found: object = None
    try:
        paths.check_state_dir(root)
        found = read_bounded_json(paths.cache_dir(root) / "surfaces.json", MAX_OUTPUT_BYTES, MAX_DEPTH)
    except (paths.StateDirError, ValueError, OSError):
        found = None
    if not isinstance(found, dict) or not isinstance(found.get("surfaces"), list):
        try:
            found = detect.detect(root)
        except (OSError, ValueError):
            return []
    names = {e.get("surface") for e in found["surfaces"] if isinstance(e, dict)}  # type: ignore[index]
    return [surface for surface in ("android", "ios") if surface in names]


def _plan_has_no_device_step(run_dir: Optional[Path]) -> bool:
    """True when the run's plan (`plan.json`, the one source this reads; `scope.yml` names targets, not surfaces) has at least one task and none of them is
    on the `android` or `ios` surface. No run folder, no readable plan or a plan without tasks (a run just started) is False: nothing is ruled out."""
    if run_dir is None:
        return False
    import state                                                                # a deep-qa script, imported where it is used
    try:
        tasks = state.load_plan(Path(run_dir))["tasks"]
    except (ValueError, OSError):
        return False
    surfaces = {task.get("surface") for task in tasks if isinstance(task, dict)}
    return bool(tasks) and not surfaces & {"android", "ios"}


def applies(name: str, root: Path, run_dir: Optional[Path] = None) -> Tuple[bool, str]:
    """Whether a scanner has anything to read in the project, and why. With the run's folder, mobsfscan also asks the run's plan: a plan that has tasks
    and none on a device surface has taken the mobile surfaces out of the run, so the scanner does not apply (`mobsec_cmd.py` calls it with two arguments)."""
    if name == "mobsfscan":
        if _plan_has_no_device_step(run_dir):
            return False, "the run's plan has no android or ios step"
        found = mobile_surfaces(root)
        return (True, "%s surface" % " and ".join(found)) if found else (False, "no android or ios surface")
    if name in NEEDS_LOCKFILE:
        found = find_lockfile(root)
        return (True, "lockfile %s" % found) if found else (False, "no lockfile of a supported ecosystem")
    if name == "zizmor":
        found = find_workflows(root)
        return (True, "GitHub Actions workflows in %s" % found) if found else (False, "no .github/workflows file")
    return True, "every project"


def _database_ready(name: str, environ: Mapping[str, str]) -> bool:
    base = provision.tools_dir(environ) / DB_DIR[name]
    if name == "trivy":
        return (base / "db" / "trivy.db").is_file()
    return base.is_dir() and any(p.is_file() for p in base.rglob("*"))


# ---------------------------------------------------------------- commands

def _need_run(root: Path, run_id: str) -> Path:
    try:
        folder = paths.run_dir(root, run_id)
    except ValueError:
        raise Stop(2, "invalid run id")
    if not folder.is_dir():
        raise Stop(2, "no such run: start one with state.py new-run")
    return folder


def _note(root: Path, run_id: str, detail: Mapping[str, object]) -> None:
    """The ledger note of a static scanner: surface `security`."""
    cmdkit.ledger_note(root, run_id, detail, surface="security")


def _missing(name: str, root: Path, lock: dict, environ: Mapping[str, str]) -> List[Tuple[str, str]]:
    """Everything a scanner still needs before it can run, as `(kind, tool)`: `install` of a lock entry (Opengrep needs
    its own binary and the `debian-slim` image it runs in) or `update-db` of a database. Empty when it can run."""
    needs: List[Tuple[str, str]] = []
    if name == "opengrep":
        try:
            provision.release_path("opengrep", lock, environ)
        except (provision.NotInstalled, provision.IntegrityError):
            needs.append(("install", "opengrep"))
    if name == "mobsfscan":
        try:
            provision.bin_path("mobsfscan", "mobsfscan", lock, environ)
        except (provision.NotInstalled, provision.IntegrityError):
            needs.append(("install", "mobsfscan"))
    image = _image_tool(name)
    if not image_present(root, image, lock, environ, RUNNER):
        needs.append(("install", image))
    if name in DB_DIR and not _database_ready(name, environ):
        needs.append(("update-db", name))
    return needs


def _command(kind: str, tool: str) -> str:
    return ("provision.py install --tool %s" if kind == "install" else "static_scan.py update-db --tool %s") % tool


def _unavailable(name: str, root: Path, lock: dict, environ: Mapping[str, str]) -> Optional[str]:
    """Why a scanner cannot run now, or None."""
    if name == "opengrep" and not _rule_files():
        return "no Opengrep rule is installed under assets/opengrep"
    needs = _missing(name, root, lock, environ)
    if not needs:
        return None
    text = "%s needs: %s (the human must agree to each)" % (name, "; ".join(_command(k, t) for k, t in needs))
    if any(kind == "update-db" for kind, _tool in needs):
        text += "; update-db downloads from the internet and needs the human's yes (--yes)"
    return text


def fresh_folder(dest: Path) -> None:
    if dest.is_symlink():
        raise Stop(5, "%s is a link: remove it" % dest.name)
    if dest.is_dir():
        shutil.rmtree(str(dest))


def _opengrep_files(err: str) -> Optional[int]:
    """The number of files Opengrep says it scanned (`Ran N rules on M files`, or `Scanned M files`), the last such line of its standard error, or None
    when it printed none: the summary is read tolerantly, because its wording is not a contract."""
    found = _OPENGREP_SUMMARY.findall(err or "")
    return int(found[-1]) if found else None


def _trufflehog_summary(err: str) -> Tuple[Optional[int], Optional[int]]:
    """`(chunks, bytes)` of TruffleHog's `finished scanning` line on standard error (a JSON log line with `--json`, `chunks=N bytes=M` on a console),
    or `(None, None)` when there is none. Only numbers are taken from it."""
    lines = [line for line in (err or "").splitlines() if "finished scanning" in line]
    if not lines:
        return None, None
    counts = []
    for key in ("chunks", "bytes"):
        found = _TRUFFLEHOG_COUNT[key].search(lines[-1])
        counts.append(int(found.group(1)) if found else None)
    return counts[0], counts[1]


def _next_free(dest: Path, tool: str) -> str:
    """`<tool>-<n>.sarif` for the smallest `n` from 1 that is not a file of `dest` yet."""
    n = 1
    while (dest / ("%s-%d.sarif" % (tool, n))).exists() or (dest / ("%s-%d.sarif" % (tool, n))).is_symlink():
        n += 1
    return "%s-%d.sarif" % (tool, n)


def _prepare_evidence(name: str, dest: Path, src: Optional[Path]) -> Dict[str, str]:
    """Clear the evidence folder of one scanner before its result is copied in, and answer the `rename` of `scrub_dir`. Every scanner but mobsfscan
    starts from a fresh folder. mobsfscan can run more than once (over the project, then over a decompiled tree): a run over `src` is kept as
    `mobsfscan-<n>.sarif` next to the earlier evidence, and a run over the project replaces `mobsfscan.sarif` only."""
    if name != "mobsfscan":
        fresh_folder(dest)
        return {}
    if dest.is_symlink():
        raise Stop(5, "%s is a link: remove it" % dest.name)
    if src is not None:
        return {REPORT_FILES[name]: _next_free(dest, name)}
    own = dest / REPORT_FILES[name]
    if own.is_symlink() or own.is_file():
        own.unlink()
    return {}


def _scan(name: str, root: Path, run_dir: Path, lock: dict, environ: Mapping[str, str], src: Optional[Path] = None) -> dict:
    """Run one scanner into a private folder and copy the scrubbed result into the run's evidence. `src` is the folder the scanner reads
    (default: the project `root`)."""
    timeout = TIMEOUTS.get(name, DEFAULT_TIMEOUT)
    dest = run_dir.joinpath(*EVIDENCE) / name
    with private_dir() as raw:
        argv = scanner_argv(name, root=src if src is not None else root, out=raw, lock=lock, environ=environ, run=run_dir.name)
        started = time.monotonic()
        code, out, err = RUNNER(argv, env=provision._env(environ), cwd=str(root), timeout=timeout)
        if code == 124:                   # the runner timed out and killed the docker client: the container may still scan
            sandbox.remove_tool_containers(root, run_dir.name, RUNNER)
        seconds = round(time.monotonic() - started, 1)
        if name in STDOUT_REPORTS and out:
            (raw / STDOUT_REPORTS[name]).write_bytes(out.encode("utf-8", "replace")[:MAX_OUTPUT_BYTES])
        wanted = REPORT_FILES[name]
        reasons = []
        if code == 137:
            reasons.append("killed (exit 137): usually the machine ran out of memory")
        elif code == 124:
            reasons.append("timed out")
        if wanted is not None and not (raw / wanted).is_file():
            reasons.append("no report file %s" % wanted)
        rename = _prepare_evidence(name, dest, src)
        failed = code not in (0, 1) or bool(reasons)
        # a scanner that crashed, timed out or left no report did not scan: it counts as not run and leaves nothing
        results, skipped = (0, 0) if failed else scrub_dir(name, raw, dest, rename=rename)
    done = {"scanner": name, "status": "failed" if failed else "ran", "exit": code, "results": results,
            "seconds": seconds, "_skipped": skipped}
    if failed:
        tail = secrets_scrub.scrub(err.strip()[-300:])
        done["error"] = "; ".join(reasons + ([tail] if tail else []))
    else:
        done.update(_coverage(name, src if src is not None else root, err))
        if src is not None and rename:
            done["evidence_file"] = rename[REPORT_FILES[name]]
    return done


def _coverage(name: str, folder: Path, err: str) -> Dict[str, object]:
    """What a scan that ran says about how much it covered, for the scan record (a clean result is only as wide as what was read): the regular files of
    the scanned folder (None when the count was cut), for Opengrep the rule files passed and the files it says it scanned (None when it printed no
    summary), for TruffleHog the chunks and bytes of its own summary, and a `warning` when that summary says it read nothing."""
    out: Dict[str, object] = {"files_in_scope": scope_files(folder)}
    if name == "opengrep":
        out["rules"] = len(_rule_files())
        out["files_scanned"] = _opengrep_files(err)
    elif name == "trufflehog":
        chunks, size = _trufflehog_summary(err)
        out["chunks_scanned"], out["bytes_scanned"] = chunks, size
        if chunks == 0 or size == 0:
            out["warning"] = ("trufflehog read nothing (%s chunks, %s bytes): a clean result proves nothing; check that the folder it was given holds the project"
                              % tuple("unknown" if n is None else n for n in (chunks, size)))
    return out


def _said_nothing(done: Mapping[str, object]) -> Optional[str]:
    """The stderr line for a scan that ran and found nothing: how many files it covered, and how wide a clean result is."""
    if done.get("status") != "ran" or done.get("results") != 0:
        return None
    name = str(done["scanner"])
    scanned = done.get("files_scanned")
    count = scanned if scanned is not None else done.get("files_in_scope")
    files = "%d files" % count if isinstance(count, int) else "an unknown number of files"
    if name == "opengrep":
        return ("%s found nothing in %s with %s rules; a clean result is only as wide as its rule pack (see references/rules.md)"
                % (name, files, done.get("rules")))
    return "%s found nothing in %s; a clean result is only as wide as what the tool looks for (see references/scanners.md)" % (name, files)


def cmd_run(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    with secrets_scrub.active(root, environ):
        return _run_scanners(args, root, environ)


def _run_scanners(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = _need_run(root, args.run)
    names = args.tool or []
    for name in names:
        if name not in SCANNERS:
            raise Stop(2, "unknown scanner %r: one of %s" % (name, ", ".join(SCANNERS)))
    lock = cmdkit.lock_or_stop()
    summary: List[dict] = []
    for name in SCANNERS:
        if names and name not in names:
            continue
        fits, why = applies(name, root, run_dir)
        if not fits:
            if names:
                _note(root, args.run, {"scanner": name, "skipped": "does not apply: %s" % why})
                summary.append({"tool": name, "status": "not-applicable", "why": why})
            continue
        summary.append(run_one(name, root, run_dir, lock, environ))
    # a scanner that failed leaves no evidence: the rows carry the verdict (the exit code stays 0), and this list and the stderr lines say what to run again
    failed = [row["tool"] for row in summary if row.get("status") == "failed"]
    for tool in failed:
        row = next(r for r in summary if r["tool"] == tool)
        _warn("%s failed (exit %s): its results are missing from the evidence; run static_scan.py run --run %s --tool %s again"
              % (tool, row.get("exit"), args.run, tool))
    sys.stdout.write(json.dumps({"run": args.run, "scanners": summary, "failed": failed}) + "\n")
    return 0


def run_one(name: str, root: Path, run_dir: Path, lock: dict, environ: Mapping[str, str], src: Optional[Path] = None) -> dict:
    """One scanner that applies: skipped with a ledger note when it is not installed, else run (over `src`, default the project), its scrubbed result
    kept as evidence and one ledger note written. The row `run` prints: `{tool, status, ...}`, `status` `skipped`, `ran` or `failed`."""
    run_id = run_dir.name
    missing = _unavailable(name, root, lock, environ)
    if missing is not None:
        _note(root, run_id, {"scanner": name, "skipped": missing})
        return {"tool": name, "status": "skipped", "why": missing}
    done = _scan(name, root, run_dir, lock, environ, src)
    _note(root, run_id, {k: v for k, v in done.items() if not k.startswith("_")})
    row = {"tool": name, "status": done["status"], "exit": done["exit"], "results": done["results"], "seconds": done["seconds"]}
    if done["_skipped"]:
        row["unreadable"] = done["_skipped"]
    if done.get("error"):
        row["error"] = done["error"]
    for key in ("files_in_scope", "rules", "files_scanned", "chunks_scanned", "bytes_scanned", "warning", "evidence_file"):
        if key in done:
            row[key] = done[key]
    for line in (done.get("warning"), _said_nothing(done)):
        if line:
            _warn(str(line))
    return row


def cmd_plan(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = _need_run(root, args.run)
    lock = cmdkit.lock_or_stop()
    rows = []
    for name in SCANNERS:
        fits, why = applies(name, root, run_dir)
        row: Dict[str, object] = {"tool": name, "applies": fits, "why": why}
        if fits:
            # what is still missing, in the order to do it: an image before the database download that uses it
            needs = _missing(name, root, lock, environ)
            row["missing"] = [_command(k, t) for k, t in needs]
            if any(kind == "update-db" for kind, _tool in needs):
                row["download_needs_yes"] = True
                _warn("%s: update-db downloads from the internet: ask the human first, then pass --yes" % name)
        rows.append(row)
    sys.stdout.write(json.dumps({"run": args.run, "scanners": rows}) + "\n")
    return 0


def cmd_update_db(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    if not args.yes:
        raise Stop(3, "update-db downloads the %s vulnerability databases from the internet: ask the human, then pass "
                      "--yes" % args.tool)
    lock = cmdkit.lock_or_stop()
    if not image_present(root, args.tool, lock, environ, RUNNER):
        raise Stop(4, "the %s image is missing: run provision.py install --tool %s (the human must agree)"
                   % (args.tool, args.tool))
    base = provision.tools_dir(environ) / DB_DIR[args.tool]
    os.makedirs(str(base), mode=0o755, exist_ok=True)
    env = _container_env(args.tool)
    unpack = base / "tmp"
    if args.tool == "trivy":
        # Trivy unpacks a downloaded archive next to its download, and the Java database is larger than the container's
        # 512 MB memory folder: its temporary files go to a folder of the cache mount instead (live run of plan 3)
        env["TMPDIR"] = "/cache/tmp"
        os.makedirs(str(unpack), mode=0o755, exist_ok=True)
        common = ["image", "--cache-dir", "/cache", "--no-progress", "--disable-telemetry", "--skip-version-check"]
        commands = [(common[:1] + ["--download-db-only"] + common[1:], [Mount(base, "/cache", "rw")]),
                    (common[:1] + ["--download-java-db-only"] + common[1:], [Mount(base, "/cache", "rw")])]
    else:
        commands = [(["scan", "source", "--offline-vulnerabilities", "--download-offline-databases", "-r", "/src"],
                     [Mount(root, "/src", "ro"), Mount(base, "/db", "rw")])]
    try:
        for command, mounts in commands:
            # no run owns a database update: its label value is `unscoped`, so `docker ps --filter label=<run label>` still finds it
            argv = _run_docker(args.tool, command, lock=lock, mounts=mounts, env=env, network="bridge",
                               run=provision.UNSCOPED_RUN)
            code, _out, err = RUNNER(argv, env=provision._env(environ), cwd=str(root), timeout=UPDATE_TIMEOUT)
            # OSV-Scanner exits 1 when the project has a known vulnerability: the download itself worked
            if code in (124, 125, 126, 127) or code not in (0, 1 if args.tool == "osv-scanner" else 0):
                _warn("%s database download failed (exit %d): %s" % (args.tool, code, mask_text(err.strip()[-300:])))
                return code if code in (124, 125, 126, 127) else 4
    finally:
        shutil.rmtree(str(unpack), ignore_errors=True)
    sys.stdout.write(json.dumps({"tool": args.tool, "database": str(base)}) + "\n")
    return 0


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="static_scan.py", description="Static security scanners in containers.",
                                     allow_abbrev=False)
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("plan", help="which scanners apply, and what each still needs installed", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_plan)
    p = sub.add_parser("update-db", help="download the Trivy or OSV-Scanner vulnerability database (needs --yes)",
                       allow_abbrev=False)
    p.add_argument("--tool", required=True, choices=sorted(DB_DIR))
    p.add_argument("--yes", action="store_true", help="the human agreed to the download")
    p.set_defaults(func=cmd_update_db)
    p = sub.add_parser("run", help="run the scanners that apply and keep their scrubbed results as evidence",
                       allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--tool", action="append", metavar="NAME", help="only this scanner; repeat for several")
    p.set_defaults(func=cmd_run)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root or ".").resolve()
    try:
        if not root.is_dir():
            raise Stop(2, "--root is not a directory")
        paths.check_state_dir(root)
        return int(args.func(args, root, os.environ))
    except Stop as exc:
        _warn(exc.message)
        return exc.code
    except paths.StateDirError as exc:
        _warn(str(exc))
        return 5
    except ValueError as exc:
        _warn(str(exc))
        return 2
    except OSError as exc:
        _warn("cannot read or write state: %s" % type(exc).__name__)
        return 5


if __name__ == "__main__":
    sys.exit(main())
