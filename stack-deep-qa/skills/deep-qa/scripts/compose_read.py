"""Compose files read by the pinned `yq` with full YAML semantics, and the rule for every path Compose reads.

A project's Compose files are untrusted input, and `docker compose config` reads more than it shows: it follows `include`
and `extends`, reads `.env`, `env_file` and `label_file`, and merges the `include` entries away, so none of that can be
judged from its output. This module reads each Compose file itself, before any `compose config`, through the pinned
`yq` image in a container with no network: anchors exploded to the YAML spec, `yq`'s file operators off, a size cap checked
before the container starts, a time limit, memory and CPU caps, the run label, and exactly one document. The JSON it
prints is walked for every key that names a file (`references`), and every file goes through one path rule
(`read_problem`): after its links are followed it is a regular file (or folder) inside the project.

`read_yaml` is the only place in the plugin that runs `yq` on a project's or a target's document: `app_model.py` reads an
OpenAPI document through it too, with its own size cap. Whatever the spelling in the file (block or flow style, JSON,
quoted or `?` keys, anchors, aliases, tags) the rules apply to what the YAML means. Compose-specific walking
(`references`, `walk`) stays apart from the shared call.

Exit codes belong to the callers; this module raises `ComposeReadError`. Never imports `sandbox.py`.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import json
import os
import re
import stat
from pathlib import Path
from typing import Any, Callable, List, Mapping, NamedTuple, Optional, Sequence, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from common import MAX_JSON_BYTES, loads_bounded, paths  # noqa: E402
from masking import mask_text, plain_text  # noqa: E402
import importkit  # noqa: E402
import provision  # noqa: E402
from provision import Mount  # noqa: E402

MAX_BYTES = 1048576                    # a Compose file read by `parse`
TIMEOUT = 30.0                         # seconds one yq container may run
MAX_FILES = 50                         # Compose files one `walk` reads
YQ_MEMORY = "512m"
YQ_CPUS = "1"
YQ_DESTINATION = "/in/document.yml"
READ_LABEL = "deep-qa" + ".read"       # one value per yq call, so a timed-out container can be found and removed alone

RUNNER = provision.RUNNER              # patchable, as in provision.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)

# a path Compose may fetch instead of reading: a URL, an `oci://` or git reference (`git@host:...`, `host/org/repo.git#ref`)
REMOTE_PATH_RE = re.compile(r"[:@#?]|\.git(?:/|$)|(?:^|/)(?:github|gitlab|bitbucket)\.(?:com|org)(?:/|$)", re.IGNORECASE)
REMOTE_CONTEXT_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://|git@|github\.com/")
_CONTAINER_ID_RE = re.compile(r"[0-9a-f]{12,64}", re.ASCII)

KINDS = ("include", "include-env", "include-dir", "extends", "env_file", "label_file", "secret", "config", "build")
_LABELS = {"include": "include path", "include-env": "include env_file", "include-dir": "include project_directory",
           "extends": "extends file", "env_file": "env_file", "label_file": "label_file", "secret": "secret file",
           "config": "config file", "build": "build path"}
_REMOTE_CHECKED = ("include", "include-env", "include-dir", "extends")     # kinds Compose may fetch from a remote address
_STATE_CHECKED = ("include", "include-env", "include-dir", "extends")     # kinds refused inside the state folder here; the others name a service (`sandbox._refusals`)
_FOLLOWED = ("include", "extends")            # kinds whose target is itself a Compose file that the walk reads
_PROJECT_RELATIVE = ("env_file", "label_file", "secret", "config", "build", "include-env", "extends")   # also resolved from a project_directory


class ComposeReadError(Exception):
    """A document that cannot be read as the one YAML mapping it must be, or a shape this reader does not follow."""


class Ref(NamedTuple):
    """A file or folder that Compose will read on its own account: its `kind` (see `KINDS`), the `path` as written and the
    Compose `file` that names it."""
    kind: str
    path: str
    file: Path


# ---------------------------------------------------------------- the path rule (FR-6)

def not_plain(path: str, kind: str) -> bool:
    """Whether an existing `path` is not a regular file (`kind` "file"), a folder ("dir") or one of the two ("any") after its
    links are followed: a FIFO, a device or the wrong type. A path that does not exist is not judged here (Compose fails on
    it by itself)."""
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return False
    if kind == "any":
        return not (stat.S_ISREG(mode) or stat.S_ISDIR(mode))
    return not (stat.S_ISREG(mode) if kind == "file" else stat.S_ISDIR(mode))


def outside_project(root: Path, source: str) -> bool:
    """Whether a host path does not resolve (symlinks followed) to the project root or something under it."""
    base = os.path.realpath(str(root))
    joined = os.path.join(base, os.path.expanduser(source))
    for candidate in (joined, os.path.normpath(joined)):        # the OS follows links; Compose cleans a path lexically first
        real = os.path.realpath(candidate)
        if not (real == base or real.startswith(base + os.sep)):
            return True
    return False


STATE_NAME = paths.STATE_DIR          # `.deep-qa`: the guard's state, which the app under test must never read through a Compose file


def state_paths(root: Path) -> List[str]:
    """The state folder as a path and as it really is (they differ when `.deep-qa` is a link), the first one written lexically."""
    base = os.path.realpath(str(root))
    lexical = os.path.join(base, STATE_NAME)
    return list(dict.fromkeys((lexical, os.path.realpath(lexical))))


def resolved(root: Path, source: str) -> List[str]:
    """The host paths a Compose path may name: as Compose cleans it lexically and as the operating system follows its links."""
    joined = os.path.join(os.path.realpath(str(root)), os.path.expanduser(source))
    lexical = os.path.normpath(joined)
    return list(dict.fromkeys((lexical, os.path.realpath(joined), os.path.realpath(lexical))))


def under(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def inside_state(root: Path, source: str) -> bool:
    """Whether a host path is the state folder or something in it, however it is spelled (a link to it, `..`, its real location)."""
    states = state_paths(root)
    return any(under(candidate, state) for candidate in resolved(root, source) for state in states)


def read_problem(root: Path, path: str, kind: str, label: str) -> Optional[str]:
    """Why Compose may not read `path` (a `file`, a `dir` or `any` of the two): after realpath it is outside the project (a
    link that leaves it included), or it exists and is not a regular file or folder. None when it may."""
    if "$" in path:
        return "%s %s holds a variable" % (label, plain_text(path, 80))
    if outside_project(root, path):
        return "%s %s is outside the project, or a link that leaves it" % (label, plain_text(path, 80))
    if not_plain(os.path.join(os.path.realpath(str(root)), os.path.expanduser(path)), kind):
        return "%s %s is not a regular %s" % (label, plain_text(path, 80), {"file": "file", "dir": "folder"}.get(kind, "file or folder"))
    return None


# ---------------------------------------------------------------- the one yq reader

def yq_argv(path: Path, *, lock: dict, run_id: Optional[str], token: Optional[str] = None) -> List[str]:
    """The `docker run` command that has the pinned yq print the one YAML document at `path` as JSON: no network, the file
    mounted read-only, anchors exploded to the YAML spec, `yq`'s file operators off, 512 MB and one CPU, the run label
    (`unscoped` when no run owns the call) and, when `token` is given, a label of its own that finds this call's container."""
    labels = {provision.RUN_LABEL: run_id if run_id else provision.UNSCOPED_RUN}
    if token:
        labels[READ_LABEL] = token
    return provision.docker_argv(
        "yq", ["--security-disable-file-ops", "--yaml-fix-merge-anchor-to-spec=true", "-p=yaml", "-o=json", "explode(.)",
               YQ_DESTINATION],
        lock=lock, network="none", mounts=[Mount(path, YQ_DESTINATION, "ro")], labels=labels, memory=YQ_MEMORY, cpus=YQ_CPUS)


def _brief(err: str) -> str:
    return mask_text((err or "").strip())[-300:]


def _remove_container(ask: Callable[..., Tuple[int, str, str]], token: str) -> None:
    """Remove the container of one yq call (found by its own label) after a timeout killed only the `docker run` client."""
    code, out, _err = ask(["docker", "ps", "-aq", "--filter", "label=%s=%s" % (READ_LABEL, token)], timeout=60.0)
    for ident in (out or "").split() if code == 0 else []:
        if _CONTAINER_ID_RE.fullmatch(ident):
            ask(["docker", "rm", "-f", ident], timeout=60.0)


def _no_duplicates(pairs: List[Tuple[str, Any]]) -> dict:
    """A JSON object that holds a key twice is refused: YAML parsers disagree on which one counts, Compose refuses it."""
    seen: dict = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError("a mapping has a duplicate key: %s" % plain_text(key, 40))
        seen[key] = value
    return seen


_WHITE_RE = re.compile(r"\s*")


def _documents(out: str, limit: int, what: str) -> List[object]:
    """Every JSON document of yq's output, at most `limit`: one per YAML document, written one after another. Each is checked for nesting
    (`loads_bounded`) and repeated keys exactly as the single document is; ComposeReadError for more than `limit`, for none, or for text that is no JSON."""
    decoder = json.JSONDecoder(object_pairs_hook=_no_duplicates)
    found: List[object] = []
    position = len(_WHITE_RE.match(out).group(0))                       # type: ignore[union-attr]
    while position < len(out):
        if len(found) == limit:
            raise ComposeReadError("%s holds more than %d documents" % (what, limit))
        try:
            _value, end = decoder.raw_decode(out, position)
            found.append(loads_bounded(out[position:end], object_pairs_hook=_no_duplicates))
        except RecursionError:
            raise ComposeReadError("%s could not be read: a document is nested too deeply" % what) from None
        except json.JSONDecodeError:
            raise ComposeReadError("%s could not be read: yq printed no JSON document" % what) from None
        except ValueError as exc:
            raise ComposeReadError("%s could not be read: %s" % (what, plain_text(str(exc), 120))) from None
        position = end + len(_WHITE_RE.match(out, end).group(0))      # type: ignore[union-attr]
    if not found:
        raise ComposeReadError("%s could not be read: yq printed no JSON document" % what)
    return found


def read_yaml(path: Path, *, lock: dict, run_id: Optional[str], max_bytes: int, what: str = "compose file",
              runner: Optional[Callable[..., Tuple[int, str, str]]] = None, max_documents: int = 1) -> object:
    """The one YAML document at `path` as parsed JSON, through the pinned yq container (see `yq_argv`).

    A file over `max_bytes` is refused before yq runs. ComposeReadError when yq fails (an alias bomb is killed at the memory
    cap, a slow file at `TIMEOUT`; the container of a timed-out call is removed), when it prints more than one document, more
    than `common.MAX_JSON_BYTES`, JSON nested too deep or an object with a repeated key. `what` names the document in messages.

    `max_documents` above 1 is for a file that is a sequence of documents by design (a Maestro flow is a header, `---`, then its
    commands): the answer is then the list of its 1 to `max_documents` documents, and more than that is refused the same way."""
    if isinstance(max_documents, bool) or not isinstance(max_documents, int) or max_documents < 1:
        raise ValueError("max_documents is a whole number of at least 1")
    ask = runner if runner is not None else RUNNER
    try:
        size = os.stat(str(path)).st_size
    except OSError:
        raise ComposeReadError("%s could not be read: it cannot be opened" % what)
    if size > max_bytes:
        raise ComposeReadError("%s is larger than %d bytes" % (what, max_bytes))
    token = os.urandom(6).hex()
    try:
        argv = yq_argv(Path(path), lock=lock, run_id=run_id, token=token)
    except ValueError:                  # `provision` refuses a mount source with ':' or ',' in it, a refusal here and not a usage error
        raise ComposeReadError("%s cannot be read: its path cannot be mounted into the yq container (a path with ':' or ',' in it)" % what)
    code, out, err = ask(argv, timeout=TIMEOUT)
    if code == 124:
        _remove_container(ask, token)
    if code != 0:
        raise ComposeReadError("%s could not be read: %s" % (what, _brief(err)))
    if len(out.encode("utf-8", "replace")) > MAX_JSON_BYTES:
        raise ComposeReadError("%s is too large once its anchors are expanded (more than %d bytes)" % (what, MAX_JSON_BYTES))
    if max_documents > 1:
        return _documents(out, max_documents, what)
    try:
        return loads_bounded(out, object_pairs_hook=_no_duplicates)
    except json.JSONDecodeError as exc:
        if exc.msg == "Extra data":
            raise ComposeReadError("%s holds more than one document; Compose reads one document per file" % what)
        raise ComposeReadError("%s could not be read: yq printed no JSON document" % what)
    except ValueError as exc:
        raise ComposeReadError("%s could not be read: %s" % (what, plain_text(str(exc), 120)))


def parse(path: Path, *, root: Path, lock: dict, run_id: Optional[str]) -> dict:
    """One Compose file as a JSON mapping, anchors exploded. The file must pass `read_problem` first: a file outside the
    project, or a link that leaves it, is never mounted into the container. ComposeReadError otherwise."""
    problem = read_problem(root, str(path), "file", "Compose file")
    if problem:
        raise ComposeReadError(problem)
    document = read_yaml(Path(os.path.realpath(str(path))), lock=lock, run_id=run_id, max_bytes=MAX_BYTES)
    if not isinstance(document, dict):
        raise ComposeReadError("a Compose file holds one mapping at its top level")
    return document


# ---------------------------------------------------------------- what the JSON names

def _text(value: Any, what: str) -> str:
    if not isinstance(value, str):
        raise ComposeReadError("%s is not text" % what)
    return value


def _texts(value: Any, what: str) -> List[str]:
    entries = value if isinstance(value, list) else [value]
    return [_text(item, what) for item in entries]


def _mapping(value: Any, what: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise ComposeReadError("%s is not a mapping" % what)
    return value


def _include_refs(document: Mapping[str, Any], file: Path) -> List[Ref]:
    found: List[Ref] = []
    entries = document.get("include")
    if entries is None:
        return found
    if not isinstance(entries, list):
        raise ComposeReadError("include is not a list")
    for entry in entries:
        if isinstance(entry, str):
            found.append(Ref("include", entry, file))
            continue
        entry = _mapping(entry, "an include entry")
        unknown = [key for key in entry if key not in ("path", "env_file", "project_directory")]
        if unknown:
            raise ComposeReadError("an include entry has the key %s, which this reader does not follow" % plain_text(unknown[0], 40))
        found += [Ref("include", item, file) for item in _texts(entry.get("path"), "an include path")] if "path" in entry else []
        found += [Ref("include-env", item, file) for item in _texts(entry["env_file"], "an include env_file")] \
            if entry.get("env_file") is not None else []
        if entry.get("project_directory") is not None:
            found.append(Ref("include-dir", _text(entry["project_directory"], "an include project_directory"), file))
    return found


def _env_file_refs(value: Any, kind: str, file: Path) -> List[Ref]:
    found: List[Ref] = []
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, dict) and kind == "env_file":
            found.append(Ref(kind, _text(item.get("path"), "an env_file path"), file))
        else:
            found.append(Ref(kind, _text(item, "an %s entry" % kind), file))
    return found


def _build_refs(value: Any, file: Path) -> List[Ref]:
    spec = {"context": value} if isinstance(value, str) else _mapping(value, "build")
    context = _text(spec.get("context", "."), "a build context")
    found = [Ref("build", context, file)]
    if spec.get("dockerfile") is not None and not REMOTE_CONTEXT_RE.match(context):
        found.append(Ref("build", os.path.join(context, _text(spec["dockerfile"], "a build dockerfile")), file))
    extra = spec.get("additional_contexts") or {}
    pairs = [str(item).split("=", 1) for item in extra] if isinstance(extra, list) else \
        [[str(k), v] for k, v in _mapping(extra, "additional_contexts").items()]
    for pair in pairs:
        target = pair[1] if len(pair) > 1 else ""
        if isinstance(target, str) and target and not target.startswith(("service:", "target:", "docker-image:")):
            found.append(Ref("build", target, file))
    return found


def references(doc: Mapping[str, Any], *, file: Path) -> List[Ref]:
    """Every file or folder the Compose document `doc` (read from `file`) makes Compose read: the `include` entries (`path`,
    `env_file`, `project_directory`; the short form is a path), each service's `extends` file, `env_file`, `label_file` and
    `build` paths, and the `file` of each top-level secret and config. ComposeReadError for a shape it cannot follow (an
    include that is not a list, a key it does not know in an include or extends entry, a path that is not text): the walk
    fails closed rather than skip something Compose might read."""
    found = _include_refs(doc, file)
    services = doc.get("services")
    if services is not None:
        for name, service in _mapping(services, "services").items():
            service = _mapping(service, "service %s" % plain_text(name, 40))
            extends = service.get("extends")
            if isinstance(extends, dict):
                unknown = [key for key in extends if key not in ("service", "file")]
                if unknown:
                    raise ComposeReadError("an extends entry has the key %s, which this reader does not follow" % plain_text(unknown[0], 40))
                if extends.get("file") is not None:
                    found.append(Ref("extends", _text(extends["file"], "an extends file"), file))
            elif extends is not None and not isinstance(extends, str):
                raise ComposeReadError("extends is neither a service name nor a mapping")
            for key in ("env_file", "label_file"):
                if service.get(key) is not None:
                    found += _env_file_refs(service[key], key, file)
            if service.get("build") is not None:
                found += _build_refs(service["build"], file)
    for top, kind in (("secrets", "secret"), ("configs", "config")):
        if doc.get(top) is not None:
            for name, entry in _mapping(doc[top], top).items():
                entry = _mapping(entry, "%s %s" % (kind, plain_text(name, 40)))
                if entry.get("file") is not None:
                    found.append(Ref(kind, _text(entry["file"], "a %s file" % kind), file))
    return found


# ---------------------------------------------------------------- the walk

class _Item(NamedTuple):
    path: str
    label: str
    bases: Tuple[str, ...]            # project directories that an include entry gave this file


def walk(root: Path, files: Sequence[str], *, lock: dict, run_id: Optional[str]) -> List[str]:
    """The reasons a project's Compose files may not be given to `docker compose`, found before any `compose config` runs.

    Breadth first over every Compose file and every file one `include` or `extends` names, each read by `parse`. Every
    reference (`references`) goes through `read_problem`: it resolves, as Compose joins it (lexically) and as links lead, to a
    regular file or folder inside the project. A relative `include` or `extends` path is resolved from the folder of the file
    that names it, any other path from that folder and from the `project_directory` an include entry gave; a remote path
    (a URL, `oci://`, a git reference) and a variable in any path are refused: `compose config` would read an `env_file` or
    `label_file` that a variable points outside the project before the interpolated view could be judged. The `.env` of each
    folder involved must be a regular file inside the project. A file yq cannot read, a second document, a shape
    `references` cannot follow and more than `MAX_FILES` files are problems too. Same wording style for every problem."""
    problems: List[str] = []
    base = os.path.realpath(str(root))
    queue = [_Item(os.path.join(base, name), "Compose file", ()) for name in files]
    folders = {base}
    seen: set = set()
    while queue and len(seen) < MAX_FILES:
        item = queue.pop(0)
        problem = read_problem(root, item.path, "file", item.label)
        if problem:
            problems.append(problem)
            continue
        real = os.path.realpath(item.path)
        if real in seen or not os.path.isfile(real):
            continue
        seen.add(real)
        folder = os.path.dirname(real)
        folders.add(folder)
        name = plain_text(os.path.basename(real), 60)
        try:
            document = parse(Path(real), root=root, lock=lock, run_id=run_id)
            refs = references(document, file=Path(real))
        except ComposeReadError as exc:
            problems.append("%s %s: %s" % (item.label, name, exc))
            continue
        anchors = list(dict.fromkeys((os.path.dirname(os.path.normpath(item.path)), folder)))   # the file as named, and where its links lead
        project_dirs: List[str] = []
        for ref in sorted(refs, key=lambda r: r.kind != "include-dir"):
            label = _LABELS[ref.kind]
            value = ref.path
            if ref.kind in _REMOTE_CHECKED and REMOTE_PATH_RE.search(value):
                problems.append("%s %s names the remote %s %s; a remote file is not read" % (item.label, name, label, plain_text(value, 80)))
                continue
            if ref.kind == "build" and REMOTE_CONTEXT_RE.match(value):
                continue                                        # a remote build context is refused on the interpolated configuration
            candidates = anchors if ref.kind not in _PROJECT_RELATIVE else list(dict.fromkeys(anchors + list(item.bases)))
            for anchor in candidates:
                joined = os.path.join(anchor, os.path.expanduser(value))
                for target in dict.fromkeys((os.path.normpath(joined), joined)):    # Compose cleans the path lexically; the OS follows links
                    kind = "dir" if ref.kind == "include-dir" else "any" if ref.kind == "build" else "file"
                    problem = read_problem(root, target, kind, label)
                    if problem:
                        problems.append(problem)
                    elif ref.kind in _STATE_CHECKED and inside_state(root, target):
                        problems.append("%s %s is inside the guard's state folder (%s): a Compose file, folder or env file must come from the "
                                        "project itself, so move it out of %s" % (label, plain_text(os.path.relpath(target, os.path.realpath(str(root))), 80),
                                                                                   STATE_NAME, STATE_NAME))
                    elif ref.kind == "include-dir":
                        project_dirs.append(os.path.realpath(target))
                        folders.add(os.path.realpath(target))
                    elif ref.kind in _FOLLOWED:
                        queue.append(_Item(target, "included file" if ref.kind == "include" else "extended file",
                                           tuple(project_dirs) if ref.kind == "include" else item.bases))
    if any(entry.path and os.path.realpath(entry.path) not in seen for entry in queue):
        problems.append("the Compose files include more than %d files" % MAX_FILES)
    for folder in sorted(folders):
        env = os.path.join(folder, ".env")
        try:
            there = importkit.present(Path(env))
        except importkit.Skip as exc:                     # a folder that cannot be searched holds no `.env` for nobody: the project is not read as one that has none
            problems.append("the project .env of %s %s: it is not read as absent" % (plain_text(os.path.relpath(folder, os.path.realpath(str(root))), 80), plain_text(str(exc), 120)))
            continue
        if there:
            problem = read_problem(root, env, "file", "the project .env")
            if problem:
                problems.append(problem)
            elif inside_state(root, env):
                problems.append("the project .env resolves into the guard's state folder (%s) and would feed it to the app: make `.env` a regular "
                                "file of the project" % STATE_NAME)
    return list(dict.fromkeys(problems))
