"""Nuclei in `-dast` mode on pinned, offline templates: one container, behind the guard and the scanner network.

`nuclei_cmd.py nuclei --run R --target URL (--openapi FILE | --urls FILE)` writes the input Nuclei fuzzes into
`runs/<run>/dast/nuclei/<n>/`, mounts that folder at `/out`, the pinned templates at `/templates` (read-only) and runs the
pinned image's `nuclei -duc -ni -nc -nh -dast -pt http -t /templates/dast ... -jsonl -o /out/nuclei.jsonl`, as
`provision.docker_argv` builds it (read-only root, no capabilities, at most 2 CPUs and 4 GB, the run label `deep-qa.run=<run>` and
`deep-qa.tool=nuclei`). `dast_import.py` turns `nuclei.jsonl` into `DAST-` candidates.

The templates are the pinned `nuclei-templates` release (`provision.py install --tool nuclei-templates --yes`, a sha256-checked
archive unpacked once). `-duc` stops the update check and the template install, `-ni` turns off the interactsh server (no
out-of-band callback leaves Docker), `-pt http` runs HTTP templates only (the other protocols do not use the proxy), and no flag
that fetches a template, uploads a result or calls an AI service is ever passed.

Nuclei is a heavy scanner: `scanrun.session` holds `runs/<run>/scanner.lock` for the whole run on every route (sandbox included), and a second heavy
scanner of the run exits 4 ("another scanner (zap, started 17:05) holds this run; wait or stop it"); a dry run takes no lock.

The network is the control, the guard the door. The one `qa_guard.py run` carries `--target URL --class active-scan --surface
security`, and Nuclei is given that origin and no other:

- `--openapi FILE` is a copy of the project's OpenAPI 3 or Swagger 2 document whose `servers` (or `host`, `basePath` and
  `schemes`) are exactly the guarded target; the servers of the original, of a path and of an operation never reach Nuclei,
  which sends every request to the server a spec names. The copy also has a placeholder value in every parameter and no `security`
  (`guarded_spec`): a required parameter with no value ends Nuclei 3.11.1 with exit 1, and a `security` requirement with no header
  value is fatal, or with `-sfv` a silent skip of every request. A run that sent nothing is `failed` (`log_reasons`). A YAML spec is read through the pinned yq container and written as JSON.
- `--urls FILE` is a list of URLs, one per line (an app model's pages, with their query strings: they are what Nuclei fuzzes);
  only the URLs on the target's own origin are written to the list Nuclei reads, each without its `#fragment` (counted) and with `[` and `]` after the host percent-encoded. The others are dropped and counted, and their
  origins are printed so another run can name them as its target: one guarded run per origin.

The container never gets `bridge`. A local target (a loopback address that is one of the run's sandbox ports) is reached through
the run's forwarder, `--network container:qa-<run>-fwd`, with no proxy. Any other host goes through the run's egress proxy for
exactly the `host:port` pairs the guard allows for `active-scan`: the container joins `qa-<run>_egress_in` and Nuclei's `-proxy`
points at `qa-<run>-egress:3128`. A redirect to another host, or a request that ignores the proxy, finds no route. The proxy and
its networks are removed when the run ends, whatever its result (`scanrun.session`).

Pace: the scope's rate for the target (`common.pace_for`). `-rl N` is N requests per second; a rate that is not a whole number
of requests a second is `-rl 1 -rld <window>ms`, one request per window, the window rounded up so that the pace is never above the
scope's (a window limiter lets `N` requests through at once and then waits, so a window of one request keeps the pace even).
`-rlm` is deprecated at the pin and never used. Unlike ZAP, Nuclei honours a scope rate under 1 request a second.

Secrets: `--role ROLE` writes the role's token into a private file (mode 0600, in its own 0700 folder outside `.deep-qa/`) in the
format Nuclei 3.11.1 documents for authenticated scans, `static: [{type: bearertoken, domains: [<host[:port]>], token}]`, mounted
read-only at `/cfg/secrets.yaml` and passed as `-sf`. The domain is the target's `host:port` (the default port left out, as Nuclei
matches it), so the token goes to the target and to no other host. The file is removed when the run ends, SIGTERM and SIGHUP included (`cmdkit.run_main` unwinds on them; only SIGKILL leaves it); the token is on no
command line, in no input file and not in `invocation.json`. What the target echoed (a token in a response body) is hidden by value
in the run's folder after the run (`secrets_scrub.scrub_tree`).

The ledger note of a run is `{"scanner": "nuclei", "status", "exit", "results", "seconds"}` (`status` `ran`, `failed` for no
output file, no target loaded or an exit code other than 0, or `refused`). Nuclei exits 0 when it finishes, with or without findings, and 1 on a fatal
error. Every attempt leaves a note: the guard's 124 (the time budget, `--max-minutes`) is `failed`, 125 (the guard refused, or
the engine could not start the container) is `refused`, 126 and 127 are `failed`.

`-stats -si 20` makes Nuclei print one line of counts on stderr every 20 seconds, as a JSON object (the real engine) or a text line, and a line
refreshed with a carriage return counts too; the printed JSON has the last ones, `templates`, `requests` and `errors`, and from a JSON line
`requests_planned` (its `total`) and `percent` (null when the log has none), and `partial_results` (the lines `nuclei.jsonl` held, 0 included) after
a timeout. A run that exits 0 below 100 percent says on stderr that its results cover only part of the plan. A URL list adds `with_query` (the kept
URLs with a query string) and warns when it is 0 or below a tenth of the list; a `[` or `]` after the host (`ids[]=1`) is percent-encoded. A refused second heavy scanner leaves no new
numbered folder.

Exit codes: 0 the run finished (its own exit code is in the printed JSON), 2 usage, 4 the target has no route, the image or the
templates are missing, 5 bad state or a file that could not be cleaned of a secret, 124/125/126/127 as the guard reports them.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import copy
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import common  # noqa: E402
from common import GUARD_SLACK, Pace, guarded, image_present, pace_for, read_bounded_json, role_token, write_json_atomic  # noqa: E402
from masking import mask_text, plain_text  # noqa: E402
import app_model  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, need_run as _need_run, need_scope as _scope, warn as _warn  # noqa: E402
import dast_import  # noqa: E402
import provision  # noqa: E402
from provision import Mount  # noqa: E402
import scanrun  # noqa: E402
from secret_file import private_file  # noqa: E402

NUCLEI_TOOL = "nuclei"
TEMPLATES_TOOL = "nuclei-templates"
SURFACE = "security"
ACTION_CLASS = "active-scan"
INPUT_MODES = ("openapi", "swagger", "list")
TEMPLATES_DIR = "/templates"
TEMPLATES_ARG = "/templates/dast"
IN_DIR = "/in"
SECRETS_PATH = "/cfg/secrets.yaml"
OUT_DIR = "/out"
JSONL = "nuclei.jsonl"
SPEC_FILE = "spec.json"
LIST_FILE = "urls.txt"
SEVERITIES = "low,medium,high,critical"
DEFAULT_MINUTES = 20
MAX_MINUTES = 240
MAX_SPEC_BYTES = 16 * 1024 * 1024
MAX_LIST_BYTES = 1024 * 1024
MAX_URLS = 500
STATS_INTERVAL_SECONDS = 20             # `-stats -si N`: one line of counts on stderr every N seconds (the pinned 3.11.1 flags; no port, no JSON mode)
MAX_OTHER_ORIGINS = 5
RUN_EXIT_CODES = (0,)                   # Nuclei: 0 it finished (findings or none), 1 a fatal error
INVOCATION_SCHEMA = "deep-qa/dast-invocation@1"
HTTP_VERBS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")

RUNNER = provision.RUNNER               # patchable, as in provision.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)

_TEMPLATE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)
_TARGETS_RE = re.compile(r"Targets loaded for current scan: ([0-9]+)")
_TEMPLATES_RE = re.compile(r"Templates loaded for current scan: ([0-9]+)")
# the text line `-stats` prints on stderr: `[0:00:40] | Templates: 55 | Hosts: 4 | RPS: 8 | Matched: 3 | Errors: 2 | Requests: 331/340 (97%)`
_STATS_LINE_RE = re.compile(r"^\[[0-9:]+\] \|.*\bTemplates: [0-9]+.*$", re.M | re.ASCII)
_STATS_TEMPLATES_RE = re.compile(r"\| Templates: ([0-9]+)")
_STATS_REQUESTS_RE = re.compile(r"\| Requests: ([0-9]+)/[0-9]+")
_STATS_ERRORS_RE = re.compile(r"\| Errors: ([0-9]+)")
# a value for a parameter whose schema gives none, by format and then by type: Nuclei sends one request per operation with a value for
# every parameter, and a required parameter with none ends the run (a missing value is exit 1, or a silent skip with -sfv)
UUID_PLACEHOLDER = "-".join(("00000000", "0000", "4000", "8000", "000000000001"))      # joined: a literal one reads as a real id to the gate
PLACEHOLDER_FORMATS = {"uuid": UUID_PLACEHOLDER, "date": "2026-01-01", "date-time": "2026-01-01T00:00:00Z",
                       "email": "user@example.test", "uri": "http://example.test/", "url": "http://example.test/",
                       "hostname": "example.test", "ipv4": "192.0.2.1", "byte": "MQ==", "password": "demo-password"}
MAX_REF_DEPTH = 8


# ---------------------------------------------------------------- the command inside the container

_container_path = cmdkit.container_path


def rate_flags(rate: Pace) -> List[str]:
    """`-rl`/`-rld` for the scope's pace. Whole requests a second are `-rl N` (the window is Nuclei's default second); anything
    else is one request per window of `rate.delay_ms` milliseconds, the window rounded up so that the pace never exceeds the
    scope's. Nuclei's limiter lets `-rl` requests through at once per window (ratelimit v0.0.88, `Limiter`), so a window of one
    request is what keeps a slow pace even; `-rlm` is deprecated at 3.11.1 and not used."""
    if rate.per_minute % 60 == 0:
        return ["-rl", str(rate.per_minute // 60)]
    return ["-rl", "1", "-rld", "%dms" % rate.delay_ms]


def nuclei_argv(*, rate: Pace, proxy: Optional[str], secrets: Optional[Path], out: Path, inputs: Optional[Path] = None,
                input_mode: Optional[str] = None, url: Optional[str] = None, template_id: Optional[str] = None) -> List[str]:
    """The arguments after the image (its entrypoint is `nuclei`). `inputs`, `secrets` and `out` are container paths; `proxy` is
    `http://host:port` of the run's egress proxy, or None for the forwarder's namespace; `secrets` is None without a role.

    Two shapes: a scan (`inputs` and `input_mode`: a list of URLs or an OpenAPI/Swagger copy, every template of the pinned `dast`
    folder at `SEVERITIES`) and a replay (`url` and `template_id`: one URL, with its query string, and the one template of that id,
    whatever its severity). Anything else is a ValueError."""
    scan = inputs is not None or input_mode is not None
    replay = url is not None or template_id is not None
    if scan == replay:
        raise ValueError("a run is a scan (inputs and input_mode) or a replay (url and template_id), and not both")
    args = ["-duc", "-ni", "-nc", "-nh", "-dast", "-pt", "http", "-t", TEMPLATES_ARG]
    if scan:
        if inputs is None or input_mode not in INPUT_MODES:
            raise ValueError("the input mode is one of %s (HAR and Postman are not inputs at 3.11.1)" % ", ".join(INPUT_MODES))
        args += ["-s", SEVERITIES]
    tail = ["-c", "5", "-bulk-size", "5", "-pc", "5", "-timeout", "10", "-retries", "1", *rate_flags(rate)]
    if scan:
        args += tail + ["-l", _container_path(inputs, "the input file"), "-im", input_mode]
    else:
        if not isinstance(template_id, str) or _TEMPLATE_ID_RE.fullmatch(template_id) is None:
            raise ValueError("a template id is 1 to 100 letters, digits, '.', '_' and '-'")
        shown = cmdkit.show_url(*cmdkit.split_url(url, "the URL", query=True))
        args += tail + ["-id", template_id, "-u", shown]
    if proxy is not None:
        host, port = cmdkit.proxy_parts(proxy)
        args += ["-proxy", "http://%s:%d" % (host, port)]
    if secrets is not None:
        args += ["-sf", _container_path(secrets, "the secrets file")]
    return args + ["-stats", "-si", str(STATS_INTERVAL_SECONDS), "-jsonl", "-o", _container_path(out, "the output file")]


# ---------------------------------------------------------------- the inputs

def _deref(node: Any, document: Mapping[str, Any]) -> Any:
    """The object a local `$ref` (`#/a/b/c`) of `document` points to, followed up to `MAX_REF_DEPTH` links; `node` itself when it is
    not a reference; None when the reference leaves the document or leads nowhere."""
    for _ in range(MAX_REF_DEPTH):
        if not (isinstance(node, dict) and isinstance(node.get("$ref"), str)):
            return node
        reference = node["$ref"]
        if not reference.startswith("#/"):
            return None
        found: Any = document
        for part in reference[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            found = found.get(part) if isinstance(found, dict) else None
        node = found
    return None


def placeholder(schema: Mapping[str, Any], depth: int = 0) -> Any:
    """A demo value for a parameter whose schema has none: by format (a UUID, a date, an e-mail), else by type (1, true, a list of
    one, `{}`, the text `1` padded to `minLength`). It is the value Nuclei sends on a clean request, and the place its templates
    put their payloads."""
    kind = schema.get("type")
    if kind in ("integer", "number"):
        low, high = schema.get("minimum"), schema.get("maximum")
        value: Any = low if isinstance(low, (int, float)) and not isinstance(low, bool) and low > 1 else 1
        if isinstance(high, (int, float)) and not isinstance(high, bool) and high < value:
            value = high
        return int(value) if kind == "integer" else value
    if kind == "boolean":
        return True
    if kind == "array":
        items = schema.get("items")
        return [placeholder(items, depth + 1)] if isinstance(items, dict) and depth < MAX_REF_DEPTH else []
    if kind == "object":
        return {}
    text = PLACEHOLDER_FORMATS.get(str(schema.get("format")), "1")
    minimum = schema.get("minLength")
    if isinstance(minimum, int) and not isinstance(minimum, bool) and len(text) < minimum:
        text = (text * minimum)[:min(minimum, 64)]
    return text


def _fill_parameter(parameter: Any, document: Mapping[str, Any], swagger: bool) -> None:
    """Give one parameter (OpenAPI 3: `schema.example`, which is what Nuclei reads; Swagger 2: `default`) a value when its schema
    names no default, example or enum. A reference is filled where it points. A body parameter is left to Nuclei."""
    target = _deref(parameter, document)
    if not isinstance(target, dict) or target.get("in") == "body":
        return
    if swagger:
        if "default" not in target and not target.get("enum"):
            target["default"] = placeholder(target)
        return
    schema = target.get("schema")
    if isinstance(schema, dict) and "$ref" in schema:
        resolved = _deref(schema, document)
        schema = copy.deepcopy(resolved) if isinstance(resolved, dict) else None
        target["schema"] = schema if schema is not None else {"type": "string"}
    elif not isinstance(schema, dict):
        if "content" in target:                       # a parameter that carries a media type instead of a schema
            return
        schema = target["schema"] = {"type": "string"}
    if "default" in schema or "example" in schema or schema.get("enum"):
        return
    schema["example"] = target["example"] if "example" in target else placeholder(schema)


def guarded_spec(document: object, target: str) -> Tuple[dict, str]:
    """`(a copy of the OpenAPI 3 or Swagger 2 document that Nuclei can send and that aims at `target` only, the input mode)`;
    ValueError when the document is neither.

    Nuclei sends each request to a server the spec names, so the servers of the original, of every path and of every operation are
    removed and replaced by the guarded target, never merged with it. Two more things in an ordinary spec stop Nuclei 3.11.1
    before it sends anything, and both are removed here: a parameter whose schema has no default, example or enum
    ends the run with "Found N missing parameters" and exit 1 (with `-sfv` the request is skipped in silence), so every parameter
    gets a placeholder value; and a `security` requirement, at the top or on an operation, needs a `-var` for its header (fatal
    without it, a silent skip of all requests with `-sfv`), so it is removed, and the private secrets file of `--role` is what
    supplies the header, per domain. The `securitySchemes` themselves stay."""
    if not isinstance(document, dict):
        raise ValueError("the spec is a JSON or YAML object")
    scheme, host, port, path = cmdkit.split_url(target, "the target")
    copied = copy.deepcopy(document)
    base = path.rstrip("/")
    version = copied.get("openapi")
    swagger = False
    if isinstance(version, str) and version.startswith("3."):
        copied["servers"] = [{"url": cmdkit.show_url(scheme, host, port, base)}]
        mode = "openapi"
    elif isinstance(copied.get("swagger"), str) and copied["swagger"].startswith("2."):
        copied["host"] = "%s%s" % (host, ":%d" % port if port else "")
        if base:
            copied["basePath"] = base
        else:
            copied.pop("basePath", None)              # kin-openapi turns `/` into a server URL that ends in a slash
        copied["schemes"] = [scheme]
        mode, swagger = "swagger", True
    else:
        raise ValueError("the spec is an OpenAPI 3 or a Swagger 2 document (it has no `openapi: 3.x` or `swagger: 2.x`)")
    if not isinstance(copied.get("paths"), dict):
        raise ValueError("the spec has no `paths` object")
    copied.pop("security", None)
    for item in copied["paths"].values():
        if not isinstance(item, dict):
            continue
        item.pop("servers", None)
        for parameter in item.get("parameters") or []:
            _fill_parameter(parameter, copied, swagger)
        for verb in HTTP_VERBS:
            operation = item.get(verb)
            if isinstance(operation, dict):
                operation.pop("servers", None)
                operation.pop("security", None)
                for parameter in operation.get("parameters") or []:
                    _fill_parameter(parameter, copied, swagger)
    return copied, mode


class UrlList(NamedTuple):
    kept: List[str]
    dropped: int              # URLs of another origin
    others: List[str]         # those origins, a few
    fragments: int            # lines whose `#fragment` was cut off
    with_query: int = 0       # kept URLs that carry a query string (what Nuclei fuzzes)


def _encode_brackets(line: str) -> str:
    """`line` with `[` and `]` percent-encoded (`%5B`, `%5D`) in the part after the host: array query parameters (`ids[]=1`) and the odd bracket
    in a path are valid for the application and for Nuclei once encoded, but `cmdkit.split_url` refuses them as written. A bracket in the host
    part (an IPv6 literal, or a stray one) is left alone, so the URL is still refused and the origin check never sees a decoded host."""
    start = line.find("://")
    if start < 0:
        return line
    end = len(line)
    for mark in "/?":
        at = line.find(mark, start + 3)
        if at >= 0:
            end = min(end, at)
    return line[:end] + line[end:].replace("[", "%5B").replace("]", "%5D")


def guarded_urls(text: str, target: str) -> UrlList:
    """The URLs of a list, one per line, that may be scanned: those on the target's origin.

    A blank line and a line that starts with `#` are skipped. A `#fragment` is cut off (a single-page app's route, `/#/basket`,
    names no request of its own: the URL before it stays, once) and counted. A line that is not a plain http(s) URL (user-info, a
    space or a double quote) is a ValueError that names its line. A URL is normalised, kept once, and kept only when its scheme, host
    and port are the target's: the guard was asked about that origin and no other. At most `MAX_URLS` are kept. A `[` or `]` after the host
    (an array parameter such as `ids[]=1`) is percent-encoded first (`ids%5B%5D=1`); the scope check runs on the host as written, which is
    never touched. `with_query` counts the kept URLs that carry a query string."""
    wanted = cmdkit.origin_of(target, "the target")
    kept: List[str] = []
    dropped = fragments = 0
    others: List[str] = []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "#" in line:
            line = line.split("#", 1)[0]
            fragments += 1
        line = _encode_brackets(line)
        try:
            parts = cmdkit.split_url(line, "line %d" % number, query=True)
        except ValueError:
            raise ValueError("line %d of the list is not a plain http(s) URL (no user-info, space or double quote; a #fragment is cut off): %s"
                             % (number, plain_text(mask_text(line), 60))) from None
        url = cmdkit.show_url(*parts)
        if cmdkit.origin_of(url, "line %d" % number, query=True) != wanted:
            dropped += 1
            origin = cmdkit.show_url(parts[0], parts[1], parts[2], "")
            if origin not in others and len(others) < MAX_OTHER_ORIGINS:
                others.append(origin)
            continue
        if url not in kept:
            kept.append(url)
        if len(kept) > MAX_URLS:
            raise ValueError("the list holds more than %d URLs of the target: split it" % MAX_URLS)
    if not kept:
        raise ValueError("no URL of the list is on the target's own origin")
    return UrlList(kept, dropped, others, fragments, sum(1 for url in kept if "?" in url))


def log_reasons(log: str) -> List[str]:
    """What Nuclei said about its own run that makes it no scan at all, though it exited 0: no target loaded (every request of the
    input was skipped: a parameter with no value, an authentication it was not given) or no template. A clean zero of results
    prints the targets; skipping everything does not (checked on 3.11.1: `Scan completed in 6.8ms. No results found.` with no
    `Targets loaded` line, exit 0, an empty output file)."""
    reasons: List[str] = []
    targets = _TARGETS_RE.search(log)
    if targets is None or int(targets.group(1)) == 0:
        reasons.append("Nuclei loaded no target: it sent nothing, because the input holds no request it could send "
                       "(a parameter with no value, or an authentication it was not given)")
    templates = _TEMPLATES_RE.search(log)
    if templates is not None and int(templates.group(1)) == 0:
        reasons.append("Nuclei loaded no template")
    return reasons


def _count_value(value: object) -> Optional[int]:
    """A statistics value as a count: an int, or a string of ASCII digits; anything else (a float, a bool, text, a negative number) is None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def _json_stats(line: str) -> Optional[Dict[str, Optional[int]]]:
    """The counts of one statistics line that is a JSON object (what the engine prints on stderr with `-stats`: `{"errors":"2","percent":"33",
    "requests":"113","templates":"55","total":"340",...}`, every value a string); None for a line that is not one. Strict `json.loads`, only a
    line that starts with `{`, and at least one of `templates`, `requests` and `errors` present."""
    if not line.startswith("{"):
        return None
    try:
        document = json.loads(line)
    except ValueError:
        return None
    if not isinstance(document, dict) or not any(key in document for key in ("templates", "requests", "errors")):
        return None
    return {"templates": _count_value(document.get("templates")), "requests": _count_value(document.get("requests")),
            "errors": _count_value(document.get("errors")), "requests_planned": _count_value(document.get("total")),
            "percent": _count_value(document.get("percent"))}


_SCAN_COMPLETED_RE = re.compile(r"(?m)(?:^|\r)[ \t]*(?:\[[A-Z]{3}\]\s*)?Scan completed in\b")       # `[INF] Scan completed in 41.2s. 3 matches found.`: Nuclei's own word that the scan ended


def read_stats(log: str) -> Dict[str, Optional[int]]:
    """The last counts Nuclei printed about its own run: `{"templates", "requests", "errors", "requests_planned", "percent"}` from the last `-stats`
    line of `log` (requests is the number sent; `requests_planned` and `percent` are known only from the JSON shape, `total` and `percent`).
    A statistics line is either the text line (`[0:00:40] | Templates: 55 | ... | Requests: 331/340 (97%)`) or a JSON object; a line refreshed
    with a carriage return counts as its own line, and the last one of either shape wins. Without such a line the templates come from
    `Templates loaded for current scan: N` and the others are None: not known, which is not the same as 0."""
    found: Dict[str, Optional[int]] = {"templates": None, "requests": None, "errors": None, "requests_planned": None, "percent": None}
    last: Optional[Dict[str, Optional[int]]] = None
    for line in log.replace("\r", "\n").split("\n"):
        line = line.strip()
        if line.startswith("{"):
            counts = _json_stats(line)
            if counts is not None:
                last = counts
        elif _STATS_LINE_RE.fullmatch(line):
            last = {key: (int(hit.group(1)) if (hit := pattern.search(line)) else None)
                    for key, pattern in (("templates", _STATS_TEMPLATES_RE), ("requests", _STATS_REQUESTS_RE), ("errors", _STATS_ERRORS_RE))}
            last.update(requests_planned=None, percent=None)
    if last is not None:
        found.update(last)
    if found["templates"] is None:
        loaded = _TEMPLATES_RE.search(log)
        found["templates"] = int(loaded.group(1)) if loaded else None
    return found


def jsonl_lines(folder: Path) -> int:
    """The non-empty lines of `nuclei.jsonl` in `folder`: what a run that was stopped had written. 0 for no file or an empty one."""
    path = Path(folder) / JSONL
    try:
        data = dast_import._read_regular(path)
    except OSError:
        return 0
    if data is None:
        return 0
    return sum(1 for line in data.decode("utf-8", "replace").split("\n") if line.strip())


def secrets_yaml(token: str, target: str, scheme: str = "Bearer") -> bytes:
    """The secrets file of Nuclei 3.11.1 for one bearer token and one domain (`host`, or `host:port` when the port is not the
    scheme's default, which is how Nuclei matches it). Strings are JSON strings, which YAML reads as written. A scheme other than `Bearer` (the
    `JWT` of a login recipe) cannot be a `bearertoken`, so it is sent as an `Authorization` header of the `header` type."""
    _scheme, host, port, _path = cmdkit.split_url(target, "the target")
    domain = "%s%s" % (host, ":%d" % port if port else "")
    if scheme != common.DEFAULT_SCHEME:
        return ("static:\n  - type: header\n    domains:\n      - %s\n    headers:\n      - key: \"Authorization\"\n        value: %s\n"
                % (json.dumps(domain), json.dumps(common.auth_value(scheme, token)))).encode("utf-8")
    return ("static:\n  - type: bearertoken\n    domains:\n      - %s\n    token: %s\n"
            % (json.dumps(domain), json.dumps(token))).encode("utf-8")


# ---------------------------------------------------------------- state, scope and the route

def _judge(root: Path, run_id: str, flow: Optional[str] = None):
    """The guard's own judge for this run: what it allows is what the egress proxy lets through."""
    return scanrun.judge_for(root, run_id, flow)


def _route(root: Path, run_id: str, scope: object, urls: Sequence[str], flow: Optional[str] = None) -> scanrun.Route:
    return scanrun.choose_route(root, run_id, scope, urls, ACTION_CLASS, _judge(root, run_id, flow))


def templates_folder(lock: dict, environ: Mapping[str, str], dry: bool) -> Path:
    """The folder the pinned templates archive unpacked to (checked: the marker, the sha256 and the folder). A dry run only shows
    the command, so it takes the folder where the install would put it."""
    try:
        return provision.release_path(TEMPLATES_TOOL, lock, environ)
    except provision.NotInstalled as exc:
        if not dry:
            raise Stop(4, "the Nuclei templates are not installed (%s): run provision.py install --tool %s --yes (the human must agree)"
                       % (plain_text(str(exc), 120), TEMPLATES_TOOL))
    return provision.release_target(TEMPLATES_TOOL, lock, environ)


def _read_spec(root: Path, run_id: str, value: str) -> dict:
    path = cmdkit.file_arg(root, value, "--openapi", MAX_SPEC_BYTES)
    try:
        if path.suffix.lower() in (".yml", ".yaml"):
            document = app_model.yaml_to_json(path, run_id)
        else:
            document = read_bounded_json(path, MAX_SPEC_BYTES)
    except provision.NotInstalled as exc:
        raise Stop(4, str(exc))
    except provision.IntegrityError as exc:
        raise Stop(5, "tools.lock.json: %s" % exc)
    except app_model.Exit as exc:
        raise Stop(exc.code, exc.message)
    except (ValueError, OSError) as exc:
        raise Stop(2, "--openapi: %s" % plain_text(mask_text(str(exc)), 160))
    if not isinstance(document, dict):
        raise Stop(2, "--openapi is a JSON or YAML object")
    return document


# ---------------------------------------------------------------- the command

def _out_dir(run_dir: Path, create: bool) -> Tuple[int, Path]:
    """The next `runs/<run>/dast/nuclei/<n>/`; created only when `create` is set."""
    return cmdkit.out_dir(run_dir / "dast" / NUCLEI_TOOL, create)


def cmd_nuclei(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    flow = cmdkit.flow_arg(getattr(args, "flow", None))
    run_dir = _need_run(root, args.run)
    lock = cmdkit.lock_or_stop()
    try:
        target = cmdkit.show_url(*cmdkit.split_url(args.target, "--target"))
    except ValueError as exc:
        raise Stop(2, str(exc))
    minutes = args.max_minutes
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= MAX_MINUTES:
        raise Stop(2, "the time budget is 1 to %d minutes" % MAX_MINUTES)
    _scheme, host, _port = cmdkit.origin_of(target, "--target")
    # the input first: a bad file is a usage error before anything is asked of Docker
    extra: Dict[str, object] = {}
    if args.openapi is not None:
        try:
            spec, mode = guarded_spec(_read_spec(root, args.run, args.openapi), target)
        except ValueError as exc:
            raise Stop(2, "--openapi: %s" % plain_text(str(exc), 200))
        text = json.dumps(spec, separators=(",", ":"))
        if len(text.encode("utf-8")) > MAX_SPEC_BYTES:
            raise Stop(2, "--openapi: the spec is larger than %d bytes once its servers are replaced" % MAX_SPEC_BYTES)
        input_name, count = SPEC_FILE, None
        extra = {"input": mode}
    else:
        path = cmdkit.file_arg(root, args.urls, "--urls", MAX_LIST_BYTES)
        try:
            found = guarded_urls(path.read_text(encoding="utf-8", errors="strict"), target)
        except UnicodeDecodeError:
            raise Stop(2, "--urls is not UTF-8 text")
        except ValueError as exc:
            raise Stop(2, "--urls: %s" % plain_text(str(exc), 200))
        text, mode, input_name, count = "\n".join(found.kept) + "\n", "list", LIST_FILE, len(found.kept)
        extra = {"input": mode, "urls": count, "dropped": found.dropped, "other_origins": found.others, "fragments": found.fragments,
                 "with_query": found.with_query}
    scope = _scope(root)
    rate = pace_for(scope, target)
    token = None
    if args.role:
        try:
            token = role_token(scope, args.role, environ, root, args.run)
        except ValueError as exc:
            raise Stop(2, plain_text(str(exc), 200))
    route = _route(root, args.run, scope, [target], flow)
    dry = args.dry_run
    if not dry and not image_present(root, NUCLEI_TOOL, lock, environ, RUNNER):
        raise Stop(4, "the nuclei image is missing: run provision.py install --tool %s --yes (the human must agree)" % NUCLEI_TOOL)
    templates = templates_folder(lock, environ, dry)
    n, folder = _out_dir(run_dir, create=not dry)
    mounts = [Mount(templates, TEMPLATES_DIR, "ro"), Mount(folder / input_name, "%s/%s" % (IN_DIR, input_name), "ro"),
              Mount(folder, OUT_DIR, "rw")]
    private: Optional[bytes] = secrets_yaml(token, target, common.auth_scheme(run_dir, args.role)) if token is not None else None

    def build(secret_file: Optional[Path], network: str) -> List[str]:
        command_mounts = list(mounts)
        if secret_file is not None:
            command_mounts.append(Mount(secret_file, SECRETS_PATH, "ro"))
        inside = nuclei_argv(inputs=Path("%s/%s" % (IN_DIR, input_name)), input_mode=mode, rate=rate, proxy=route.proxy,
                             secrets=Path(SECRETS_PATH) if secret_file is not None else None, out=Path("%s/%s" % (OUT_DIR, JSONL)))
        command = provision.docker_argv(NUCLEI_TOOL, inside, lock=lock, network=network, mounts=command_mounts,
                                        labels=scanrun.labels(args.run, NUCLEI_TOOL), dry_run=dry)
        return guarded(root, target, ACTION_CLASS, args.run, SURFACE, minutes * 60 + GUARD_SLACK, command, flow)

    if dry:
        with private_file(b"", suffix=".yaml") as stand_in:        # an empty private file of the same kind, only to build the command
            shown = build(stand_in if private is not None else None, route.network)
        sys.stdout.write(json.dumps([w.replace(str(stand_in), "<private>") for w in shown]) + "\n")
        return 0
    started = time.monotonic()
    with contextlib.ExitStack() as held:
        try:
            live = held.enter_context(scanrun.session(root, args.run, route, lock=lock, runner=RUNNER, tool=NUCLEI_TOOL))
        except BaseException:
            cmdkit.drop_empty_folder(folder)                  # refused (a second heavy scanner, no proxy): no new numbered folder is left
            raise
        (folder / input_name).write_text(text, encoding="utf-8")
        write_json_atomic(folder / "invocation.json", {
            "schema": INVOCATION_SCHEMA, "tool": NUCLEI_TOOL, "mode": "dast", "target": target, "route": route.kind, "input": mode,
            "urls": count, "role": args.role, "minutes": minutes, "rate_per_minute": rate.per_minute})
        with contextlib.ExitStack() as stack:
            secret_file = stack.enter_context(private_file(private, suffix=".yaml")) if private is not None else None
            argv = build(secret_file, live.network)
            code, out, err = RUNNER(argv, env=scanrun.guard_env(environ), cwd=str(root), timeout=minutes * 60 + GUARD_SLACK)
            live.code = code
    seconds = round(time.monotonic() - started, 1)
    stats = read_stats("%s\n%s" % (out, err))
    extra = {**extra, **stats}
    if code == 124:
        extra["partial_results"] = jsonl_lines(folder)         # what Nuclei had written when the time ran out; 0 is said as 0
    return_code = scanrun.finish(
        root, args.run, tool=NUCLEI_TOOL, label="Nuclei", surface=SURFACE, folder=folder, code=code, out=out, err=err, seconds=seconds,
        ok_codes=RUN_EXIT_CODES, count=lambda: _count(folder), reported=_reported, missing_text="no output file %s" % JSONL,
        timeout_note="nuclei timed out (exit 124, the budget was %d minutes): its container was removed; partial_results: %s"
                     % (minutes, extra.get("partial_results", 0)),
        summary_extra=extra, log_reasons=log_reasons)
    _say_stats(stats, folder if code != 124 else None)
    percent = stats.get("percent")
    finished = code == 0 and _SCAN_COMPLETED_RE.search("%s\n%s" % (out, err)) is not None      # the last statistics line comes every 20 s: a normal finish is often at 97
    if percent is not None and percent < 100 and not finished:
        _warn("nuclei stopped at %d percent of its requests: results cover only part of the plan" % percent)
    if "with_query" in extra and (extra["with_query"] == 0 or extra["with_query"] * 10 < count):
        _warn("only %d of %d URLs have a query string: Nuclei fuzzes parameters, so this run tests little; "
              "list the pages of the app model with their parameters" % (extra["with_query"], count))
    if extra.get("dropped"):
        _warn("%d URL(s) of the list are not on the target's origin and were not scanned: run again with --target %s"
              % (extra["dropped"], " or ".join(extra["other_origins"]) if extra["other_origins"] else "their origin"))  # type: ignore[arg-type]
    return return_code


def _say_stats(stats: Mapping[str, Optional[int]], folder: Optional[Path]) -> None:
    """One line on standard error with the last counts of the run (`55 templates, 331 requests, 2 errors, 5 results`); a count Nuclei did not
    print is left out. `folder` is None for a run that did not end by itself (no result count)."""
    parts = []
    for key in ("templates", "requests", "errors"):
        if stats.get(key) is None:
            continue
        text = "%d %s" % (stats[key], key)
        if key == "requests" and stats.get("requests_planned") is not None:
            text += " of %d planned" % stats["requests_planned"]
        parts.append(text)
    if folder is not None:
        with contextlib.suppress(ValueError, OSError):
            parts.append("%d results" % _count(folder))
    if parts:
        _warn("nuclei: " + ", ".join(parts))


def _reported(folder: Path, log: str) -> bool:
    """Whether Nuclei left its result file, or finished a scan that found nothing and wrote none. Nuclei 3.11.1 creates `-o` even
    with zero results (seen live: a 0-byte file), but a version that did not would still show `Targets loaded` and `Scan completed`."""
    if (folder / JSONL).is_file():
        return True
    targets = _TARGETS_RE.search(log)
    return targets is not None and int(targets.group(1)) > 0 and "Scan completed in" in log


def _count(folder: Path) -> int:
    """The result lines of `nuclei.jsonl`; 0 when the scan finished and wrote no file."""
    if not (folder / JSONL).is_file():
        return 0
    return dast_import.count_results(NUCLEI_TOOL, folder)


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nuclei_cmd.py", description="Nuclei DAST on pinned, offline templates.", allow_abbrev=False)
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("nuclei", help="run Nuclei -dast against one target", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--target", required=True, metavar="URL", help="the origin to scan; the guard sees exactly this")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--openapi", metavar="FILE", help="an OpenAPI 3 or Swagger 2 file inside the project (JSON, or YAML through "
                                                         "yq); its servers are replaced by the target")
    group.add_argument("--urls", metavar="FILE", help="a list of URLs inside the project, one per line, with their query strings; "
                                                      "only the target's own origin is scanned")
    p.add_argument("--role", help="a role of scope.yml: Nuclei sends its token as an Authorization header (the scheme word of the login recipe, Bearer by default) to the target's host only")
    p.add_argument("--max-minutes", type=int, default=DEFAULT_MINUTES, metavar="N",
                   help="time budget, 1 to %d (default %d); the guard stops the container after it" % (MAX_MINUTES, DEFAULT_MINUTES))
    p.add_argument("--flow", metavar="FLOW", help="the flow whose human approval lets a production target run (`qa_guard.py approve grant --flow`); without a granted one a production run stays refused")
    p.add_argument("--dry-run", action="store_true", help="print the guard command as JSON and create nothing")
    p.set_defaults(func=cmd_nuclei)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
