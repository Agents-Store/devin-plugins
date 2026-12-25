"""Layer 3 of the Telegram surface: a Mini App under test in a browser, with a stubbed Telegram client. No Telegram account, no `api_id`, no network beyond the app.

    tg_miniapp.py write-project --run R --url URL --mode direct-link|attachment-menu|keyboard-button --out DIR [--sdk] [--start-param T] [--chat-type T] [--chat-instance T] [--steps FILE] [--dry-run]
    tg_miniapp.py collect --run R --flow FLOW [--attempt N] [--project DIR]

`write-project` writes a Playwright project the existing web-qa machinery runs (`pw_project.py init`, then `pw_project.py test`, which holds the browser to the scope's origin policy and runs the spec through the
guard at the flow's class). It writes the same files `pw_project.py init` writes (the fixture, the policy module, the config), the fixed library `specs/tg-miniapp-lib.ts`, one generated spec
`specs/tg-miniapp-<mode>.spec.ts` and the two plugin assets that are injected into the page under test, `miniapp/stub-webapp.js` and `miniapp/launch-env.js`. With `--sdk` it also copies the pinned SDK's
browser build (`@tma.js/sdk` 3.3.0, `dist/index.iife.js`) from the `tma-node` install; this script installs nothing (without the install it exits 4 and says so). A page that loads
`telegram-web-app.js` gets the stub from a route (no request reaches telegram.org); a page built with the SDK gets `mockTelegramEnv` called once. Both record the calls the page makes (`MainButton.show`,
`openInvoice`, `sendData`, ...) in `window.__tgCalls`, and neither sends anything anywhere.

The three launch modes are the ones that change initData (`launch_params`, `init_data_for`): `direct-link` (`chat_type`, `chat_instance` and optionally `start_param`), `attachment-menu` (`receiver`, `chat_type`,
`chat_instance`) and `keyboard-button` (initData is empty; only `sendData` works). initData is signed locally with a fake token (`FAKE_TOKEN`) by `initdata.sign` and cross-checked by `initdata.verify` (its `signature` field is a placeholder, `FAKE_SIGNATURE`: the SDK needs the field, only Telegram can sign it); the app under
test is given the same fake token. A signed string is stale for an app that checks `auth_date` after 24 hours: write the project again.

**A generated file is code the user runs, so no template is filled with free text.** The one template holds structure only. A value that comes from the scope, the run, a flow's steps or the app (the URL, `start_param`,
the chat values, selectors, typed text) enters a generated file in exactly one way: inside a JSON literal that `json.dumps` made, at one of the two `{{NAME}}` places of the template (`TITLE` and `CONFIG`); the other
bytes are the plugin's own fixed text. Names of variables, functions, imports and paths come only from the template or from the fixed set of the plugin, never from a value. A value that is not text of
the allowed kind (a NUL, CR, LF, U+2028, U+2029, U+0085 or any other control, format, surrogate, private-use or unassigned character), is too long, or is not the type its place wants, drops the case and a note says
why. The substitution runs once over the template: a value that holds `{{NAME}}` is never expanded again. Every generated source file is also read by `pw_project.refused_token`, the scan `pw_project.py test` runs.

`write-project` writes only below `runs/<run>/web/` or `runs/<run>/telegram/`, never through a link, with the plugin's safe write (`tg_relay.write_in_run`: `O_NOFOLLOW` on every folder, a target that is not a regular file is refused).
`--dry-run` changes nothing. `collect` reads the Playwright report of an attempt (`<project>/results/<flow>-<n>.json`) and writes `runs/<run>/telegram/miniapp/<flow>-<n>.json` (`references/miniapp.md` has the shape):
what the page recorded or sent is hostile input, so it is bounded, typed, cleaned by `termtext` and masked on the parsed form (`importkit.mask_parsed`). Exit codes: 0 ok, 2 usage, 4 a case was dropped (nothing written), the URL
is outside the scope or `tma-node` is not installed, 5 bad state or no result to read.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import functools
import hashlib
import json
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlencode

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts", _HERE.parents[1] / "web-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import cmdkit  # noqa: E402
from cmdkit import Stop, warn  # noqa: E402
import common  # noqa: E402,F401  (puts the guard's scripts on sys.path)
import importkit  # noqa: E402
import initdata  # noqa: E402
from masking import plain_text  # noqa: E402
import origins  # noqa: E402
import provision  # noqa: E402
import pw_project  # noqa: E402
import pw_results  # noqa: E402
import qa_guard  # noqa: E402
import scope as scope_module  # noqa: E402
import termtext  # noqa: E402
import tg_relay  # noqa: E402

SURFACE = "telegram"
SCANNER = "tg-miniapp"                          # the scanner note name (PF-34)
MODES = ("direct-link", "attachment-menu", "keyboard-button")
FAKE_TOKEN = "111111:fake-miniapp-token"       # visibly fake, short, low entropy: not token-shaped, so no scrubber is asked to excuse it
DEFAULT_PLATFORM, DEFAULT_VERSION = "tdesktop", "9.0"
THEME = {"bg_color": "#ffffff", "text_color": "#000000", "hint_color": "#999999", "link_color": "#2481cc", "button_color": "#2481cc",
         "button_text_color": "#ffffff", "secondary_bg_color": "#f0f0f0"}
DEFAULT_CHAT_TYPE = {"direct-link": "sender", "attachment-menu": "private"}
DEFAULT_CHAT_INSTANCE = "4000000000000001"
# `@tma.js/sdk` 3.3.0 refuses initData without a `signature` (the Ed25519 field Telegram added in Bot API 8.0). Only Telegram can sign it, so this is a placeholder of the right shape (base64url text):
# an app that verifies `signature` against Telegram's public key rejects it, an app that checks `hash` accepts it
FAKE_SIGNATURE = "ZmFrZS1zaWduYXR1cmUtZm9yLXRlc3RzLW9ubHk"
DEMO_RECEIVER = {"id": 1002, "first_name": "Bob", "last_name": "Demo", "username": "bob_demo"}
PINS = {"@tma.js/sdk": "3.3.0", "@tma.js/init-data-node": "2.0.8", "tool": "tma-node"}

ASSETS = _HERE.parent / "assets" / "telegram" / "miniapp"
TEMPLATE = "spec.ts.tmpl"
PLUGIN_FILES = {"specs/tg-miniapp-lib.ts": "tg-miniapp-lib.ts", "miniapp/stub-webapp.js": "stub-webapp.js", "miniapp/launch-env.js": "launch-env.js"}
SDK_FILE = "node_modules/@tma.js/sdk/dist/index.iife.js"      # not in the package's `exports`: read by path, from the `tma-node` install only
SDK_TARGET = "miniapp/tma-sdk.iife.js"
MAX_TEMPLATE_BYTES = 64 * 1024
MAX_ASSET_BYTES = 256 * 1024
MAX_SDK_BYTES = 2 * 1024 * 1024
MAX_STEPS_BYTES = 16 * 1024
MAX_STEPS = 50
MAX_TEXT = 300
RESULT_SCHEMA = "deep-qa/tg-miniapp@1"
RUN_SCHEMA = "deep-qa/tg-miniapp-run@1"
ATTACHMENT = "deep-qa-miniapp"                    # the name the spec's attachment has in the Playwright report (`assets/.../tg-miniapp-lib.ts`)
STEPS_SCHEMA = "deep-qa/tg-miniapp-steps@1"
RESULT_FOLDER = "miniapp"                         # runs/<run>/telegram/miniapp/<flow>-<n>.json
ORACLE_IN_URL = "initdata-in-url"
ORACLE_FOREIGN = "miniapp-foreign-origin-links"
LIMITS = {"calls": 500, "args": 4, "text": 200, "hits": 50, "links": 50, "methods": 80, "depth": 3, "keys": 20, "items": 20, "findings": 20}
OUT_ROOTS = ("web", "telegram")
FIRE_EVENTS = ("mainButtonClicked", "secondaryButtonClicked", "backButtonClicked", "settingsButtonClicked", "themeChanged", "viewportChanged", "invoiceClosed", "popupClosed", "qrTextReceived",
               "clipboardTextReceived", "writeAccessRequested", "contactRequested", "fullscreenChanged", "activated", "deactivated")
STEP_KEYS = {"click": ("selector",), "fill": ("selector", "text"), "press": ("key",), "expect-text": ("text",), "expect-visible": ("selector",), "expect-call": ("name", "min"), "fire": ("event", "payload")}
STEP_REQUIRED = {"click": ("selector",), "fill": ("selector", "text"), "press": ("key",), "expect-text": ("text",), "expect-visible": ("selector",), "expect-call": ("name",), "fire": ("event",)}
VALUE_LIMITS = {"start_param": 512, "chat_type": 64, "chat_instance": 64}
_UNWRITABLE = frozenset(("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"))        # control, format, surrogate, private use, unassigned, line and paragraph separators
_PLACEHOLDER_RE = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")
_OPENING_RE = re.compile(r"\{\{")
_PLACEHOLDERS = ("TITLE", "CONFIG")
_PLATFORM_RE = re.compile(r"[a-z][a-z0-9_]{0,31}", re.ASCII)
_VERSION_RE = re.compile(r"[0-9]{1,3}\.[0-9]{1,3}", re.ASCII)
_CALL_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9._]{0,63}", re.ASCII)
_KEY_NAME_RE = re.compile(r"[A-Za-z0-9+_ -]{1,40}", re.ASCII)
_PART_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)
# a generated spec and the library it imports open no connection of their own and start no process
_NETWORK_RE = re.compile(r"\bfetch\(|XMLHttpRequest|WebSocket|\bsendBeacon\b|\.postMessage\(|child_process|\bspawn\(|\bexec\(|node:(?:http|https|net|dgram|tls|dns)\b")


class TemplateError(Exception):
    """A template or asset of the plugin that is not what the generator needs: a bug of the plugin, never of the project."""


@dataclass
class Generated:
    """What `build` made: the files (path in the project to bytes; empty when the case was dropped), why a case was dropped, and the config the spec carries."""
    files: Dict[str, bytes] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)
    config: Dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------- initData and launch parameters

def _check_mode(mode: object) -> str:
    if mode not in MODES:
        raise ValueError("mode is one of %s" % ", ".join(MODES))
    return str(mode)


def init_data_for(mode: str, *, now: Optional[int] = None, start_param: Optional[str] = None, chat_type: Optional[str] = None, chat_instance: Optional[str] = None,
                  user: Optional[Mapping[str, Any]] = None, token: str = FAKE_TOKEN) -> str:
    """The initData a client would send for `mode`, signed by `initdata.sign` with `token` (the fake one by default). `direct-link` carries `user`, `chat_type`, `chat_instance` and `start_param` when given;
    `attachment-menu` also carries `receiver` (the chat partner); `keyboard-button` has no initData at all, the empty string, and refuses the fields that would belong to one. ValueError for an unknown mode
    or fields that do not belong to the mode."""
    _check_mode(mode)
    if mode == "keyboard-button":
        if any(value is not None for value in (start_param, chat_type, chat_instance)):
            raise ValueError("a keyboard-button launch has no initData: start_param, chat_type and chat_instance do not apply")
        return ""
    fields: Dict[str, Any] = {"user": dict(user) if user is not None else dict(initdata.DEMO_USER)}
    if mode == "attachment-menu":
        fields["receiver"] = dict(DEMO_RECEIVER)
    fields["chat_type"] = chat_type if chat_type is not None else DEFAULT_CHAT_TYPE[mode]
    fields["chat_instance"] = chat_instance if chat_instance is not None else DEFAULT_CHAT_INSTANCE
    if start_param is not None:
        fields["start_param"] = start_param
    fields["signature"] = FAKE_SIGNATURE
    return initdata.sign(fields, token, int(time.time()) if now is None else now)


_REQUIRED_FIELDS = {"direct-link": ("user", "chat_type", "chat_instance", "auth_date", "signature", "hash"), "attachment-menu": ("user", "receiver", "chat_type", "chat_instance", "auth_date", "signature", "hash")}


def launch_params(mode: str, init_data: str, *, platform: str = DEFAULT_PLATFORM, version: str = DEFAULT_VERSION) -> str:
    """The launch parameters of a Mini App as the client puts them after the `#` of its URL (and as `mockTelegramEnv` takes them): `tgWebAppData`, `tgWebAppVersion`, `tgWebAppPlatform` and
    `tgWebAppThemeParams`, as one query string. `tgWebAppData` is the initData; a keyboard-button launch has none, so the key is left out. ValueError when `init_data` does not fit `mode`: empty for
    `keyboard-button`, otherwise a query string that holds the fields the mode needs (`direct-link`: `chat_type` and `chat_instance`, no `receiver`; `attachment-menu`: `receiver` as well)."""
    _check_mode(mode)
    if not isinstance(platform, str) or _PLATFORM_RE.fullmatch(platform) is None:
        raise ValueError("platform is a short lower-case word such as tdesktop, android, ios or weba")
    if not isinstance(version, str) or _VERSION_RE.fullmatch(version) is None:
        raise ValueError("version is the Bot API version of the client, such as 9.0")
    pairs: List[Tuple[str, str]] = []
    if mode == "keyboard-button":
        if init_data != "":
            raise ValueError("a keyboard-button launch has no initData")
    else:
        if not isinstance(init_data, str) or init_data == "":
            raise ValueError("a %s launch has initData" % mode)
        found = {key for key, _value in initdata.parse(init_data)}
        missing = [key for key in _REQUIRED_FIELDS[mode] if key not in found]
        if missing:
            raise ValueError("initData of a %s launch needs %s" % (mode, ", ".join(missing)))
        if mode == "direct-link" and "receiver" in found:
            raise ValueError("initData of a direct-link launch has no receiver (that is the attachment menu)")
        pairs.append(("tgWebAppData", init_data))
    pairs += [("tgWebAppVersion", version), ("tgWebAppPlatform", platform), ("tgWebAppThemeParams", json.dumps(THEME, separators=(",", ":")))]
    return urlencode(pairs)


# ---------------------------------------------------------------- values: what may be written into a file

def _writable(text: str) -> bool:
    return all(unicodedata.category(ch) not in _UNWRITABLE for ch in text)


def _text_problem(name: str, value: object, low: int, high: int) -> Optional[str]:
    if not isinstance(value, str) or not low <= len(value) <= high:
        return "%s is text of %d to %d characters" % (name, low, high)
    if not _writable(value):
        return "%s holds a control, format, line-separator or other character that cannot stand in a source file" % name
    return None


def check_values(start_param: Optional[str], chat_type: Optional[str], chat_instance: Optional[str], url: str) -> List[str]:
    """The reasons a case cannot be written: a problem names the value and the rule, never the value."""
    problems: List[str] = []
    for name, value in (("start_param", start_param), ("chat_type", chat_type), ("chat_instance", chat_instance)):
        if value is not None:
            problem = _text_problem(name, value, 1, VALUE_LIMITS[name])
            if problem:
                problems.append(problem)
    problem = _text_problem("url", url, 1, 2000)
    if problem:
        problems.append(problem)
    return problems


def _json_payload(value: Any, depth: int = 0, budget: Optional[List[int]] = None) -> bool:
    budget = budget if budget is not None else [100]
    budget[0] -= 1
    if budget[0] < 0 or depth > 4:
        return False
    if isinstance(value, str):
        return len(value) <= MAX_TEXT and _writable(value)
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, int):
        return abs(value) <= 2 ** 53
    if isinstance(value, list):
        return len(value) <= 20 and all(_json_payload(v, depth + 1, budget) for v in value)
    if isinstance(value, dict):
        return len(value) <= 20 and all(isinstance(k, str) and 1 <= len(k) <= 64 and k != "__proto__" and _writable(k) and _json_payload(v, depth + 1, budget) for k, v in value.items())
    return False


def check_steps(raw: object) -> Tuple[List[Dict[str, Any]], List[str]]:
    """`(steps, problems)` of a steps document `{"schema": STEPS_SCHEMA, "steps": [...]}`. A step is `{"op": ...}` with the keys of that op (`STEP_KEYS`), nothing else: its values are data for the fixed
    interpreter of the library, never code. `None` is no steps."""
    if raw is None:
        return [], []
    if not isinstance(raw, dict) or raw.get("schema") != STEPS_SCHEMA or set(raw) - {"schema", "steps"} or not isinstance(raw.get("steps"), list):
        return [], ["the steps file is {\"schema\": \"%s\", \"steps\": [...]}" % STEPS_SCHEMA]
    if len(raw["steps"]) > MAX_STEPS:
        return [], ["a spec has at most %d steps" % MAX_STEPS]
    steps: List[Dict[str, Any]] = []
    problems: List[str] = []
    for number, step in enumerate(raw["steps"]):
        where = "step %d" % number
        op = step.get("op") if isinstance(step, dict) else None
        if op not in STEP_KEYS:
            problems.append("%s: op is one of %s" % (where, ", ".join(STEP_KEYS)))
            continue
        extra = sorted(set(step) - set(STEP_KEYS[op]) - {"op"})
        missing = [k for k in STEP_REQUIRED[op] if k not in step]
        if extra or missing:
            problems.append("%s: %s takes %s (%s)" % (where, op, ", ".join(STEP_KEYS[op]), "unknown key" if extra else "missing key"))
            continue
        clean: Dict[str, Any] = {"op": op}
        for key in STEP_KEYS[op]:
            if key not in step:
                continue
            value = step[key]
            problem = None
            if key in ("selector", "text"):
                problem = _text_problem("%s %s" % (where, key), value, 1, MAX_TEXT)
            elif key == "key":
                problem = None if isinstance(value, str) and _KEY_NAME_RE.fullmatch(value) else "%s: key is a Playwright key name such as Enter" % where
            elif key == "name":
                problem = None if isinstance(value, str) and _CALL_NAME_RE.fullmatch(value) else "%s: name is a call such as MainButton.show" % where
            elif key == "min":
                problem = None if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 100 else "%s: min is a whole number from 1 to 100" % where
            elif key == "event":
                problem = None if value in FIRE_EVENTS else "%s: event is one of %s" % (where, ", ".join(FIRE_EVENTS))
            elif key == "payload":
                problem = None if _json_payload(value) else "%s: payload is a small JSON value" % where
            if problem:
                problems.append(problem)
            else:
                clean[key] = value
        steps.append(clean)
    return ([], problems) if problems else (steps, [])


def literal(value: Any) -> str:
    """The one way a value reaches a generated file: a JSON literal made by `json.dumps`, all ASCII (so U+2028 and U+2029 are escapes), with `<`, `>` and `&` written as `\\u00XX` escapes. It is valid TypeScript and
    reads back with `json.loads` as the value it was made from."""
    text = json.dumps(value, ensure_ascii=True, allow_nan=False, indent=2)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


# ---------------------------------------------------------------- the files

def _read_asset(name: str, limit: int) -> bytes:
    try:
        fd = os.open(str(ASSETS / name), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise TemplateError("the plugin asset %s is missing" % name) from exc
    try:
        data = os.read(fd, limit + 1)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise TemplateError("the plugin asset %s is too large" % name)
    return data


@functools.lru_cache(maxsize=4)
def structure(template: str) -> str:
    """The template text, before any value. Held to the template rules: every `{{...}}` is one of `_PLACEHOLDERS`, each once, nothing opens a connection or starts a process."""
    names = _PLACEHOLDER_RE.findall(template)
    if sorted(names) != sorted(_PLACEHOLDERS):
        raise TemplateError("the spec template has the placeholders %s, not exactly %s" % (", ".join(names), ", ".join(_PLACEHOLDERS)))
    if _OPENING_RE.search(_PLACEHOLDER_RE.sub("", template)):
        raise TemplateError("the spec template holds a `{{` that is not a placeholder")
    if _NETWORK_RE.search(template):
        raise TemplateError("the spec template opens a connection or starts a process")
    return template


def spec_path(mode: str) -> str:
    """The path of the generated spec in the project: a fixed set, never built from a value."""
    return "specs/tg-miniapp-%s.spec.ts" % _check_mode(mode)


def _fill(template: str, values: Mapping[str, str]) -> str:
    return _PLACEHOLDER_RE.sub(lambda found: values[found.group(1)], template)           # one pass: what a value holds is never read as a placeholder


def build(mode: str, url: str, *, start_param: Optional[str] = None, chat_type: Optional[str] = None, chat_instance: Optional[str] = None, steps: Optional[object] = None,
          sdk: Optional[bytes] = None, now: Optional[int] = None, platform: str = DEFAULT_PLATFORM, version: str = DEFAULT_VERSION) -> Generated:
    """The project of one Mini App case (path in the project to bytes). ValueError for a mode, platform or version that does not exist; a value that cannot be emitted drops the case (empty `files`, the reason in
    `notes`). `sdk` is the bytes of the pinned SDK's browser build, or None for an app that loads `telegram-web-app.js`. Pure: nothing is read from the project or written."""
    _check_mode(mode)
    problems = check_values(start_param, chat_type, chat_instance, url)
    clean_steps, step_problems = check_steps(steps)
    problems += step_problems
    if mode == "keyboard-button" and any(v is not None for v in (start_param, chat_type, chat_instance)):
        problems.append("a keyboard-button launch has no initData: start_param, chat_type and chat_instance do not apply")
    if problems:
        return Generated(notes=["the case %s was not written: %s" % (mode, "; ".join(problems))])
    data = init_data_for(mode, now=now, start_param=start_param, chat_type=chat_type, chat_instance=chat_instance)
    params = launch_params(mode, data, platform=platform, version=version)
    if data:
        verdict = initdata.verify(data, FAKE_TOKEN)                                          # the cross-check: what the plugin signed is what a validator accepts
        if not verdict.ok:
            raise TemplateError("the initData the plugin signed does not verify: %s" % verdict.reason)
    config = {"mode": mode, "url": url, "sdk": sdk is not None, "launch": {"mode": mode, "initData": data, "launchParams": params, "version": version, "platform": platform, "themeParams": THEME},
              "steps": clean_steps}
    template = structure(_read_asset(TEMPLATE, MAX_TEMPLATE_BYTES).decode("utf-8"))
    title = "Mini App launch (%s)" % mode                                                    # a fixed text: the mode is one of MODES
    text = _fill(template, {"TITLE": literal(title), "CONFIG": literal(config)})
    files: Dict[str, bytes] = {spec_path(mode): text.encode("utf-8")}
    for target, name in PLUGIN_FILES.items():
        files[target] = _read_asset(name, MAX_ASSET_BYTES)
    for name in pw_project.ASSET_FILES:
        files[name] = (pw_project.ASSETS / name).read_bytes()
    files["package.json"] = b'{\n  "private": true\n}\n'
    if sdk is not None:
        files[SDK_TARGET] = sdk
    for name, body in files.items():
        if name.endswith(".ts"):
            token = pw_project.refused_token(body.decode("utf-8"), posix_dir(name))
            if token is not None and name.startswith("specs/"):
                raise TemplateError("%s would be refused by pw_project.py test (%s): a bug of the plugin" % (name, token))
    return Generated(files=files, notes=[], config=config)


def posix_dir(name: str) -> str:
    return name.rsplit("/", 1)[0] if "/" in name else "."


# ---------------------------------------------------------------- the command: write-project

def out_parts(value: object) -> List[str]:
    """`--out`: a folder below `runs/<run>/web/` or `runs/<run>/telegram/`, named with plain parts."""
    parts = value.split("/") if isinstance(value, str) else []
    if len(parts) < 2 or len(parts) > 5 or parts[0] not in OUT_ROOTS or any(_PART_RE.fullmatch(p) is None or p in (".", "..") for p in parts):
        raise Stop(2, "--out is a folder below web/ or telegram/ of the run with plain names, such as web/project: %s" % plain_text(str(value), 60))
    return parts


def _app_url(root: Path, value: str) -> str:
    try:
        scheme, host, port, path = cmdkit.split_url(value, "--url")
    except ValueError as exc:
        raise Stop(2, str(exc))
    shown = cmdkit.show_url(scheme, host, port, path)
    state = qa_guard.load_state(root)
    if state.status != "ok" or state.scope is None:
        raise Stop(5, "scope.yml is %s: a Mini App run needs a valid scope" % state.status)
    policy = origins.build(scope_module.public_view(state.scope))
    if not origins.allowed(policy, shown):
        raise Stop(4, "--url %s is outside the scope's browser origins (a `url` target of the scope; `bot:` targets have no origin)" % plain_text(shown, 80))
    return shown


def _read_steps(root: Path, value: Optional[str]) -> Optional[object]:
    if value is None:
        return None
    path = cmdkit.file_arg(root, value, "--steps", MAX_STEPS_BYTES)

    def pairs(items: Sequence[Tuple[str, Any]]) -> Dict[str, Any]:
        found: Dict[str, Any] = {}
        for key, item in items:
            if key in found:
                raise ValueError("duplicate key")
            found[key] = item
        return found

    try:
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=pairs, parse_constant=lambda name: (_ for _ in ()).throw(ValueError(name)))
    except (ValueError, UnicodeError):
        raise Stop(2, "--steps is not a JSON file with distinct keys")


def _read_sdk(environ: Mapping[str, str]) -> bytes:
    """The pinned SDK's browser build from the `tma-node` install; Stop 4 without it. Nothing is installed here: installing a tool needs the owner's yes. What is injected into the page under test must be
    the file the lock pins, so: the install marker names the pinned version, the path has no link on the way (read below the install folder with `O_NOFOLLOW`), and the sha256 equals the pin and a longer file is not read of
    `tools.lock.json` (`files` of the `tma-node` entry). A file that differs is refused (Stop 5) and nothing is written."""
    try:
        lock = provision.load_lock()
        entry = lock["tools"]["tma-node"]
        directory = provision.install_dir("tma-node", lock, environ)
        pin = entry["files"][SDK_FILE]
        wanted_sha, wanted_size = pin["sha256"], pin["bytes"]
    except (provision.IntegrityError, ValueError, KeyError, TypeError) as exc:
        raise Stop(5, "tools.lock.json: %s" % plain_text(str(exc), 120))
    marker = provision._read_marker(directory)
    if marker is None or marker.get("name") != "tma-node" or marker.get("version") != entry["version"]:
        raise Stop(4, "tma-node (@tma.js/sdk %s) is not installed (no install marker for the pinned version): ask the owner to run provision.py install --tool tma-node --yes, or leave --sdk out and use the stub"
                   % PINS["@tma.js/sdk"])
    try:
        data = importkit.read_plain(directory / SDK_FILE, min(MAX_SDK_BYTES, wanted_size), base=directory)         # a file longer than the pin is not read at all
    except importkit.Skip as exc:
        raise Stop(4, "the SDK browser build of tma-node cannot be read as a plain file below its install folder (%s): reinstall tma-node" % plain_text(str(exc), 80))
    if hashlib.sha256(data).hexdigest() != wanted_sha:
        raise Stop(5, "%s differs from the pin of tools.lock.json (size %d, sha256 %s...): nothing is injected; reinstall tma-node" % (SDK_FILE, len(data), hashlib.sha256(data).hexdigest()[:12]))
    return data


def write_files(root: Path, run_id: str, base: Sequence[str], files: Mapping[str, bytes]) -> None:
    """Every file below `runs/<run>/<base>/`, each through `tg_relay.write_in_run` (no link is followed, a target that is not a regular file is refused)."""
    for name, data in sorted(files.items()):
        pieces = name.split("/")
        tg_relay.write_in_run(root, run_id, list(base) + pieces[:-1], pieces[-1], data)


def cmd_write_project(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    cmdkit.need_run(root, args.run)
    base = out_parts(args.out)
    url = _app_url(root, args.url)
    steps = _read_steps(root, args.steps)
    sdk = _read_sdk(environ) if args.sdk else None
    built = build(args.mode, url, start_param=args.start_param, chat_type=args.chat_type, chat_instance=args.chat_instance, steps=steps, sdk=sdk, platform=args.platform, version=args.client_version)
    for note in built.notes:
        warn(note)
    if not built.files:
        sys.stdout.write(json.dumps({"tool": SCANNER, "mode": args.mode, "dropped": 1, "written": []}) + "\n")
        return 4
    shown = initdata.masked(built.config["launch"]["initData"]) if built.config["launch"]["initData"] else ""
    if not args.dry_run:
        try:
            write_files(root, args.run, base, built.files)
        except ValueError as exc:
            raise Stop(5, str(exc))
    sys.stdout.write(json.dumps({"tool": SCANNER, "mode": args.mode, "out": "/".join(base), "spec": spec_path(args.mode), "files": sorted(built.files), "sdk": sdk is not None, "init_data": shown,
                                 "dry_run": bool(args.dry_run), "dropped": 0}) + "\n")
    return 0


# ---------------------------------------------------------------- the command: collect

def _clip(value: object, limit: int = LIMITS["text"]) -> str:
    """One line of at most `limit` characters from text the page chose: `termtext.clean` (escape sequences removed, hidden and bidi characters shown as `<U+XXXX>` tokens, so the evidence stays)."""
    shown = termtext.clean("" if value is None else str(value), limit=limit * 4).text
    return " ".join(shown.split())[:limit]


def _scalar(value: Any, depth: int = 0) -> Any:
    """A value the page recorded, bounded: text clipped, depth and width limited. The page chooses every byte, so nothing else is kept."""
    if isinstance(value, str):
        return _clip(value)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value if isinstance(value, int) and abs(value) <= 2 ** 53 else (value if isinstance(value, float) and value == value and abs(value) < 1e15 else _clip(str(value), 40))
    if depth >= LIMITS["depth"]:
        return "[object]"
    if isinstance(value, list):
        return [_scalar(v, depth + 1) for v in value[:LIMITS["items"]]]
    if isinstance(value, dict):
        return {_clip(k, 64): _scalar(v, depth + 1) for k, v in list(value.items())[:LIMITS["keys"]]}
    return "[unreadable]"


def _calls(raw: object) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    calls: List[Dict[str, Any]] = []
    counts: Dict[str, int] = {}
    for item in (raw if isinstance(raw, list) else [])[:LIMITS["calls"]]:
        if not isinstance(item, dict) or not isinstance(item.get("m"), str):
            continue
        name = _clip(item["m"], 80)
        entry: Dict[str, Any] = {"m": name, "a": [_scalar(a) for a in (item.get("a") if isinstance(item.get("a"), list) else [])[:LIMITS["args"]]]}
        if isinstance(item.get("x"), str):
            entry["x"] = _clip(item["x"], 80)
        calls.append(entry)
        if name in counts or len(counts) < LIMITS["methods"]:
            counts[name] = counts.get(name, 0) + 1
    return calls, counts


def _int(value: object, high: int = 10 ** 9) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= high else 0


def _prefix(value: object) -> str:
    """What stands before initData in a header (`tma `, `Bearer `), cleaned like every text but with its trailing space kept."""
    return termtext.clean(value[:16] if isinstance(value, str) else "", limit=64).text.replace("\n", " ")[:40]


def _hits(raw: object) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for item in (raw if isinstance(raw, list) else [])[:LIMITS["hits"]]:
        if isinstance(item, dict) and item.get("where") in ("path", "query", "header", "json", "form", "body"):
            out.append({"method": _clip(item.get("method"), 8), "same_origin": item.get("same_origin") is True, "path": _clip(item.get("path"), 300), "where": item["where"],
                        "name": _clip(item.get("name"), 64), "prefix": _prefix(item.get("prefix"))})
    return out


def _links(raw: object) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for item in (raw if isinstance(raw, list) else [])[:LIMITS["links"]]:
        if isinstance(item, dict) and isinstance(item.get("origin"), str):
            via = [_clip(v, 16) for v in (item.get("via") if isinstance(item.get("via"), list) else [])[:8] if isinstance(v, str)]
            out.append({"origin": _clip(item["origin"], 200), "via": via, "count": _int(item.get("count"), 10 ** 6), "telegram_own": item.get("telegram_own") is True})
    return out


def _candidate(hit: Mapping[str, Any]) -> Dict[str, Any]:
    """The candidate of one `initdata-in-url` hit, in the shape the plugin's importers write (`importkit.candidate`: the id is `TG-` and 8 hex digits of surface, route, oracle and signature; `confidence` is
    `low`, the verifier's to raise). It carries no `evidence`: `tg_results.py` copies this result below `evidence/telegram/` and adds that path before `findings.normalize`, as the other importers do."""
    place = "path" if hit["where"] == "path" else "query string"
    route = "%s %s" % (hit["method"], hit["path"])
    signature = importkit.signature("initData in the %s %s" % (place, hit["name"]))
    made = importkit.candidate(SURFACE, "TG-", route, ORACLE_IN_URL, signature)
    made.update({"title": "initData is sent in the %s of a request" % place, "kind": "security", "severity": "medium", "oracle_level": 1, "confidence": "low",
                 "expected": "initData goes in a header or the body, never in a URL (proxies and servers log URLs)",
                 "actual": "%s carries it in the %s%s" % (route, hit["where"], " `%s`" % hit["name"] if hit["name"] else ""),
                 "steps": ["launch the Mini App with the plugin's stub and fake initData", "watch the requests the page makes"],
                 "where": hit["where"], "name": hit["name"], "method": hit["method"], "path": hit["path"], "same_origin": hit["same_origin"]})
    return made


def shape(document: object, flow: str, attempt: int, test_status: str) -> Dict[str, Any]:
    """The result of one run from the spec's attachment (`deep-qa/tg-miniapp-run@1`), typed and bounded: unknown keys are dropped, every text is clipped and cleaned, lists are cut. ValueError when the
    attachment is not that document."""
    if not isinstance(document, dict) or document.get("schema") != RUN_SCHEMA or document.get("mode") not in MODES:
        raise ValueError("the attachment is not a %s document" % RUN_SCHEMA)
    launch = document.get("launch") if isinstance(document.get("launch"), dict) else {}
    calls, counts = _calls(document.get("calls"))
    hits = _hits(document.get("init_data_requests"))
    links = _links(document.get("foreign_links"))
    in_url = [h for h in hits if h["where"] in ("path", "query")]
    sent = [h for h in hits if h["where"] not in ("path", "query")]
    findings: List[Dict[str, Any]] = []
    seen = set()
    for hit in in_url:
        key = (hit["method"], hit["where"], hit["name"], hit["path"])
        if key in seen or len(findings) >= LIMITS["findings"]:
            continue
        seen.add(key)
        findings.append(_candidate(hit))
    manual = [{"oracle": ORACLE_FOREIGN, "title": "the app links to other origins: Bot API 10.2 origin hardening is not reproduced by a stub, so read them by hand",
               "origins": links}] if links else []
    auth = next((h for h in sent if h["same_origin"] and h["where"] in ("header", "json", "form")), None)
    launch_error = launch.get("launch_error") if isinstance(launch.get("launch_error"), str) else None
    notes: List[str] = []
    if launch_error:
        notes.append("the launch environment reported: %s" % _clip(launch_error, 120))
    if test_status != "passed":
        notes.append("the Playwright test did not pass (%s): what the page recorded up to then is kept" % _clip(test_status, 20))
    complete = test_status == "passed" and not launch_error
    return {"schema": RESULT_SCHEMA, "tool": SCANNER, "flow": flow, "attempt": attempt, "mode": document["mode"], "sdk": document.get("sdk") is True, "app_origin": _clip(document.get("app_origin"), 200),
            "test_status": _clip(test_status, 20), "status": "findings" if findings else ("clean" if complete else "incomplete"), "complete": complete,
            "launch": {"platform": _clip(launch.get("platform"), 32), "version": _clip(launch.get("version"), 16), "has_init_data": launch.get("has_init_data") is True,
                       "init_data": _clip(launch.get("init_data"), 300), "launch_error": launch_error and _clip(launch_error, 120)},
            "calls": calls, "call_counts": counts, "calls_dropped": _int(document.get("calls_dropped")), "requests_seen": _int(document.get("requests_seen")),
            "init_data_requests": sent, "in_url": in_url, "auth_call": None if auth is None else {"method": auth["method"], "path": auth["path"], "in": auth["where"], "name": auth["name"], "prefix": auth["prefix"]},
            "findings": findings, "manual": manual, "notes": notes}


def find_attachment(document: object, project: Path) -> Tuple[Optional[Dict[str, Any]], str]:
    """The last `deep-qa-miniapp` attachment of a Playwright report as `(parsed JSON, the test's status)`; `(None, "")` when there is none."""
    found: Optional[Dict[str, Any]] = None
    status = ""
    refused: set = set()
    for _spec, test, _titles in pw_results._tests(document):
        for result in pw_results._list(test.get("results")):
            result = pw_results._dict(result)
            for attachment in pw_results._list(result.get("attachments")):
                attachment = pw_results._dict(attachment)
                if attachment.get("name") == ATTACHMENT:
                    parsed = pw_results._attachment_json(project, attachment, refused)
                    if parsed is not None:
                        found, status = parsed, pw_results._str(result.get("status"))
    return found, status


def cmd_collect(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    del environ
    run_dir = cmdkit.need_run(root, args.run)
    flow = cmdkit.flow_arg(args.flow)
    if flow is None or args.attempt < 1 or args.attempt > 99:
        raise Stop(2, "--flow is a flow id and --attempt a number from 1 to 99")
    base = out_parts(args.project)
    project = run_dir.joinpath(*base)
    began = time.monotonic()
    name = "%s-%d.json" % (flow, args.attempt)
    try:
        report = importkit.read_json(project / "results" / name, base=run_dir)
        document, test_status = find_attachment(report, project)
        if document is None:
            raise importkit.Skip("the report holds no %s attachment" % ATTACHMENT)
        result = shape(document, flow, args.attempt, test_status)
    except (importkit.Skip, pw_results._Skip, ValueError, RecursionError) as exc:
        cmdkit.ledger_note(root, args.run, {"scanner": SCANNER, "status": "failed", "exit": 5, "results": 0, "seconds": int(time.monotonic() - began), "error": plain_text(str(exc), 120)}, surface=SURFACE)
        raise Stop(5, "no Mini App result of %s could be read (%s): a run that left no report is not a pass" % (plain_text(name, 60), plain_text(str(exc), 100)))
    masked = importkit.mask_parsed(result, root)
    try:
        tg_relay.write_in_run(root, args.run, [SURFACE, RESULT_FOLDER], name, (json.dumps(masked, indent=2) + "\n").encode("utf-8"))
    except ValueError as exc:
        raise Stop(5, str(exc))
    cmdkit.ledger_note(root, args.run, {"scanner": SCANNER, "status": "ran", "exit": 0, "results": len(masked["findings"]), "seconds": int(time.monotonic() - began)}, surface=SURFACE)
    sys.stdout.write(json.dumps({"tool": SCANNER, "flow": flow, "attempt": args.attempt, "status": masked["status"], "complete": masked["complete"], "findings": len(masked["findings"]),
                                 "manual": len(masked["manual"]), "calls": len(masked["calls"]), "out": "%s/%s/%s" % (SURFACE, RESULT_FOLDER, name)}) + "\n")
    return 0


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tg_miniapp.py", allow_abbrev=False, description="A Mini App under test in a browser with a stubbed Telegram client: write the Playwright project, collect its result.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("write-project", help="write the Playwright project of one launch mode into --out", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--url", required=True, help="the Mini App's URL: a `url` target of the scope, no query or fragment")
    p.add_argument("--mode", required=True, choices=MODES)
    p.add_argument("--out", required=True, metavar="DIR", help="a folder below web/ or telegram/ of the run, such as web/project (the project `pw_project.py init` made)")
    p.add_argument("--sdk", action="store_true", help="the app is built with @tma.js/sdk: inject its pinned browser build and call mockTelegramEnv once (needs the tma-node install)")
    p.add_argument("--start-param", metavar="TEXT", help="direct-link and attachment-menu: the start_param of initData")
    p.add_argument("--chat-type", metavar="TEXT", help="direct-link and attachment-menu: the chat_type of initData (default sender or private)")
    p.add_argument("--chat-instance", metavar="TEXT", help="direct-link and attachment-menu: the chat_instance of initData")
    p.add_argument("--platform", default=DEFAULT_PLATFORM, metavar="NAME", help="the client platform (default %s)" % DEFAULT_PLATFORM)
    p.add_argument("--client-version", default=DEFAULT_VERSION, metavar="X.Y", help="the Bot API version of the client (default %s)" % DEFAULT_VERSION)
    p.add_argument("--steps", metavar="FILE", help="a JSON file of the project with the steps of the spec (%s)" % ", ".join(STEP_KEYS))
    p.add_argument("--dry-run", action="store_true", help="check and report; write nothing")
    p.set_defaults(func=cmd_write_project)
    p = sub.add_parser("collect", help="read the Playwright report of an attempt and write the result below telegram/miniapp/", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--flow", required=True, help="the id of the flow `pw_project.py test` ran")
    p.add_argument("--attempt", type=int, default=1, metavar="N")
    p.add_argument("--project", default="web/project", metavar="DIR", help="the project folder below the run (default web/project)")
    p.set_defaults(func=cmd_collect)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {TemplateError: 5})


if __name__ == "__main__":
    sys.exit(main())
