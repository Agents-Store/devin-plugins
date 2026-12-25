"""The role matrix: which role may do which operation to whose object, and who actually owns what.

`build` reads an OpenAPI document (JSON, or YAML through the plugin's one hardened yq reader) and the roles of `scope.yml`, and
writes `runs/<run>/api/matrix/matrix.json`, schema `deep-qa/role-matrix@2` (a `@1` file still loads and is written back as `@2`).
`own` records that a role owns one object, by the operation that addresses it and the object's id, and clears that owner's `stale`
flag. `show` prints what the file holds and which operations got no cells. `build`,
`own` and `show` send nothing.

`run --base URL [--cell M-...]... [--writes] [--body OPERATION_ID=FILE]...` sends the cells. Every cell is one guarded Hurl run (`api_cmd.cmd_hurl`, called in
this process, so its route, role-token file, scrub and ledger rules are the ones of `api_cmd.py hurl`): the file is
`METHOD {{base_url}}/path/<owner's id>`, `Authorization: <scheme> {{token}}` (the scheme word of the actor's login recipe, Bearer by default) unless the actor is `anonymous`, `HTTP *` and a capture of the
status. The class is `observe` for GET, HEAD and OPTIONS and `mutate` for a write, so the guard's rate limits and approvals apply per
cell. An anonymous cell has no Authorization line, no `--role` and no secrets file. No body is invented: a write cell carries one only
when `--body OPERATION_ID=FILE` names a JSON file of the run folder or of `.deep-qa/inputs/` for its operation (it goes through the Hurl gate, and a literal
credential in it is refused with exit 4). A write cell (POST, PUT, PATCH, DELETE) runs
only with `--writes` and only when the base is the run's own sandbox; each is followed by `sandbox.py reset` (called in this
process), and a reset that fails ends the run with exit 4, because the next cell would see the changed state. On any other base
only read cells run, and the output says so. The owner's own cell of a read group runs first and a foreign read is judged against
it. A write group runs the other way round: each foreign cell is preceded by a read of the same object by its owner (the group's
GET cell, the existence check) and followed by the reset, and the owner's own write runs last. A cell on an owner whose ids went
stale after a reset is not sent (`skipped`).

- `leak`: `expect` is `deny`, the owner's request succeeded (2xx; for a write, the existence check did) and the actor's did too.
  One `API-` candidate in `candidates/api-matrix.json`: oracle `bola` for a read, `bfla` for a write, `ignored-auth` for an
  anonymous actor.
- `inconclusive`: the owner's own request did not succeed (the role may not perform the operation, or the id is wrong), the
  object was gone before a foreign write (its existence check was not 2xx), a write was rejected as invalid (400 or 422) with no
  body, an operation with no security requirement (public, or optional authentication) answered an actor with a non-2xx, or
  the target rate-limited a request of the cell (HTTP 429 from the actor, the owner or the existence read: "run again alone or
  later; this is not a denial", which comes before every other reason). Never a candidate.
- `ok`: the answer is what `expect` says. `failed`: no response. `blocked`: the guard refused an earlier cell of the class.
  `skipped`: a cell that was not sent, with its reason: a write cell that may not run here, a cell of a role with no token (left out
  when `--actors` is not given), a cell the run stopped before reaching. Each such cell has a row, so `counts.skipped` is the number
  of cells not run, and the summary's `cells` and `notes` say how many of the matrix's cells ran and that it is incomplete.

`results.json` (schema `deep-qa/role-matrix-results@1`) holds one row per cell and the counts, and, for a matrix built from a drafted skeleton, `spec` and `spec_security`. Every run merges into the previous
file: a cell's row and candidate are replaced only by a real judgement (`ok`, `leak`, `inconclusive`), so a rerun that sent nothing
(`skipped`, `blocked`, `failed`) keeps the earlier result and records `last_attempt`. `check --base URL --cell M-...` runs the actor and the owner of one leak again and prints
`{"reproduced": bool, ...}`: true when the actor is served again (for a write, right after a passed existence check; the owner's
later answer is evidence only). The verifier calls it once per attempt.

The schema (every key is required except an operation's `body`, and no other key is allowed; `validate` refuses anything else with
exit 5):

    {"schema": "deep-qa/role-matrix@2",
     "operations": [{"id": "GET /orders/{id}", "method": "GET", "path": "/orders/{id}", "params": ["id"], "secured": true,
                     "body": false}],
     "roles": ["alice", "bob", "anonymous"],
     "privileged": ["bob"],
     "owners": [{"object": "/orders/{}", "id": "1001", "role": "alice", "stale": false}],
     "cells": [{"id": "M-0a1b2c3d", "operation": "GET /orders/{id}", "actor": "bob", "object": "/orders/{}",
                "owner": "alice", "expect": "deny"}]}

- An **operation** is a row when its path holds at least one `{param}` (a collection route has no object and is left out). Its `id`
  is `METHOD /path/{param}`, the string `own --operation` takes. `secured` comes from the operation's own `security` when it has
  one (an empty list, or a list with an empty requirement `{}`, means the operation is public), else from the document's. `body` is
  true when the document gives the operation a `requestBody` (or an OpenAPI 2 `body` or `formData` parameter): only then does a
  400 or 422 on a write sent with no body tell the user to give one. It is optional so that an older matrix still loads; a row
  without it is guessed from the method (POST, PUT and PATCH take a body, DELETE does not).
- An **object** is named by the path up to and including the segment that holds the parameter, with the parameter written `{}`:
  `/orders/{id}` and `/orders/{id}/invoice` address the same object `/orders/{}`. Owners are unique per object and role: recording
  the same role and object again replaces the id and clears `stale`. Only an operation with exactly one path parameter has cells, since one id fills
  one parameter; an operation with several is kept as a row and never has a cell.
- **roles** are the roles of `scope.yml`, in its order, then `anonymous` (never a role of the scope). Role secrets are not read here.
- **privileged** are the roles that are legitimately served other roles' objects (an admin, a support role): `build --privileged ROLE`
  (repeatable) names them. They are scope roles, never `anonymous`. A privileged role's foreign cells expect `allow`, so its access is
  never a leak; a normal role's and anonymous cells still expect `deny`. Without the flag a rebuild keeps the earlier list.
- A **cell** is one actor (a role or `anonymous`) against one operation on one owned object. `expect` is `allow` when the actor owns
  the object, is privileged or the operation is not secured, else `deny`. The cell id is `M-` and 8 hex digits of the sha256 of
  `operation|actor|object|owner`, so a cell keeps its id when the owner's object id changes (a collision takes the next counter).
  `cells` is always derived from the other three keys, and `validate` refuses a file whose cells differ from that derivation.

Every bound is a constant below. An owner id is object data, not a secret, but it must be a plain path segment (letters, digits and
`._~@:+=,-`, no `..`, at most `MAX_ID_LEN` characters), must not hold the value of a role or target secret, and must not look like a
credential to `masking.mask_text`. Every text the commands print goes through `secrets_scrub`.

Exit codes: 0 ok, 2 usage (no run, no matrix yet, an operation or role that does not exist, a refused id or a file outside the
project, a base that is not an http(s) origin, a role that `--actors` names or the only roles left that has no token, an unknown cell, a
`--body` that is not a JSON file of the run folder or `.deep-qa/inputs/` for a write operation), 4 the yq reader is not installed, the matrix is locked, a failed sandbox reset, a Hurl image that
is missing, a `--body` that holds a literal credential, or a write check that is not allowed here, 5 a document or
matrix that cannot be read or breaks its bounds, 124-127 the guard's own code for a cell (the first one seen ends the exit code).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import common  # noqa: E402
from common import GUARD_CODES, loads_bounded, read_bounded_json, role_token, write_json_atomic  # noqa: E402
import api_cmd  # noqa: E402
import api_results  # noqa: E402
import app_model  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
from masking import mask_text_keep_refs, plain_text  # noqa: E402
import locking  # noqa: E402
import provision  # noqa: E402
import sandbox  # noqa: E402
import scanrun  # noqa: E402
import secrets_scrub  # noqa: E402

SCHEMA = "deep-qa/role-matrix@2"
SCHEMA_V1 = "deep-qa/role-matrix@1"        # still read, and written back as SCHEMA: an owner there has no `stale` flag
ANONYMOUS = "anonymous"
EXPECTATIONS = ("allow", "deny")
MAX_OPERATIONS = 2000
MAX_PARAMS = 8
MAX_PATH_LEN = 300
MAX_ROLES = 32
MAX_OWNERS = 500
MAX_CELLS = 40000
MAX_ID_LEN = 128
MAX_MATRIX_BYTES = 32 * 1024 * 1024
MATRIX_PARTS = ("api", "matrix")
NOTE_SURFACE = "api"            # the ledger surface of the matrix's notes: the report counts them against the api surface
MATRIX_NAME = "matrix.json"
RESULTS_NAME = "results.json"
RESULTS_SCHEMA = "deep-qa/role-matrix-results@1"
MAX_RESULTS_BYTES = 64 * 1024 * 1024
CELL_FILES = "hurl"                 # runs/<run>/api/matrix/hurl/<cell id>.hurl: what api_cmd.py hurl checks and copies
CANDIDATES_NAME = "api-matrix.json"
OUTCOMES = ("ok", "leak", "inconclusive", "failed", "blocked", "skipped")
MAX_LISTED = 50
LOCK_TIMEOUT_S = 10.0
STALE_REASON = "owner ids are stale after a reset: record them again with `own`"
MAX_BODY_BYTES = 64 * 1024
PARTIAL_SPEC_RATIO = 2            # `build` warns when the spec lists fewer than 1/PARTIAL_SPEC_RATIO of the app model's api routes
BODY_INPUTS = "inputs"            # `.deep-qa/inputs/`: where `remote.py put` leaves a file, so a body file may also lie directly there
REJECTED = (400, 422)             # a request the target rejected as invalid: a body may be missing

_ROLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", re.ASCII)
_PATH_RE = re.compile(r"/[A-Za-z0-9._~!$&'()*+,=:@/{}-]{0,%d}" % (MAX_PATH_LEN - 1), re.ASCII)
_PARAM_RE = re.compile(r"\{([A-Za-z0-9_.-]{1,64})\}", re.ASCII)
_ID_RE = re.compile(r"[A-Za-z0-9._~@:+=,-]{1,%d}" % MAX_ID_LEN, re.ASCII)
_OPERATION_RE = re.compile(r"([A-Za-z]+) (/\S*)", re.ASCII)
_CELL_RE = re.compile(r"M-[0-9a-f]{8}", re.ASCII)
_OPERATION_KEYS = frozenset(("id", "method", "path", "params", "secured"))
_OPERATION_KEYS_WITH_BODY = _OPERATION_KEYS | {"body"}      # `body` is optional: an older matrix has none
BODY_METHODS = ("POST", "PUT", "PATCH")                    # the guess for a row with no `body` key
_OWNER_KEYS_V1 = frozenset(("object", "id", "role"))
_OWNER_KEYS = _OWNER_KEYS_V1 | {"stale"}
_CELL_KEYS = frozenset(("id", "operation", "actor", "object", "owner", "expect"))
_TOP_KEYS = frozenset(("schema", "operations", "roles", "privileged", "owners", "cells"))
DRAFT_KEYS = frozenset(("spec_kind", "spec_security"))        # present together, only for a matrix built from a skeleton drafted from the app model
SPEC_DRAFTED = api_cmd.SPEC_KIND_DRAFTED
STALE_NOTE = "every cell answered 401: tokens may be stale: run `api_cmd.py login --all`"
DRAFT_SECURITY = tuple(api_results.DRAFT_SECURITY_NOTES)       # `declared by the tester` or `none`: the one set `api_results` words its candidates by (a drift would drop the label silently)
DRAFT_SECURITY_TESTER, DRAFT_SECURITY_NONE = app_model.DRAFT_SECURITY_TESTER, app_model.DRAFT_SECURITY_NONE      # the app model's named constants: nothing here indexes the tuple by position
DRAFT_NOTE = "the spec is drafted from the app model: no response schemas, so responses are not checked; an operation never seen is not tested"


# ---------------------------------------------------------------- operations

def path_params(path: str) -> Optional[List[str]]:
    """The parameter names of a path template, in order; None when the path is not one this module can use: a character outside
    the allowed set, a `.` or `..` segment, an unbalanced or empty brace, a repeated name, or more than `MAX_PARAMS` names."""
    if not isinstance(path, str) or _PATH_RE.fullmatch(path) is None:
        return None
    if any(segment in (".", "..") for segment in path.split("/")):
        return None
    names = _PARAM_RE.findall(path)
    rest = _PARAM_RE.sub("", path)
    if "{" in rest or "}" in rest or len(set(names)) != len(names) or len(names) > MAX_PARAMS:
        return None
    return names


def object_key(path: str) -> str:
    """The object a path addresses: the path up to and including its last segment that holds a parameter, parameters written `{}`."""
    segments = path.split("/")
    last = max((i for i, segment in enumerate(segments) if "{" in segment), default=len(segments) - 1)
    return _PARAM_RE.sub("{}", "/".join(segments[:last + 1]))


def operation_id(method: str, path: str) -> str:
    return "%s %s" % (method, path)


def _requirements(value: object, where: str) -> Optional[bool]:
    """Whether a `security` value demands a credential: True, or False for an empty list or a list with an empty requirement
    (anonymous access is allowed then); None when the key is absent. Stop 5 for a value that is not a list of objects."""
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise Stop(5, "%s: security is a list of requirement objects" % where)
    return bool(value) and all(len(item) > 0 for item in value)


def declares_body(operation: Mapping[str, Any], path_item: Mapping[str, Any]) -> bool:
    """Whether the document says the operation takes a request body: a `requestBody`, or a `body` or `formData` parameter (OpenAPI
    2), on the operation or inherited from its path item. A parameter that is a `$ref` is not followed."""
    if isinstance(operation.get("requestBody"), dict):
        return True
    for source in (operation, path_item):
        for parameter in source.get("parameters", ()) if isinstance(source.get("parameters"), list) else ():
            if isinstance(parameter, dict) and parameter.get("in") in ("body", "formData"):
                return True
    return False


def operations_of(document: object) -> Tuple[List[dict], Dict[str, int]]:
    """`(rows, counts)` for an OpenAPI document: one row per operation whose path holds a parameter, sorted by id, and
    `{"collections": routes without a parameter, "invalid": entries that could not be read, "multi_parameter": rows with more than
    one parameter}`. Stop 5 when the document has no paths object or has more than `MAX_OPERATIONS` rows."""
    paths_object = document.get("paths") if isinstance(document, dict) else None
    if not isinstance(paths_object, dict):
        raise Stop(5, "the OpenAPI document has no paths object")
    default = _requirements(document.get("security"), "the document")
    rows: Dict[str, dict] = {}
    counts = {"collections": 0, "invalid": 0, "multi_parameter": 0}
    for path, item in paths_object.items():
        params = path_params(path)
        if params is None or not isinstance(item, dict):
            counts["invalid"] += 1
            continue
        for method in app_model.HTTP_METHODS:
            operation = item.get(method.lower())
            if operation is None:
                continue
            if not isinstance(operation, dict):
                counts["invalid"] += 1
                continue
            if not params:
                counts["collections"] += 1
                continue
            own = _requirements(operation.get("security"), operation_id(method, path))
            secured = default if own is None else own
            rows[operation_id(method, path)] = {"id": operation_id(method, path), "method": method, "path": path,
                                                "params": params, "secured": bool(secured),
                                                "body": declares_body(operation, item)}
            if len(rows) > MAX_OPERATIONS:
                raise Stop(5, "the OpenAPI document has more than %d operations with an object parameter" % MAX_OPERATIONS)
            if len(params) > 1:
                counts["multi_parameter"] += 1
    return [rows[key] for key in sorted(rows)], counts


# ---------------------------------------------------------------- roles and owners

def scope_roles(scope: object) -> List[str]:
    """The role names of the scope, in its order, then `anonymous`. ValueError (exit 2) for a name that is not plain, a repeated
    name, `anonymous` itself or more than `MAX_ROLES` roles. No secret is read."""
    names: List[str] = []
    for role in getattr(scope, "roles", ()):
        name = role.get("name") if isinstance(role, Mapping) else None
        if not isinstance(name, str) or _ROLE_RE.fullmatch(name) is None:
            raise ValueError("scope.yml: a role name holds letters, digits, '.', '_' and '-' only")
        if name.lower() == ANONYMOUS:
            raise ValueError("scope.yml: the role name %s is reserved for the unauthenticated actor" % ANONYMOUS)
        if name in names:
            raise ValueError("scope.yml: the role %s is listed twice" % name)
        names.append(name)
    if len(names) + 1 > MAX_ROLES:
        raise ValueError("scope.yml has more than %d roles" % (MAX_ROLES - 1))
    return names + [ANONYMOUS]


def check_owner_id(value: str, root: Optional[Path] = None) -> str:
    """`value` when it may be recorded as the id of an owned object; ValueError (exit 2) otherwise. It is a plain path segment, not
    `.` or `..` and without `..`, at most `MAX_ID_LEN` characters, holds no secret value of the project and does not look like a
    credential. The message never repeats the value."""
    if not isinstance(value, str) or _ID_RE.fullmatch(value) is None or ".." in value or value == ".":
        raise ValueError("an owner id is 1 to %d characters of letters, digits and ._~@:+=,- (no '/', '..', '%%', white space, "
                         "control or other character): it becomes one path segment of a request" % MAX_ID_LEN)
    if secrets_scrub.holds_value(value, root) or secrets_scrub.scrub(value, root) != value:
        raise ValueError("that id holds a secret value or looks like a credential: record the id of an object, never a token")
    return value


# ---------------------------------------------------------------- cells

def derive_cells(operations: Sequence[Mapping[str, Any]], roles: Sequence[str], owners: Sequence[Mapping[str, Any]],
                 privileged: Sequence[str] = ()) -> List[dict]:
    """Every actor of `roles` against every operation with one parameter on every owned object of that operation, sorted by
    operation, object, owner, actor. `expect` is `allow` for the owner, for a privileged role and for an operation that is not
    secured."""
    cells: List[dict] = []
    taken = set()
    for operation in sorted(operations, key=lambda row: row["id"]):
        if len(operation["params"]) != 1:
            continue
        key = object_key(operation["path"])
        for owner in sorted((o for o in owners if o["object"] == key), key=lambda o: o["role"]):
            for actor in roles:
                expect = "allow" if (not operation["secured"] or actor == owner["role"] or actor in privileged) else "deny"
                base = "%s|%s|%s|%s" % (operation["id"], actor, key, owner["role"])
                counter = 0
                while True:
                    digest = hashlib.sha256((base if counter == 0 else "%s|%d" % (base, counter)).encode("utf-8")).hexdigest()
                    cell_id = "M-" + digest[:8]
                    if cell_id not in taken:
                        break
                    counter += 1
                taken.add(cell_id)
                cells.append({"id": cell_id, "operation": operation["id"], "actor": actor, "object": key,
                              "owner": owner["role"], "expect": expect})
                if len(cells) > MAX_CELLS:
                    raise Stop(2, "the matrix would hold more than %d cells: record fewer owners or narrow the spec" % MAX_CELLS)
    return cells


def assemble(operations: Sequence[dict], roles: Sequence[str], owners: Sequence[dict],
             privileged: Sequence[str] = (), draft: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """The matrix for these rows. `draft` is `{"spec_kind": "drafted", "spec_security": ...}` for a matrix built from a skeleton drafted
    from the app model (see `drafted_of`); without it the matrix has neither key."""
    matrix = {"schema": SCHEMA, "operations": list(operations), "roles": list(roles), "privileged": list(privileged),
              "owners": list(owners), "cells": derive_cells(operations, roles, owners, privileged)}
    if draft:
        matrix.update({key: draft[key] for key in sorted(DRAFT_KEYS)})
    return matrix


def drafted_of(document: object, operations: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, str]]:
    """`{"spec_kind", "spec_security"}` when the OpenAPI document is a skeleton drafted from the app model (`x-deep-qa-draft` is true
    at its top level), else None. The security statement is read from the parsed rows, never from the file's own `x-deep-qa-security`
    text: `declared by the tester` when at least one operation row is `secured`, else `none` (no operation asks for a credential, so no
    cell denies anyone). A file that says one and holds the other is therefore labelled by what it holds."""
    if not isinstance(document, dict) or document.get(api_cmd.DRAFT_MARKER) is not True:
        return None
    declared = any(row.get("secured") is True for row in operations)
    return {"spec_kind": SPEC_DRAFTED, "spec_security": DRAFT_SECURITY_TESTER if declared else DRAFT_SECURITY_NONE}


def label_of(matrix: Mapping[str, Any]) -> Dict[str, Any]:
    """What a summary says about the spec of a drafted matrix: `spec`, `spec_security` and the notes that must travel with it; `{}`
    for a matrix built from a real spec. Declared by the tester: a leak is real, that the route needs a credential is the tester's
    claim. `none`: no operation requires a credential, so no cell denies anyone and the matrix can find no leak."""
    if matrix.get("spec_kind") != SPEC_DRAFTED:
        return {}
    notes = [DRAFT_NOTE]
    if matrix["spec_security"] == "none":
        notes.append("the draft declares no security requirement, so every cell expects the actor to be served and no leak can be found: "
                     "export again with --secure-all (and --public for the open routes) and build again")
    else:
        notes.append("security is declared by the tester, not read from the app: a leak is real, but that the route requires a credential "
                     "is the tester's statement, and the report says so")
    return {"spec": SPEC_DRAFTED, "spec_security": matrix["spec_security"], "spec_notes": notes}


# ---------------------------------------------------------------- the file

def _bad(reason: str) -> Stop:
    return Stop(5, "the role matrix is not usable (%s): remove it and run build again" % reason)


def validate(data: object) -> Dict[str, Any]:
    """`data` when it is a well-formed `deep-qa/role-matrix@2` (or `@1`, whose owners have no `stale` flag); Stop 5 for an unknown
    version, a missing or extra key, a value of the wrong type, a count over a bound, an owner that does not fit the operations or
    roles, or cells that are not what the other keys derive."""
    if not isinstance(data, dict):
        raise _bad("not an object")
    if data.get("schema") not in (SCHEMA, SCHEMA_V1):
        raise Stop(5, "the role matrix has the schema %s, not %s" % (secrets_scrub.scrub(str(data.get("schema"))[:60]), SCHEMA))
    owner_keys = _OWNER_KEYS if data["schema"] == SCHEMA else _OWNER_KEYS_V1
    if set(data) not in (_TOP_KEYS, _TOP_KEYS | DRAFT_KEYS):
        raise _bad("keys differ from the schema")
    if set(data) != _TOP_KEYS and (data["spec_kind"] != SPEC_DRAFTED or data["spec_security"] not in DRAFT_SECURITY):
        raise _bad("the spec label is malformed")
    operations, roles, owners, cells = data["operations"], data["roles"], data["owners"], data["cells"]
    privileged = data["privileged"]
    if not all(isinstance(v, list) for v in (operations, roles, owners, cells, privileged)):
        raise _bad("operations, roles, privileged, owners and cells are lists")
    if len(operations) > MAX_OPERATIONS or len(owners) > MAX_OWNERS or len(cells) > MAX_CELLS or not 1 <= len(roles) <= MAX_ROLES:
        raise _bad("a list is over its bound")
    if not all(isinstance(r, str) and (r == ANONYMOUS or _ROLE_RE.fullmatch(r)) for r in roles) or roles[-1] != ANONYMOUS \
            or len(set(roles)) != len(roles) or any(r.lower() == ANONYMOUS for r in roles[:-1]):
        raise _bad("roles are the scope's roles, then anonymous once")
    if not all(isinstance(r, str) and r in roles[:-1] for r in privileged) or len(set(privileged)) != len(privileged):
        raise _bad("privileged are distinct roles of the scope, never anonymous")
    seen_ops = set()
    for row in operations:
        if not isinstance(row, dict) or set(row) not in (_OPERATION_KEYS, _OPERATION_KEYS_WITH_BODY) \
                or not isinstance(row.get("body", False), bool) or not isinstance(row["secured"], bool) \
                or row["method"] not in app_model.HTTP_METHODS or not isinstance(row["path"], str) \
                or path_params(row["path"]) != row["params"] or not row["params"] \
                or row["id"] != operation_id(row["method"], row["path"]) or row["id"] in seen_ops:
            raise _bad("an operation row is malformed")
        seen_ops.add(row["id"])
    objects = {object_key(row["path"]) for row in operations}
    seen_owners = set()
    for owner in owners:
        if not isinstance(owner, dict) or set(owner) != owner_keys or owner["role"] not in roles[:-1] \
                or not isinstance(owner.get("stale", False), bool) \
                or owner["object"] not in objects or not isinstance(owner["id"], str) \
                or _ID_RE.fullmatch(owner["id"]) is None or ".." in owner["id"] or owner["id"] == "." \
                or (owner["object"], owner["role"]) in seen_owners:
            raise _bad("an owner record is malformed")
        seen_owners.add((owner["object"], owner["role"]))
    for cell in cells:
        if not isinstance(cell, dict) or set(cell) != _CELL_KEYS or not isinstance(cell["id"], str) \
                or _CELL_RE.fullmatch(cell["id"]) is None or cell["expect"] not in EXPECTATIONS:
            raise _bad("a cell is malformed")
    try:
        derived = derive_cells(operations, roles, owners, privileged)
    except Stop:
        raise _bad("more cells than the bound")
    if derived != cells:
        raise _bad("the cells are not what the operations, roles and owners derive")
    return data


def upgrade(data: Dict[str, Any]) -> Dict[str, Any]:
    """A valid matrix as `SCHEMA`: a `@1` file's owners get `stale: false` (nothing was reset under them that anyone knew of)."""
    if data["schema"] == SCHEMA:
        return data
    return {**data, "schema": SCHEMA, "owners": [{**owner, "stale": False} for owner in data["owners"]]}


def matrix_path(run_dir: Path) -> Path:
    return run_dir.joinpath(*MATRIX_PARTS) / MATRIX_NAME


def load(run_dir: Path, required: bool = True) -> Optional[Dict[str, Any]]:
    """The validated matrix of the run, as `SCHEMA` (see `upgrade`). Missing: Stop 2 telling to run `build` first (`required`), else None. A file that is a
    link, not a regular file, larger than `MAX_MATRIX_BYTES`, not strict UTF-8 JSON or not valid: Stop 5."""
    path = matrix_path(run_dir)
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        if required:
            raise Stop(2, "no role matrix yet: run role_matrix.py build --run <run> --spec <openapi file> first")
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MATRIX_BYTES:
        raise Stop(5, "the role matrix is not a regular file of at most %d bytes" % MAX_MATRIX_BYTES)
    try:
        data = loads_bounded(path.read_bytes().decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise Stop(5, "the role matrix is not valid JSON: remove it and run build again")
    return upgrade(validate(data))


def save(run_dir: Path, matrix: Dict[str, Any]) -> Path:
    """Validate and write the matrix atomically."""
    validate(matrix)
    if secrets_scrub.holds_value(json.dumps(matrix)):
        raise Stop(5, "the matrix would hold the value of a role or target secret (a path or an id): nothing was written")
    path = matrix_path(run_dir)
    os.makedirs(str(path.parent), mode=0o755, exist_ok=True)
    write_json_atomic(path, matrix)
    return path


def read_spec(path: Path, run: str) -> object:
    """The OpenAPI document at `path` as parsed JSON: a `.yaml` or `.yml` file through the hardened yq reader, anything else as
    strict UTF-8 JSON. Stop 4 when yq is not installed, Stop 5 for a document that cannot be read."""
    if path.suffix.lower() in (".yml", ".yaml"):
        try:
            return app_model.yaml_to_json(path, run)
        except app_model.Exit as exc:
            raise Stop(exc.code, exc.message)
        except provision.NotInstalled as exc:
            raise Stop(4, str(exc))
    try:
        return loads_bounded(path.read_bytes().decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise Stop(5, "the spec is not valid JSON or YAML text")


def _say(payload: object) -> None:
    sys.stdout.write(secrets_scrub.scrub_document(payload) + "\n")                # the parsed form: a path that ends in `:` or a number under a key named `token_budget` stays what it is


# ---------------------------------------------------------------- commands

def _privileged(args: argparse.Namespace, roles: Sequence[str], before: Optional[Mapping[str, Any]]) -> List[str]:
    """The privileged roles after `build`: the ones named by `--privileged` (each a scope role, never `anonymous`), none with
    `--no-privileged`, else the earlier list as far as its roles still exist (a rebuild after a spec change must not turn an admin's
    access into leaks)."""
    asked = list(dict.fromkeys(getattr(args, "privileged", None) or []))
    if asked and getattr(args, "no_privileged", False):
        raise ValueError("--privileged and --no-privileged exclude each other")
    for name in asked:
        if name not in roles[:-1]:
            raise ValueError("--privileged names a role of scope.yml, never anonymous: %s" % secrets_scrub.scrub(str(name)[:60]))
    if asked:
        return asked
    if getattr(args, "no_privileged", False) or before is None:
        return []
    return [r for r in before["privileged"] if r in roles[:-1]]


def partial_spec_warning(root: Path, document: object, operations: Sequence[Mapping[str, Any]], counts: Mapping[str, int]) -> Optional[str]:
    """The sentence that says the spec covers only part of the app, or None. It compares the operations of the spec (the rows with an
    object parameter and the collection routes `build` left out) with the `api` operations of the project's app model, and warns when
    the spec lists fewer than half of them (`PARTIAL_SPEC_RATIO`). No warning when there is no usable app model, when the model holds no
    api route, or when the spec is a skeleton drafted from the model itself (it holds the model's own routes by construction)."""
    if isinstance(document, dict) and document.get(api_cmd.DRAFT_MARKER) is True:
        return None
    try:
        model = app_model.load(root)
    except ValueError:
        return None
    routes = sum(1 for node in model["nodes"].values() if node.get("surface") == "api" and node.get("kind") == "operation")
    listed = len(operations) + counts["collections"]
    if routes == 0 or listed * PARTIAL_SPEC_RATIO >= routes:
        return None
    return ("the spec lists %d operations but the app model holds %d api routes: the matrix covers only part of the app, and a route "
            "missing from the spec has no cell; build from a fuller spec" % (listed, routes))


def cmd_build(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    roles = scope_roles(cmdkit.need_scope(root))
    spec = cmdkit.file_arg(root, args.spec, "--spec", app_model.MAX_SPEC_BYTES)
    document = read_spec(spec, args.run)
    operations, counts = operations_of(document)
    draft = drafted_of(document, operations)
    warning = partial_spec_warning(root, document, operations, counts)
    path = matrix_path(run_dir)
    with locking.locked(path, LOCK_TIMEOUT_S):
        before = load(run_dir, required=False)
        objects = {object_key(row["path"]) for row in operations if len(row["params"]) == 1}
        kept, dropped = [], 0
        for owner in (before or {}).get("owners", []):
            if owner["role"] in roles[:-1] and owner["object"] in objects:
                kept.append(owner)
            else:
                dropped += 1
        privileged = _privileged(args, roles, before)
        save(run_dir, assemble(operations, roles, kept, privileged, draft))
        matrix = load(run_dir)
    _say({**label_of(matrix), "matrix": "/".join(MATRIX_PARTS + (MATRIX_NAME,)), "operations": len(matrix["operations"]), "roles": matrix["roles"],
          "privileged": matrix["privileged"], "owners": len(matrix["owners"]), "cells": len(matrix["cells"]), "dropped_owners": dropped, **{
              "collections_left_out": counts["collections"], "invalid_entries": counts["invalid"],
              "multi_parameter_rows_without_cells": counts["multi_parameter"]}, **({"warnings": [warning]} if warning else {})})
    if warning:
        cmdkit.warn(warning)
    return 0


def _operation_arg(value: str) -> str:
    found = _OPERATION_RE.fullmatch(value.strip()) if isinstance(value, str) else None
    if found is None:
        raise ValueError("--operation is 'METHOD /path/{param}', for example 'GET /orders/{id}'")
    return operation_id(found.group(1).upper(), found.group(2))


def cmd_own(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    roles = scope_roles(cmdkit.need_scope(root))
    wanted = _operation_arg(args.operation)
    object_id = check_owner_id(args.id, root)
    with locking.locked(matrix_path(run_dir), LOCK_TIMEOUT_S):
        matrix = load(run_dir)
        if matrix["roles"] != roles:
            raise Stop(2, "the roles of scope.yml changed since build: run build again")
        if args.role not in roles[:-1]:
            raise Stop(2, "no such role in scope.yml: %s (anonymous owns nothing)" % secrets_scrub.scrub(str(args.role)[:60]))
        row = next((r for r in matrix["operations"] if r["id"] == wanted), None)
        if row is None:
            raise Stop(2, "the matrix has no operation %s: it lists operations whose path holds a parameter, see show" %
                       secrets_scrub.scrub(wanted[:120]))
        if len(row["params"]) != 1:
            raise Stop(2, "%s has %d path parameters: an owner records the id of one" % (secrets_scrub.scrub(wanted[:120]),
                                                                                        len(row["params"])))
        key = object_key(row["path"])
        owners = [o for o in matrix["owners"] if not (o["object"] == key and o["role"] == args.role)]
        owners.append({"object": key, "id": object_id, "role": args.role, "stale": False})
        if len(owners) > MAX_OWNERS:
            raise Stop(2, "the matrix holds at most %d owners" % MAX_OWNERS)
        owners.sort(key=lambda o: (o["object"], o["role"]))
        save(run_dir, assemble(matrix["operations"], roles, owners, matrix["privileged"],
                               {k: matrix[k] for k in DRAFT_KEYS} if DRAFT_KEYS <= set(matrix) else None))
        matrix = load(run_dir)
    _say({"owner": {"object": key, "id": object_id, "role": args.role}, "owners": len(matrix["owners"]),
          "cells": len(matrix["cells"])})
    return 0


def coverage(matrix: Mapping[str, Any], roles_left_out: Sequence[str] = ()) -> Dict[str, Any]:
    """What the matrix leaves untested, so that a green run is not read as full coverage: `operations` rows, how many have cells
    (`with_cells`), and the first `MAX_LISTED` of those with none, each with its reason: several path parameters (one id fills one
    parameter, so there is no cell) or no owner recorded for the object yet. Routes with no parameter are not rows at all;
    `build` counts them as `collections_left_out`. `roles_left_out` is the roles a run left out because no token could be found for
    them; the key is there only when a run left one out. (It is not called `roles_without_token`: a key with `token` in its name has its
    strings hidden by the printer's masker, and the role names would print as `***`.)"""
    owned = {o["object"] for o in matrix["owners"]}
    without: List[Dict[str, str]] = []
    several = 0
    for row in matrix["operations"]:
        if len(row["params"]) != 1:
            several += 1
            without.append({"operation": row["id"], "why": "%d path parameters: one id fills one parameter, so it has no cell"
                                                           % len(row["params"])})
        elif object_key(row["path"]) not in owned:
            without.append({"operation": row["id"], "why": "no owner recorded for %s: run own" % object_key(row["path"])})
    found = {"operations": len(matrix["operations"]), "with_cells": len(matrix["operations"]) - len(without),
             "multi_parameter": several, "without_cells_total": len(without), "without_cells": without[:MAX_LISTED]}
    if roles_left_out:
        found["roles_left_out"] = sorted(roles_left_out)
    return found


def cmd_show(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    matrix = load(cmdkit.need_run(root, args.run))
    expected: Dict[str, int] = {}
    for cell in matrix["cells"]:
        expected[cell["expect"]] = expected.get(cell["expect"], 0) + 1
    shown = {**label_of(matrix), "schema": matrix["schema"], "roles": matrix["roles"], "privileged": matrix["privileged"], "operations": matrix["operations"],
             "owners": matrix["owners"], "stale_owners": sum(1 for o in matrix["owners"] if o["stale"]),
             "cell_count": len(matrix["cells"]), "expect": expected, "coverage": coverage(matrix)}
    if args.cells:
        shown["cells"] = matrix["cells"]
    if args.results:
        results_path = matrix_path(cmdkit.need_run(root, args.run)).with_name(RESULTS_NAME)
        rows = _load_results(results_path)
        shown["results"] = ({"present": True, "counts": {name: sum(1 for r in rows if r["outcome"] == name) for name in OUTCOMES}, "cells": rows}
                            if rows else {"present": False, "unreadable": True} if rows is None else {"present": False})
    _say(shown)
    return 0


# ---------------------------------------------------------------- running the cells

class ResetFailed(Exception):
    """`sandbox.py reset` did not succeed after a write cell: the next cell would see the changed state."""


def reset_sandbox(root: Path, run_id: str) -> None:
    """`sandbox.py reset` for the run, in this process. ResetFailed when it does not succeed."""
    args = argparse.Namespace(root_path=root, run=run_id)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            sandbox.cmd_reset(args)
    except sandbox.Exit as exc:
        raise ResetFailed("the sandbox reset failed (exit %d): %s" % (exc.code, plain_text(exc.message, 200)))
    except Exception as exc:                  # whatever else the reset raises: the state is unknown, the run must stop
        raise ResetFailed("the sandbox reset failed: %s" % plain_text(str(exc) or type(exc).__name__, 200))


def cell_class(row: Mapping[str, Any]) -> str:
    """The guard class of a cell: `observe` for GET, HEAD and OPTIONS, `mutate` for a write."""
    return "observe" if row["method"] in api_cmd.HURL_OBSERVE_METHODS else "mutate"


def concrete_path(row: Mapping[str, Any], owner_id: str) -> str:
    """The path of an operation with its one parameter filled by the owner's object id."""
    return _PARAM_RE.sub(lambda _found: owner_id, row["path"])


def cell_request(row: Mapping[str, Any], owner_id: str, actor: str, body: Optional[str] = None,
                 scheme: str = "Bearer") -> Tuple[str, Optional[str]]:
    """`(Hurl file text, role)` of one cell: the request on the owner's object, the credential as `{{token}}` after the scheme word
    (`Bearer`, or the `JWT` of the actor's login recipe: `common.auth_header`) unless the actor is
    `anonymous` (no Authorization line, and the role is None, so the run has no `--role` and no secrets file), `HTTP *` and a
    capture of the status. A body is sent only when `--body` named one for the operation (`body` is its compact JSON text, one
    line); the matrix invents none."""
    role = None if actor == ANONYMOUS else actor
    lines = ["%s {{base_url}}%s" % (row["method"], concrete_path(row, owner_id))]
    if role is not None:
        lines.append(common.auth_header(None, role, {}, token="{{token}}", scheme=scheme))
    if body is not None:
        lines += ["Content-Type: application/json", body]
    lines += ["HTTP *", "[Captures]", "status: status"]
    text = "\n".join(lines) + "\n"
    if role is None and "Authorization" in text:
        raise Stop(5, "an anonymous cell would carry a credential: refused")
    return text, role


def _served(status: Optional[int]) -> bool:
    return status is not None and 200 <= status < 300


def judge(cell: Mapping[str, Any], status: Optional[int], owner_status: Optional[int], needs_body: bool = False) -> Tuple[str, str]:
    """`(outcome, reason)` of a cell that got a response `status`, given what the owner's own request got (`owner_status`, None when
    it did not run or had no response). The owner's own cell is `ok` when it succeeded and `inconclusive` otherwise: the role
    may not perform the operation, or the id is wrong. A foreign cell cannot be judged unless the owner succeeded. With `expect`
    `deny` it is a `leak` when the actor was served (2xx), `inconclusive` when the target failed (5xx: that is no denial) and `ok`
    otherwise; with `expect` `allow` (the operation has no security
    requirement, so the cell may be public or take optional authentication) a 2xx is `ok` and any other answer is
    `inconclusive`, never a candidate. `needs_body` is true for a write cell that was sent with no body: an owner's own request that
    was rejected as invalid (400 or 422) then says to give one. HTTP 429, from the actor or the owner, is the target's rate limit and
    no access decision: the cell is `inconclusive` for that reason, which comes before every other (a 429 is not "a denial", not "the
    role may not perform it", not "the owner failed")."""
    if status == RATE_LIMITED or owner_status == RATE_LIMITED:
        return "inconclusive", RATE_LIMITED_REASON
    if cell["actor"] == cell["owner"]:
        if _served(status):
            return "ok", ""
        if needs_body and status in REJECTED:
            return "inconclusive", BODY_HINT_OWNER + " (HTTP %d)" % status
        return "inconclusive", "the owner's own request got HTTP %s: the role may not perform this operation, or the id is wrong" % status
    if not _served(owner_status):
        shown = "no response" if owner_status is None else "HTTP %d" % owner_status
        return "inconclusive", "the owner's own request did not succeed (%s), so this cell cannot be judged" % shown
    if cell["expect"] == "deny":
        if _served(status):
            return "leak", ""
        if status is not None and status >= 500:
            return "inconclusive", "the target answered HTTP %d: a server error is no denial, so this cell cannot be judged" % status
        return "ok", ""
    if _served(status):
        return "ok", ""
    return "inconclusive", ("an operation with no security requirement answered HTTP %s: it may take optional authentication; "
                            "not a candidate" % status)


RATE_LIMITED = 429
RATE_LIMITED_REASON = "the target rate-limited the request: run again alone or later; this is not a denial"
UNJUDGED_REJECTION = ("the target refused the request before deciding access (HTTP %d); this is not a denial: check the route by hand")
BODY_HINT_OWNER = "the owner's own request was rejected as invalid: give a body with `--body`"
GONE_REASON = "the object was gone before the request: it is missing (the owner's read of it got %s), so this cell cannot be judged"


def _shown(status: Optional[int]) -> str:
    return "no response" if status is None else "HTTP %d" % status


def judge_write(cell: Mapping[str, Any], status: int, existence: Optional[int], checked: bool,
                needs_body: bool = False, no_body: bool = False) -> Tuple[str, str]:
    """`(outcome, reason)` of a foreign write cell that got a response `status`. `existence` is what the owner's read of the same
    object got immediately before (None: no response), `checked` says whether such a read exists (an object with no read
    operation has none). A write to an object that was not there is never judged: `inconclusive`. With `expect` `deny` a 2xx is a
    `leak`; a 5xx is no denial; a 404 or 410 is a denial only after a passed existence check (without one the object may never
    have been there, so it stays `inconclusive`); a 400 or 422 on a write sent with no body (`no_body`) is not a denial either, since
    validation may run before the access check: it says to give a body only when the operation takes one (`needs_body`); any other
    answer is `ok`. The two flags are not independent: `needs_body` is `no_body` and the operation takes a body (`_Cells.needs_body`),
    and it only picks the wording of a no-body rejection, so it matters only when `no_body` is set (a write sent with a body is
    judged as before whatever `needs_body` says). With `expect` `allow` it is as `judge` says. HTTP 429 from the write or
    from the existence read is `inconclusive` for the rate limit, before the "gone" reason: a read that was refused says nothing about
    the object."""
    if status == RATE_LIMITED or existence == RATE_LIMITED:
        return "inconclusive", RATE_LIMITED_REASON
    if checked and not _served(existence):
        return "inconclusive", GONE_REASON % _shown(existence)
    if cell["expect"] != "deny":
        return judge(cell, status, 200)
    if _served(status):
        return "leak", ""
    if status >= 500:
        return "inconclusive", "the target answered HTTP %d: a server error is no denial, so this cell cannot be judged" % status
    if no_body and status in REJECTED:                  # `needs_body` is `no_body` and a body the operation takes: it only picks the wording
        if needs_body:
            return "inconclusive", ("the request was rejected as invalid (HTTP %d) before access could be judged: give a body with "
                                    "`--body`" % status)
        return "inconclusive", UNJUDGED_REJECTION % status
    if status in (404, 410) and not checked:
        return "inconclusive", ("HTTP %d, and the object has no read operation, so it cannot be checked that the object was there: "
                                "a missing object is not a denial" % status)
    return "ok", ""


class _Cells:
    """The sending side of a run or a check: one guarded Hurl run per cell, a reset after each write cell."""

    def __init__(self, root: Path, run_dir: Path, run_id: str, matrix: Mapping[str, Any], base: str, host: str, port: int,
                 environ: Mapping[str, str], writes: bool, flow: Optional[str] = None,
                 bodies: Optional[Mapping[str, str]] = None) -> None:
        self.root, self.run_dir, self.run_id, self.base, self.environ = root, run_dir, run_id, base, environ
        self.operations = {row["id"]: row for row in matrix["operations"]}
        self.owner_ids = {(o["object"], o["role"]): o["id"] for o in matrix["owners"]}
        self.stale = {(o["object"], o["role"]) for o in matrix["owners"] if o["stale"]}      # ids that a reset may have taken away
        self.all_cells = list(matrix["cells"])
        self.bodies = dict(bodies or {})              # operation id -> compact JSON text, from `--body`
        self.on_sandbox = api_cmd.on_sandbox(root, run_id, host, port)
        self.writes_flag = writes
        self.flow = flow                          # the flow whose granted approval the guard looks for; the cells' guard runs carry it
        self.blocked: Dict[str, int] = {}
        self.first_guard: Optional[int] = None

    def row_of(self, cell: Mapping[str, Any]) -> Mapping[str, Any]:
        return self.operations[cell["operation"]]

    def object_id(self, cell: Mapping[str, Any]) -> str:
        return self.owner_ids[(cell["object"], cell["owner"])]

    def path_of(self, cell: Mapping[str, Any]) -> str:
        return concrete_path(self.row_of(cell), self.object_id(cell))

    def needs_body(self, cell: Mapping[str, Any]) -> bool:
        """A write cell that is sent with no body although its operation takes one: a 400 or 422 for it may only mean that one is
        missing. An operation takes one when the document says so (the row's `body`); a row from a matrix with no such key is
        guessed from the method (POST, PUT, PATCH), so a DELETE with no `requestBody` is never told to give a body."""
        row = self.row_of(cell)
        takes = row["body"] if "body" in row else row["method"] in BODY_METHODS
        return self.sent_without_body(cell) and takes

    def sent_without_body(self, cell: Mapping[str, Any]) -> bool:
        """A write cell that is sent with no body (`--body` named none for its operation): a 400 or 422 for it may come from
        validation that runs before the access check, whether or not the operation takes a body."""
        return cell_class(self.row_of(cell)) == "mutate" and cell["operation"] not in self.bodies

    def is_stale(self, cell: Mapping[str, Any]) -> bool:
        return (cell["object"], cell["owner"]) in self.stale

    def existence_cell(self, cell: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
        """The owner's own GET cell on the object of `cell`, the read that says whether the object is there before a write: the
        operation on the same path first, then the one on the object's own path, then the first GET by id. None when the object
        has no read operation."""
        gets = [c for c in self.all_cells if c["actor"] == c["owner"] == cell["owner"] and c["object"] == cell["object"]
                and self.row_of(c)["method"] == "GET"]
        own_path = self.row_of(cell)["path"]
        gets.sort(key=lambda c: (self.row_of(c)["path"] != own_path, _PARAM_RE.sub("{}", self.row_of(c)["path"]) != cell["object"],
                                 c["operation"]))
        return gets[0] if gets else None

    def mark_stale(self) -> Optional[str]:
        """After a reset every owner's recorded id is in doubt: the flag is set in memory and in `matrix.json`. The reason when the
        file could not be written (the next run would trust ids that a reset may have taken away)."""
        self.stale = set(self.owner_ids)
        try:
            with locking.locked(matrix_path(self.run_dir), LOCK_TIMEOUT_S):
                matrix = load(self.run_dir)
                if all(o["stale"] for o in matrix["owners"]):
                    return None
                matrix = {**matrix, "owners": [{**o, "stale": True} for o in matrix["owners"]]}
                save(self.run_dir, matrix)
        except (Stop, OSError, locking.LockTimeout) as exc:
            return "the owner ids could not be marked stale: %s" % plain_text(getattr(exc, "message", None) or str(exc), 160)
        return None

    def may_not_run(self, cell: Mapping[str, Any]) -> Optional[str]:
        """Why a cell is not sent at all, or None. A write cell needs `--writes` and the run's own sandbox."""
        if cell_class(self.row_of(cell)) != "mutate":
            return None
        if not self.writes_flag:
            return "a write cell: pass --writes to run it (the run's own sandbox only)"
        if not self.on_sandbox:
            return "a write cell: only the run's own sandbox gets write cells, this base is not it"
        return None

    def roles_needed(self, cells: Sequence[Mapping[str, Any]]) -> List[str]:
        return sorted({c[k] for c in cells for k in ("actor", "owner") if c[k] != ANONYMOUS})

    def roles_without_token(self, cells: Sequence[Mapping[str, Any]]) -> Dict[str, str]:
        """`{role: reason}` for each role of `cells` (an actor or an owner) whose token cannot be found: the environment first, then the
        token a login stored (a cookie-session role has none). The reason names the role and the variable, never a value."""
        scope = cmdkit.need_scope(self.root)
        missing: Dict[str, str] = {}
        for name in self.roles_needed(cells):
            try:
                role_token(scope, name, self.environ, self.root, self.run_id)
            except ValueError as exc:
                missing[name] = plain_text(str(exc), 200)
        return missing

    def need_tokens(self, cells: Sequence[Mapping[str, Any]]) -> None:
        missing = self.roles_without_token(cells)
        if missing:
            raise Stop(2, next(iter(missing.values())))

    def play(self, cell: Mapping[str, Any]) -> Dict[str, Any]:
        """Send one cell and, for a write cell that was sent, reset the sandbox. The answer: `status` (None without a response),
        `excerpt`, `folder` (the Hurl run, relative to the run) and `guard` (the guard's own exit code, when it did not run the
        tool); `reset_failed` carries the reason when the reset after a write did not succeed."""
        row = self.row_of(cell)
        text, role = cell_request(row, self.object_id(cell), cell["actor"], self.bodies.get(cell["operation"]),
                                  common.auth_scheme(self.run_dir, cell["actor"]))
        try:
            kind = api_cmd.check_hurl(text)
        except api_cmd.Refused as exc:
            return {"status": None, "excerpt": "", "folder": None, "skipped": "the Hurl gate refuses this cell: %s" % exc}
        if kind != cell_class(row):
            raise Stop(5, "a cell file and its operation disagree on the guard class")
        folder = self.run_dir.joinpath(*MATRIX_PARTS, CELL_FILES)
        os.makedirs(str(folder), mode=0o755, exist_ok=True)
        path = folder / (cell["id"] + ".hurl")
        path.write_text(text, encoding="utf-8")
        args = argparse.Namespace(run=self.run_id, target=self.base, file=[str(path)], role=role, dry_run=False, flow=self.flow)
        answer: Dict[str, Any] = {"status": None, "excerpt": "", "folder": None}
        # from here a write may have been sent: whatever happens next (a Stop, an error), the reset still runs
        try:
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                code = api_cmd.cmd_hurl(args, self.root, self.environ)
            if code in GUARD_CODES:
                answer["guard"] = code
            elif code not in (0, api_cmd.HURL_FAILED, api_cmd.HURL_NO_REPORT):         # Hurl ran: a failed run reads as its response (or none), as it did when those were 0
                raise Stop(5, "api_cmd.py hurl ended with exit %d" % code)
            else:
                try:
                    out = Path(json.loads(printed.getvalue().strip().splitlines()[-1])["out"]).resolve()
                    out.relative_to(self.run_dir.resolve())
                except (ValueError, KeyError, IndexError, TypeError):
                    raise Stop(5, "api_cmd.py hurl printed no run folder")
                answer.update(api_results.hurl_response(out))
                answer["folder"] = out.relative_to(self.run_dir.resolve()).as_posix()
        except BaseException as exc:
            failed = self._reset_after(row, answer)
            if failed is not None:
                exc.reset_failed = failed                   # type: ignore[attr-defined]
            raise
        self._reset_after(row, answer)
        return answer

    def _reset_after(self, row: Mapping[str, Any], answer: Dict[str, Any]) -> Optional[str]:
        """Reset the sandbox after a write cell that may have been sent (not after one the guard did not run) and mark every owner
        stale; the reason when the reset failed or the flag could not be written, also kept in `answer["reset_failed"]`."""
        if cell_class(row) != "mutate" or answer.get("guard") in (125, 126, 127):
            return None
        failed: Optional[str] = None
        try:
            reset_sandbox(self.root, self.run_id)
        except ResetFailed as exc:
            failed = str(exc)
        marked = self.mark_stale()                     # also after a failed reset: the state is unknown then
        failed = failed or marked
        if failed is not None:
            answer["reset_failed"] = failed
        return failed

    def guard_seen(self, code: int, cls: str) -> None:
        if self.first_guard is None:
            self.first_guard = code
        if code == 125:
            self.blocked[cls] = code


def _last_cells(matrix: Mapping[str, Any]) -> Dict[str, Mapping[str, Any]]:
    return {c["id"]: c for c in matrix["cells"]}


def _row(cell: Mapping[str, Any], cls: str) -> Dict[str, Any]:
    return {"cell": cell["id"], "operation": cell["operation"], "actor": cell["actor"], "owner": cell["owner"],
            "object": cell["object"], "expect": cell["expect"], "class": cls, "outcome": "failed", "status": None,
            "owner_status": None, "reason": "", "folder": None}


class _Execution:
    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.hits: List[Dict[str, Any]] = []
        self.stopped: Optional[Tuple[int, str]] = None
        self.stale_group_count = 0                                 # the groups (an operation on one owner's object) left out as stale
        self.stale_groups: Dict[Tuple[str, str], str] = {}        # (owner, object) -> the first operation that addresses it, for each group left out as stale


def _select(matrix: Mapping[str, Any], wanted: Sequence[str]) -> List[Mapping[str, Any]]:
    """The cells to send: every cell, or the named ones; Stop 2 for a name that is no cell of the matrix."""
    by_id = _last_cells(matrix)
    if not wanted:
        return list(matrix["cells"])
    picked = []
    for name in dict.fromkeys(wanted):
        if _CELL_RE.fullmatch(name) is None or name not in by_id:
            raise Stop(2, "no such cell in the matrix: use an id that show --cells prints (M- and 8 hex digits)")
        picked.append(by_id[name])
    return picked


def _filtered(matrix: Mapping[str, Any], selected: List[Mapping[str, Any]], reads_only: bool, actors: Optional[str]) -> List[Mapping[str, Any]]:
    """`selected` cut to the read cells (`--reads-only`) and to the named actors (`--actors A,B`, roles of the matrix or `anonymous`). Stop 2 for a name that is
    no actor. The owner's own cell of a group is still sent as its baseline: the filter says which cells are judged, not what a judgement needs."""
    if actors is not None:
        names = [n.strip() for n in actors.split(",") if n.strip()]
        known = set(matrix["roles"]) | {ANONYMOUS}
        unknown = [n for n in names if n not in known]
        if not names or unknown:
            raise Stop(2, "--actors names roles of the matrix or anonymous (%s)%s" % (
                ", ".join(sorted(known)), ": not an actor: " + ", ".join(plain_text(n, 40) for n in unknown) if unknown else ""))
        selected = [c for c in selected if c["actor"] in names]
    if reads_only:
        methods = {o["id"]: o["method"] for o in matrix["operations"]}
        selected = [c for c in selected if methods[c["operation"]] in api_cmd.HURL_OBSERVE_METHODS]
    return selected


def _deliver(cells: _Cells, cell: Mapping[str, Any], out: Dict[str, Any], done: _Execution) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Send `cell` for the row `out` and settle the row when there is nothing to judge: `skipped` (a write that may not run, the
    Hurl gate), `blocked` (the guard refused the class before), a guard code or no response (`failed`). Returns `(answer, halt)`:
    `answer` is what `_Cells.play` returned (None when nothing was sent), `halt` is true when a `Stop` ended the run (kept in
    `done.stopped`, with the lost reset when a write was sent and could not be reset)."""
    cls = out["class"]
    reason = cells.may_not_run(cell)
    if reason is not None:
        out.update(outcome="skipped", reason=reason)
        return None, False
    if cls in cells.blocked:
        out.update(outcome="blocked", reason="the guard refused an earlier cell of the class %s (exit %d)" % (cls, cells.blocked[cls]))
        return None, False
    try:
        sent = cells.play(cell)
    except Stop as exc:                      # a Hurl image that is missing, a refused scope: what was judged so far is kept
        out.update(outcome="failed", reason=plain_text(exc.message, 200))
        lost = getattr(exc, "reset_failed", None)             # a write that was sent and could not be reset: exit 4 says so
        done.stopped = (4, "%s; %s" % (exc.message, lost)) if lost else (exc.code, exc.message)
        return None, True
    if "skipped" in sent:
        out.update(outcome="skipped", reason=sent["skipped"])
        return None, False
    out["folder"] = sent["folder"]
    if "guard" in sent:
        code = sent["guard"]
        cells.guard_seen(code, cls)
        shown, _note_status, why = scanrun.GUARD_OUTCOMES[code]
        out.update(outcome="blocked" if code == 125 else "failed", reason=why)
    elif sent["status"] is None:
        out.update(outcome="failed", reason="the target gave no response")
    else:
        out["status"] = sent["status"]
    return sent, False


def _start(cells: _Cells, done: _Execution, cell: Mapping[str, Any]) -> Dict[str, Any]:
    """The row of a cell that is about to be handled, kept in `done` from now on."""
    out = _row(cell, cell_class(cells.row_of(cell)))
    done.rows[cell["id"]] = out
    return out


def _hit(cells: _Cells, cell: Mapping[str, Any], row: Mapping[str, Any], cls: str, sent: Mapping[str, Any], owner_status: Optional[int],
         owner_excerpt: str) -> Dict[str, Any]:
    return {"cell": cell["id"], "operation": cell["operation"], "method": row["method"], "path": cells.path_of(cell),
            "base": cells.base, "actor": cell["actor"], "owner": cell["owner"],
            "oracle": "ignored-auth" if cell["actor"] == ANONYMOUS else ("bfla" if cls == "mutate" else "bola"),
            "owner_status": owner_status, "actor_status": sent["status"], "owner_excerpt": owner_excerpt, "actor_excerpt": sent["excerpt"]}


def _lost_reset(done: _Execution, sent: Optional[Mapping[str, Any]]) -> bool:
    if sent is not None and "reset_failed" in sent:
        done.stopped = (4, sent["reset_failed"])
        return True
    return False


def _read_group(cells: _Cells, run_list: Sequence[Mapping[str, Any]], owner_cell: Optional[Mapping[str, Any]], done: _Execution) -> bool:
    """A read group: the owner's own cell first, then the foreign ones, each judged against what the owner just got. True when the
    run has to stop."""
    owner_status: Optional[int] = None
    owner_excerpt = ""
    for cell in run_list:
        row = cells.row_of(cell)
        cls = cell_class(row)
        out = _start(cells, done, cell)
        if cell["actor"] != cell["owner"]:
            out["owner_status"] = owner_status
        sent, halt = _deliver(cells, cell, out, done)
        if halt:
            return True
        if sent is not None and sent.get("status") is not None and "guard" not in sent:
            outcome, why = judge(cell, sent["status"], owner_status if cell["actor"] != cell["owner"] else None)
            out.update(outcome=outcome, reason=why)
            if cell["actor"] == cell["owner"]:
                owner_status, owner_excerpt = sent["status"], sent["excerpt"]
            elif outcome == "leak":
                done.hits.append(_hit(cells, cell, row, cls, sent, owner_status, owner_excerpt))
        if _lost_reset(done, sent):
            return True
    return False


def _existence(cells: _Cells, read: Mapping[str, Any], out: Dict[str, Any], done: _Execution
               ) -> Tuple[bool, Optional[Dict[str, Any]], bool]:
    """The owner's read of the object right before a foreign write. `(usable, answer, halt)`: `usable` is false when the row `out`
    was settled without it (the guard refused the read, or it got no response); `halt` when a `Stop` ended the run."""
    if "observe" in cells.blocked:
        out.update(outcome="blocked", reason="the guard refused an earlier cell of the class observe (exit %d): the existence of the "
                                             "object cannot be checked" % cells.blocked["observe"])
        return False, None, False
    try:
        sent = cells.play(read)
    except Stop as exc:
        out.update(outcome="failed", reason=plain_text(exc.message, 200))
        done.stopped = (exc.code, exc.message)
        return False, None, True
    if "skipped" in sent:
        out.update(outcome="skipped", reason=sent["skipped"])
        return False, None, False
    if "guard" in sent:
        code = sent["guard"]
        cells.guard_seen(code, "observe")
        out.update(outcome="blocked" if code == 125 else "failed", reason=scanrun.GUARD_OUTCOMES[code][2])
        return False, None, False
    if sent["status"] is None:
        out.update(outcome="failed", reason="the target gave no response to the existence read")
        return False, None, False
    return True, sent, False


def _write_group(cells: _Cells, run_list: Sequence[Mapping[str, Any]], owner_cell: Optional[Mapping[str, Any]], done: _Execution) -> bool:
    """A write group (one write operation on one owner's object): each foreign cell is preceded by the owner's read of the same
    object (the existence check) and followed by the reset, and the owner's own write runs last. A foreign write whose object was
    not there is `inconclusive` and is not sent. True when the run has to stop."""
    foreign = [c for c in run_list if c is not owner_cell]
    read = cells.existence_cell(run_list[0])
    for cell in foreign:
        row = cells.row_of(cell)
        out = _start(cells, done, cell)
        reason = cells.may_not_run(cell)
        if reason is not None:
            out.update(outcome="skipped", reason=reason)
            continue
        if "mutate" in cells.blocked:
            out.update(outcome="blocked", reason="the guard refused an earlier cell of the class mutate (exit %d)" % cells.blocked["mutate"])
            continue
        existence: Optional[int] = None
        excerpt = ""
        if read is not None:
            usable, answer, halt = _existence(cells, read, out, done)
            if halt:
                return True
            if not usable:
                continue
            existence, excerpt = answer["status"], answer["excerpt"]
            out["owner_status"] = existence
            if not _served(existence):
                out.update(outcome="inconclusive", reason=RATE_LIMITED_REASON if existence == RATE_LIMITED
                           else GONE_REASON % _shown(existence))
                continue
        sent, halt = _deliver(cells, cell, out, done)
        if halt:
            return True
        if sent is not None and sent.get("status") is not None and "guard" not in sent:
            outcome, why = judge_write(cell, sent["status"], existence, read is not None, cells.needs_body(cell),
                                       cells.sent_without_body(cell))
            out.update(outcome=outcome, reason=why)
            if outcome == "leak":
                done.hits.append(_hit(cells, cell, row, "mutate", sent, existence, excerpt))
        if _lost_reset(done, sent):
            return True
    if owner_cell is not None:
        out = _start(cells, done, owner_cell)
        sent, halt = _deliver(cells, owner_cell, out, done)
        if halt:
            return True
        if sent is not None and sent.get("status") is not None and "guard" not in sent:
            outcome, why = judge(owner_cell, sent["status"], None, cells.needs_body(owner_cell))
            out.update(outcome=outcome, reason=why)
        if _lost_reset(done, sent):
            return True
    return False


def _execute(cells: _Cells, matrix: Mapping[str, Any], selected: Sequence[Mapping[str, Any]], done: _Execution) -> _Execution:
    """Send the selected cells, group by group (an operation on one owner's object). A read group sends the owner's own cell first
    and judges each foreign cell against it. A write group sends each foreign cell after a read of the object by its owner and
    the owner's own write last (`_write_group`). Read groups run before write groups, so a guard that refuses the write class
    costs no read cell. A group whose owner's id is stale (a reset ran since it was recorded) is not sent: its rows are `skipped`.
    `done` is filled as it goes, so the caller still holds what was judged when something other than a `Stop` ends the run."""
    chosen = {c["id"] for c in selected}
    groups: Dict[Tuple[str, str], List[Mapping[str, Any]]] = {}
    for cell in matrix["cells"]:
        groups.setdefault((cell["operation"], cell["owner"]), []).append(cell)
    order = sorted(groups, key=lambda key: (cell_class(cells.operations[key[0]]) == "mutate", key))
    for key in order:
        group = groups[key]
        if not any(c["id"] in chosen for c in group):
            continue
        owner_cell = next((c for c in group if c["actor"] == c["owner"]), None)
        run_list = [c for c in group if c["id"] in chosen or c is owner_cell]
        run_list.sort(key=lambda c: c is not owner_cell)
        if cells.is_stale(group[0]):
            done.stale_groups.setdefault((group[0]["owner"], group[0]["object"]), key[0])
            done.stale_group_count += 1
            for cell in run_list:
                _start(cells, done, cell).update(outcome="skipped", reason=STALE_REASON)
            continue
        if cell_class(cells.operations[key[0]]) == "mutate":
            run_list = [c for c in run_list if c is not owner_cell] + ([owner_cell] if owner_cell is not None else [])
            if _write_group(cells, run_list, owner_cell, done):
                return done
        elif _read_group(cells, run_list, owner_cell, done):
            return done
    return done


def _account_for_unsent(cells: _Cells, selected: Sequence[Mapping[str, Any]], done: _Execution, left_out: Mapping[str, str],
                        why_stopped: Optional[str]) -> None:
    """A row for every selected cell that has none yet, so that no cell vanishes from the counts: `skipped` with the reason. A cell of
    a role that was left out (no token) says so, a cell the run never reached says why the run ended, and any other cell that was not
    sent says that."""
    for cell in selected:
        if cell["id"] in done.rows:
            continue
        out = _row(cell, cell_class(cells.row_of(cell)))
        missing = [name for name in dict.fromkeys((cell["actor"], cell["owner"])) if name in left_out]
        if missing:
            reason = "role %s has no token (a cookie-session role has none): this cell was not sent" % ", ".join(missing)
        elif why_stopped:
            reason = "the run stopped before this cell was sent: %s" % plain_text(why_stopped, 160)
        else:
            reason = "this cell was not sent in this run"
        out.update(outcome="skipped", reason=reason)
        done.rows[cell["id"]] = out


def _stale_note(done: _Execution, run_id: str) -> Optional[str]:
    """The sentence that says how many groups of cells a reset left out of this run (their owner ids are stale) and the exact `own` command that makes each owner's
    object runnable again (the id is the one the sandbox holds now: `<ID>`); at most five commands, then how many more."""
    if not done.stale_group_count:
        return None
    commands = ["role_matrix.py own --run %s --role %s --operation '%s' --id <ID>" % (run_id, owner, operation)
                for (owner, _object), operation in sorted(done.stale_groups.items())]
    shown = commands[:5]
    many = done.stale_group_count != 1
    text = "%d group%s of cells %s not sent because a reset left the owner ids stale: record the ids again, then run again: %s" % (
        done.stale_group_count, "s" if many else "", "were" if many else "was", "; ".join(shown))
    if len(commands) > len(shown):
        text += "; and %d more owner object(s)" % (len(commands) - len(shown))
    return text


def _incomplete_note(matrix: Mapping[str, Any], counts: Mapping[str, int], cov: Mapping[str, Any]) -> Optional[str]:
    """The sentence that says the matrix is not fully run, or None when every cell has a judgement (`ok`, `leak` or `inconclusive`):
    how many of the matrix's cells ran, why the others did not, and how many operations have no cell at all."""
    total = len(matrix["cells"])
    ran = sum(counts[name] for name in JUDGED)
    missing_ops = cov["without_cells_total"]
    if ran == total and not missing_ops:
        return None
    parts = ["%d %s" % (counts[name], name) for name in ("skipped", "failed", "blocked") if counts[name]]
    never = total - sum(counts.values())
    if never:
        parts.append("%d not selected in any run so far" % never)
    text = "the matrix is incomplete: %d of %d cells ran" % (ran, total)
    if parts:
        text += " (%s)" % ", ".join(parts)
    if missing_ops:
        text += "; %d of %d operations have no cell (several path parameters, or no owner recorded)" % (missing_ops, cov["operations"])
    return text


def _load_results(path: Path) -> Optional[List[Dict[str, Any]]]:
    """The rows of an earlier `results.json`: an empty list when the file is missing (or holds no row), None when it exists but cannot be
    read (not a plain file, too big, not JSON, another schema)."""
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        return []
    except OSError:
        return None
    try:
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_RESULTS_BYTES:
            return None
        document = read_bounded_json(path, MAX_RESULTS_BYTES, 16)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(document, dict) or document.get("schema") != RESULTS_SCHEMA or not isinstance(document.get("cells"), list):
        return None
    return [r for r in document["cells"] if isinstance(r, dict) and isinstance(r.get("cell"), str)
            and r.get("outcome") in OUTCOMES]


def _read_results(path: Path) -> List[Dict[str, Any]]:
    """The rows of an earlier `results.json`, or none when it is missing or damaged (a run that is not a subset replaces it)."""
    return _load_results(path) or []


JUDGED = ("ok", "leak", "inconclusive")       # the outcomes that replace an earlier row; the others say only that nothing was judged


def is_judgement(row: Mapping[str, Any]) -> bool:
    """Whether a row of a run says something about the cell: one of `JUDGED`, except an `inconclusive` that only says the target
    rate-limited the request (`RATE_LIMITED_REASON`): that is no judgement, so a rerun against a per-key limit never erases an
    earlier `leak` or `ok`."""
    return row["outcome"] in JUDGED and not (row["outcome"] == "inconclusive" and row.get("reason") == RATE_LIMITED_REASON)


def _merge_rows(earlier: Sequence[Dict[str, Any]], fresh: Mapping[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """The rows after a run: a fresh row replaces the earlier one of its cell only when it is a real judgement. A cell the run
    did not send (`skipped`: no `--writes`, off the sandbox), could not send (`blocked` by the guard, `failed` with no response) or
    that the target rate-limited (an `inconclusive` with `RATE_LIMITED_REASON`) keeps its earlier row, with `last_attempt` saying what the later run found; a run that stopped early therefore never
    turns a `leak` into a smaller file."""
    merged = {r["cell"]: r for r in earlier}
    for cell, row in fresh.items():
        before = merged.get(cell)
        if is_judgement(row) or before is None:
            merged[cell] = row
        else:
            merged[cell] = dict(before, last_attempt={"outcome": row["outcome"], "reason": row["reason"]})
    return merged


def _write_outputs(run_dir: Path, matrix: Mapping[str, Any], done: _Execution, base: str, writes: str) -> Tuple[Dict[str, int], int]:
    """`results.json` and `candidates/api-matrix.json`, merged with the earlier files: a cell's row and candidate are replaced
    only by a real judgement of that cell (`JUDGED`), and rows and candidates of cells that no longer exist are dropped. Returns
    `(counts, candidates this run found)`."""
    results_path = matrix_path(run_dir).with_name(RESULTS_NAME)
    ids = [c["id"] for c in matrix["cells"]]
    with locking.locked(results_path, LOCK_TIMEOUT_S):
        merged = _merge_rows([r for r in _read_results(results_path) if r["cell"] in ids], done.rows)
        rows = [merged[i] for i in ids if i in merged]
        counts = {name: sum(1 for r in rows if r["outcome"] == name) for name in OUTCOMES}
        label = {key: value for key, value in label_of(matrix).items() if key in ("spec", "spec_security")}     # a green run on a drafted spec still says so
        write_json_atomic(results_path, secrets_scrub.scrub_json(
            {"schema": RESULTS_SCHEMA, **label, "base": base, "writes": writes, "counts": counts, "cells": rows}))
    built = api_results.matrix_candidates(run_dir, done.hits, cells=len(done.rows), spec_kind=matrix.get("spec_kind"),
                                         spec_security=matrix.get("spec_security"))
    path = run_dir / "candidates" / CANDIDATES_NAME
    judged = {cell for cell, row in done.rows.items() if is_judgement(row)}
    kept: List[Dict[str, Any]] = []
    if path.is_file():
        try:
            earlier = read_bounded_json(path, api_results.LIMITS["candidates_bytes"], api_results.LIMITS["depth"])
            kept = [c for c in earlier.get("candidates", []) if isinstance(c, dict) and c.get("cell") in ids
                    and c.get("cell") not in judged]
        except (OSError, ValueError, RecursionError, AttributeError):
            kept = []
    combined = sorted(kept + built["candidates"], key=lambda c: (api_results.SEVERITY_RANK[c["severity"]], c["oracle"], c["signature"]))
    os.makedirs(str(path.parent), mode=0o755, exist_ok=True)
    write_json_atomic(path, {**built, "candidates": combined})
    return counts, len(built["candidates"])


def _writes_text(selected: Sequence[Mapping[str, Any]], cells: _Cells) -> str:
    if not any(cell_class(cells.row_of(c)) == "mutate" for c in selected):
        return "no write cells selected"
    if not cells.writes_flag:
        return "skipped: write cells need --writes (and the run's own sandbox)"
    if not cells.on_sandbox:
        return "read cells only: the base is not the run's own sandbox, so write cells were skipped"
    return "ran on the run's own sandbox, each followed by a sandbox reset"


def _record(root: Path, run_id: str, started: float, *, code: int, results: int, error: Optional[str] = None,
            replay: bool = False) -> None:
    """The ledger note of a run or a check: the fields the scanners write, `error` when it did not run to its end."""
    if error is not None and code in scanrun.GUARD_OUTCOMES:
        status = scanrun.GUARD_OUTCOMES[code][1]
    else:
        status = "failed" if error is not None else "ran"
    detail: Dict[str, object] = {"scanner": "role-matrix", "status": status, "exit": code, "results": results,
                                 "seconds": round(time.monotonic() - started, 2)}
    if error is not None:
        detail["error"] = secrets_scrub.scrub(error)[:300]
    if replay:
        detail["replay"] = True
    scanrun.note(root, run_id, detail, surface=NOTE_SURFACE)


def _base_of(value: str) -> Tuple[str, str, int]:
    base, host, port = api_cmd.target_origin(value)
    if urlsplit(base).path:
        raise Stop(2, "--base is an http(s) origin: no path")
    return base, host, port


def _split_body_arg(item: str, operations: Mapping[str, Any]) -> Tuple[str, str]:
    """`(operation id, file)` of a `--body OPERATION_ID=FILE`. The operation id holds a space and may hold `=`, and so may a file
    name, so the first `=` whose left side is an operation of the matrix splits it. Stop 2 when none is."""
    for index, char in enumerate(item if isinstance(item, str) else ""):
        if char != "=":
            continue
        try:
            operation = _operation_arg(item[:index])
        except ValueError:
            continue
        if operation in operations:
            return operation, item[index + 1:]
    raise Stop(2, "--body is 'METHOD /path/{param}=FILE': an operation of the matrix (show lists them), then a JSON file inside the run folder or directly in .deep-qa/inputs/")


def _in_body_folders(path: Path, run_folder: Path, inputs: Path) -> bool:
    """Whether the resolved body file `path` lies inside the run folder or directly in the project's `.deep-qa/inputs/` folder (the
    place `remote.py put` fills). Links are already followed, so a link that leads out of both folders has a path outside them."""
    if path.parent == inputs:
        return True
    try:
        path.relative_to(run_folder)
    except ValueError:
        return False
    return True


def load_bodies(root: Path, run_dir: Path, matrix: Mapping[str, Any], items: Optional[Sequence[str]]) -> Dict[str, str]:
    """The bodies of `--body OPERATION_ID=FILE` (repeatable, one per operation): the compact one-line JSON text of each file. A body
    is for a write operation of the matrix; its file is a regular JSON object or array inside the run folder or directly in the
    project's `.deep-qa/inputs/` folder (links followed, so a link that leads out of both is refused) of at most `MAX_BODY_BYTES` (Stop 2 otherwise). It goes through the Hurl gate as a request of its operation would, and must hold
    no literal credential: a bearer value, a token or the value of a role or target secret (Stop 4 as for a refused Hurl file; the
    message never repeats the text). Nothing is sent before every body has passed."""
    operations = {row["id"]: row for row in matrix["operations"]}
    bodies: Dict[str, str] = {}
    folder = run_dir.resolve()
    inputs = (Path(root).resolve() / common.paths.STATE_DIR / BODY_INPUTS).resolve()
    for item in items or []:
        operation, value = _split_body_arg(item, operations)
        label = secrets_scrub.scrub(operation[:120])
        if cell_class(operations[operation]) != "mutate":
            raise Stop(2, "--body is for a write operation (POST, PUT, PATCH, DELETE): %s reads" % label)
        if operation in bodies:
            raise Stop(2, "--body names %s twice: one body per operation" % label)
        path = cmdkit.file_arg(root, value, "--body", MAX_BODY_BYTES)
        if not _in_body_folders(path, folder, inputs):
            raise Stop(2, "--body is outside the run folder and .deep-qa/inputs/: keep the body file in the run's own folder or directly in "
                          "the project's .deep-qa/inputs/ folder, where `remote.py put` leaves a file (a link that leads out does not count)")
        try:
            document = loads_bounded(path.read_bytes().decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise Stop(2, "--body is not strict UTF-8 JSON: %s" % label)
        if not isinstance(document, (dict, list)):
            raise Stop(2, "--body is a JSON object or array: %s" % label)
        text = json.dumps(document, separators=(",", ":"), ensure_ascii=True)
        if mask_text_keep_refs(text) != text or secrets_scrub.holds_value(text, root) or secrets_scrub.scrub(text, root) != text:
            raise Stop(4, "the Hurl gate refuses the body of %s: it holds a literal credential (a bearer value, a token or a secret): "
                          "never write one into a body" % label)
        try:
            api_cmd.check_hurl(cell_request(operations[operation], "probe", ANONYMOUS, text)[0])
        except api_cmd.Refused as exc:
            raise Stop(4, "the Hurl gate refuses the body of %s: %s" % (label, exc))
        bodies[operation] = text
    return bodies


def cmd_run(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    started = time.monotonic()
    run_dir = cmdkit.need_run(root, args.run)
    matrix = load(run_dir)
    base, host, port = _base_of(args.base)
    selected = _select(matrix, args.cell or [])
    if args.reads_only and args.writes:
        raise Stop(2, "--reads-only and --writes ask for opposite things: pick one")
    selected = _filtered(matrix, selected, args.reads_only, args.actors)
    if not selected:
        raise Stop(2, "the matrix has no cells: record the owners with own first (a foreign actor needs two roles)")
    bodies = load_bodies(root, run_dir, matrix, getattr(args, "body", None))
    cells = _Cells(root, run_dir, args.run, matrix, base, host, port, environ, args.writes,
                   cmdkit.flow_arg(getattr(args, "flow", None)), bodies)
    left_out: Dict[str, str] = {}
    to_send = selected
    if args.actors is None:                      # the default actors: a role with no token is left out, a named one stops the run (below)
        left_out = cells.roles_without_token(selected)
        to_send = [c for c in selected if c["actor"] not in left_out and c["owner"] not in left_out]
        if not to_send:
            raise Stop(2, "no cell can run: every selected cell has an actor or an owner with no token (%s); first: %s"
                       % (", ".join(sorted(left_out)), next(iter(left_out.values()))))
    cells.need_tokens(to_send)
    done = _Execution()
    writes = _writes_text(to_send, cells)
    try:
        _execute(cells, matrix, to_send, done)
    except BaseException as exc:                 # an OSError, a signal, Ctrl-C: keep what was judged, say why, and go on unwinding
        code = 5 if isinstance(exc, Exception) else 128 + 2
        try:
            _account_for_unsent(cells, selected, done, left_out, "the run ended early: %s" % type(exc).__name__)
            _, found = _write_outputs(run_dir, matrix, done, base, writes)
            _record(root, args.run, started, code=code, results=found, error="the run ended early: %s" % type(exc).__name__)
        except Exception:                        # the salvage never hides the real error
            pass
        raise
    _account_for_unsent(cells, selected, done, left_out, done.stopped[1] if done.stopped else None)
    counts, found = _write_outputs(run_dir, matrix, done, base, writes)
    guard = cells.first_guard
    code = done.stopped[0] if done.stopped else (guard or 0)
    if done.stopped:
        _record(root, args.run, started, code=code, results=found, error=done.stopped[1])
    elif guard is not None:
        _record(root, args.run, started, code=guard, results=found, error=scanrun.GUARD_OUTCOMES[guard][2])
    else:
        _record(root, args.run, started, code=0, results=found)
    notes = []
    if len(matrix["roles"]) < 3:
        notes.append("fewer than two roles in scope.yml: no foreign role was tested, only anonymous cells can leak")
    answered = [row for row in done.rows.values() if row.get("status") is not None]
    if answered and all(row["status"] == 401 for row in answered) and any(row["actor"] != ANONYMOUS for row in answered):
        notes.append(STALE_NOTE)           # anonymous always gets 401 on a secured route: only a role's cell says its token is no good
    label = label_of(matrix)
    notes += label.pop("spec_notes", [])
    if left_out:
        notes.append("roles with no token left out of this run: %s (a cookie-session role has none): their cells were not sent"
                     % ", ".join(sorted(left_out)))
    cov = coverage(matrix, sorted(left_out))
    incomplete = _incomplete_note(matrix, counts, cov)
    if incomplete:
        notes.append(incomplete)
    stale = _stale_note(done, args.run)
    if stale:
        notes.append(stale)
    ran = sum(counts[name] for name in JUDGED)
    summary: Dict[str, Any] = {
        **label, "results": "/".join(MATRIX_PARTS + (RESULTS_NAME,)), "base": base, "selected": len(selected), "ran": len(done.rows),
        "cells": {"in_matrix": len(matrix["cells"]), "selected": len(selected), "ran": ran, "not_run": len(matrix["cells"]) - ran},
        "counts": counts, "this_run": {name: sum(1 for r in done.rows.values() if r["outcome"] == name) for name in OUTCOMES},
        "candidates": found, "candidates_file": "candidates/" + CANDIDATES_NAME, "writes": writes,
        "coverage": cov, "notes": notes, "stale_groups_skipped": done.stale_group_count}
    if done.stopped:
        summary["stopped"] = done.stopped[1]
    if guard is not None:
        summary["guard_exit"] = guard
    _say(summary)
    if summary["coverage"]["without_cells_total"]:
        cmdkit.warn("%d of %d operations have no cells (several path parameters, or no owner recorded): the matrix does not cover them"
                    % (summary["coverage"]["without_cells_total"], summary["coverage"]["operations"]))
    if done.stopped:
        cmdkit.warn(done.stopped[1])
    return code


def cmd_check(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    started = time.monotonic()
    run_dir = cmdkit.need_run(root, args.run)
    matrix = load(run_dir)
    base, host, port = _base_of(args.base)
    by_id = _last_cells(matrix)
    cell = by_id.get(args.cell) if _CELL_RE.fullmatch(args.cell or "") else None
    if cell is None:
        raise Stop(2, "no such cell in the matrix: use an id that show --cells prints (M- and 8 hex digits)")
    if cell["actor"] == cell["owner"]:
        raise Stop(2, "this is the owner's own cell: it is never a finding, check a foreign cell")
    if cell["expect"] != "deny":
        raise Stop(2, "this cell expects the actor to be served (the operation has no security requirement): nothing to reproduce")
    owner_cell = next(c for c in matrix["cells"] if (c["operation"], c["owner"], c["actor"]) ==
                      (cell["operation"], cell["owner"], cell["owner"]))
    bodies = load_bodies(root, run_dir, matrix, getattr(args, "body", None))
    cells = _Cells(root, run_dir, args.run, matrix, base, host, port, environ, args.writes,
                   cmdkit.flow_arg(getattr(args, "flow", None)), bodies)
    blocked = cells.may_not_run(cell)
    if blocked is not None:
        raise Stop(4, blocked)
    cells.need_tokens([cell])
    _same_object_as_the_evidence(run_dir, cells, cell)
    result: Dict[str, Any] = {**{k: v for k, v in label_of(matrix).items() if k != "spec_notes"},
                              "cell": cell["id"], "actor": cell["actor"], "owner": cell["owner"], "actor_status": None,
                              "owner_status": None, "completed": False, "reproduced": False, "status": "failed"}
    write = cell_class(cells.row_of(cell)) == "mutate"
    read = cells.existence_cell(cell) if write else None
    steps = [("actor", cell), ("owner", owner_cell)]
    if write:                                    # the existence check first, the owner's own write last and as evidence only
        result.update(existence_checked=read is not None, existence_status=None)
        if read is not None:
            steps.insert(0, ("existence", read))
    code = 0
    stop: Optional[str] = None
    try:
        for label, current in steps:
            sent = cells.play(current)
            evidence_only = write and label == "owner"      # the owner's own write runs last: what it got proves nothing
            if "skipped" in sent and evidence_only:
                result["owner_note"] = plain_text("the owner's own write did not run: %s" % sent["skipped"], 300)
            elif "guard" in sent and evidence_only:
                result["owner_note"] = plain_text("the guard did not run the owner's own write (exit %d: %s)"
                                                  % (sent["guard"], scanrun.GUARD_OUTCOMES[sent["guard"]][2]), 300)
            elif "skipped" in sent:
                stop = sent["skipped"]
            elif "guard" in sent:
                code = sent["guard"]
                result["status"] = scanrun.GUARD_OUTCOMES[code][0]
                stop = scanrun.GUARD_OUTCOMES[code][2]
            else:
                result[label + "_status"] = sent["status"]
                if sent["status"] is None and not (write and label == "owner"):
                    stop = "the target gave no response to the %s" % ("owner's read of the object" if label == "existence"
                                                                         else label + "'s request")
                elif sent["status"] == RATE_LIMITED and not (write and label == "owner"):
                    stop = RATE_LIMITED_REASON                  # neither a reproduction nor a refutation: no attempt
                elif label == "existence" and not _served(sent["status"]):
                    stop = ("object missing: the owner's read of the object got HTTP %d before the request, so there was nothing to "
                            "reproduce (record the owner ids again with `own`)" % sent["status"])
            if "reset_failed" in sent:
                code, stop = 4, sent["reset_failed"]
                result["status"] = "failed"
                break
            if stop is not None:
                break
    except BaseException as exc:                 # every path leaves a note and one JSON object, then goes on unwinding
        reason = getattr(exc, "message", None) or "the check ended early: %s" % type(exc).__name__
        lost = getattr(exc, "reset_failed", None)
        result["reason"] = plain_text("%s; %s" % (reason, lost) if lost else reason, 300)
        try:
            _record(root, args.run, started, code=getattr(exc, "code", 5) if isinstance(exc, Stop) else 5, results=0,
                    error=result["reason"], replay=True)
            _say(result)
        except Exception:
            pass
        raise
    if stop is None:
        result.update(completed=True, status="ran",
                      reproduced=_served(result["actor_status"]) and (write or _served(result["owner_status"])))
    else:
        result["reason"] = stop
    _record(root, args.run, started, code=code, results=int(result["reproduced"]), replay=True,
            error=None if result["completed"] else stop)
    _say(result)
    return code


def _same_object_as_the_evidence(run_dir: Path, cells: _Cells, cell: Mapping[str, Any]) -> None:
    """Stop 2 when the cell's candidate recorded another request than the one the matrix derives now: `own` may have recorded a
    different id for the owner since, and the check would then send a request for another object under the same cell id, which
    reproduces or fails for reasons that have nothing to do with the finding. A cell with no candidate has nothing to compare."""
    path = run_dir / "candidates" / CANDIDATES_NAME
    try:
        document = read_bounded_json(path, api_results.LIMITS["candidates_bytes"], api_results.LIMITS["depth"])
        listed = [c for c in document.get("candidates", []) if isinstance(c, dict) and c.get("cell") == cell["id"]]
    except (OSError, ValueError, RecursionError, AttributeError):
        return
    for candidate in listed:
        try:
            relative = candidate["evidence"][0]
            real = (run_dir / relative).resolve()
            real.relative_to((run_dir / "evidence").resolve())
            request = read_bounded_json(real, api_results.LIMITS["cats_bytes"], 16)["request"]
        except (KeyError, IndexError, TypeError, ValueError, OSError, RecursionError):
            raise Stop(2, "the evidence of the candidate of this cell cannot be read: run the cell again with run --cell")
        if request != {"method": cells.row_of(cell)["method"], "path": cells.path_of(cell)}:
            raise Stop(2, "the candidate's evidence names another request than the matrix derives now (the owner's id was "
                          "recorded again): run the cell again with run --cell, then check it")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="role_matrix.py", allow_abbrev=False,
                                     description="The role x operation x foreign-object matrix of an API.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("build", help="operations from an OpenAPI document, roles from scope.yml; keeps the owners that still fit",
                       allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--spec", required=True, metavar="FILE", help="OpenAPI JSON or YAML inside the project")
    p.add_argument("--privileged", action="append", metavar="ROLE",
                   help="a role that is legitimately served other roles' objects (an admin); repeatable; its foreign cells expect allow")
    p.add_argument("--no-privileged", action="store_true", help="clear the privileged roles recorded by an earlier build")
    p.set_defaults(func=cmd_build)
    p = sub.add_parser("own", help="record that a role owns the object an operation addresses", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--role", required=True, help="a role of scope.yml")
    p.add_argument("--operation", required=True, metavar="'METHOD /path/{param}'", help="an operation row of the matrix")
    p.add_argument("--id", required=True, metavar="VALUE", help="the id of the owned object (one plain path segment)")
    p.set_defaults(func=cmd_own)
    p = sub.add_parser("show", help="print the matrix: roles, operations, owners, counts and what has no cells", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--cells", action="store_true", help="also print every cell")
    p.add_argument("--results", action="store_true", help="also print the counts and rows of the last run's results.json (`present: false` before a run; `unreadable: true` too when the file is there but damaged or too big)")
    p.set_defaults(func=cmd_show)
    p = sub.add_parser("run", help="send the cells (one guarded Hurl run each), judge them against the owner's own answer, "
                                   "write results.json and the API- candidates", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--base", required=True, metavar="URL", help="the target's origin: the run's sandbox, or a staging host (read cells only)")
    p.add_argument("--cell", action="append", metavar="M-ID", help="send only this cell (and its owner's cell); repeatable")
    p.add_argument("--writes", action="store_true", help="also send write cells (POST, PUT, PATCH, DELETE): the run's own sandbox only, "
                                                          "each followed by a sandbox reset")
    p.add_argument("--reads-only", action="store_true", help="send the read cells (GET, HEAD, OPTIONS) only; it cannot be combined with --writes")
    p.add_argument("--actors", metavar="A,B", help="send only the cells of these actors (roles of the matrix, or anonymous); the owner's own cell is still sent as the baseline. Without it a role with no token is left out and counted; a role named here with no token ends the run")
    p.add_argument("--body", action="append", metavar="OPERATION_ID=FILE",
                   help="send this JSON file (inside the run folder, or directly in .deep-qa/inputs/) as the body of a write operation, for example "
                        "'PUT /notes/{id}=.deep-qa/runs/RUN/bodies/note.json'; repeatable, one per operation; no literal credential")
    p.add_argument("--flow", metavar="FLOW", help="the flow whose human approval lets a production target run (`qa_guard.py approve grant --flow`)")
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("check", help="send the actor's cell and the owner's again; prints {\"reproduced\": bool, ...}",
                       allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--base", required=True, metavar="URL")
    p.add_argument("--cell", required=True, metavar="M-ID")
    p.add_argument("--writes", action="store_true", help="needed for a write cell; the run's own sandbox only")
    p.add_argument("--body", action="append", metavar="OPERATION_ID=FILE",
                   help="the body of a write operation, as for run: send the same JSON file the cell was found with")
    p.add_argument("--flow", metavar="FLOW", help="the flow whose human approval lets a production target run (`qa_guard.py approve grant --flow`)")
    p.set_defaults(func=cmd_check)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {locking.LockTimeout: 4})


if __name__ == "__main__":
    sys.exit(main())
