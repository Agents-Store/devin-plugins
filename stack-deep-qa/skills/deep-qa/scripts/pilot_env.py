"""The local values of a pilot's stack: one private file, `.deep-qa/env/pilot.env`, for the Compose file of the pilot (plan 6, task 10).

    pilot_env.py [--root PROJECT] --compose FILE [--set NAME=VALUE ...] [--generate NAME ...] [--shape NAME=ALPHABET:LENGTH[:PREFIX] ...] [--empty NAME ...] [--from-env NAME ...] [--force]

It writes a file, so it is not an importer of results and not listed in `tools.IMPORTER_PATHS` (`pilot.py` is the one that is). It prints names only.

- `--compose` must be a `.yml` or `.yaml` file whose name does not start with `.env`.
- It writes the names that the Compose file reads and the names that `--set`, `--generate`, `--shape` or `--empty` give: nothing else. `.env.example` or `.env.sample` (next to the Compose file and in the project root) only
  supplies the defaults of names that Compose reads; a name that is in the example but neither read nor given is not written, and is listed in the report as `example_unread` (sorted, at most 50, with
  `example_unread_total` when there are more) and on standard error, names only: the app may need such a name (a value it does not get makes it start without one), so give it with an option or add it to the Compose file. **Never** the project's own `.env` or `.env.*` is read. Compose is read as text only:
  `${NAME}`, `${NAME:-default}` and `$NAME` are found, except in a comment (a whole line or the part after ` #`; a `#` inside a block scalar such as `command: |` is part of the script, not a comment); `include`, `extends` and `env_file` are not followed.
- A secret gets `secrets.token_urlsafe(32)`; a URL or host gets the name of the Compose service on the sandbox's network (the service whose name or image fits the variable or the URL's scheme; a
  password inside the URL is the generated password of that service); a third party's key (a vendor's name in the variable's name, or `API_KEY`, `BOT_TOKEN`, `CLIENT_SECRET`...) stays empty; any
  other name takes the default of the project's example or of the Compose file. A secret is found by a stem anywhere in the name (`PGPASSWORD`, `MYSQL_PWD`, `TG_API_HASH`, `SVC_AUTH`, `DB_PASSPHRASE`, `DSN`, `CERT`, `KEY_ID`...).
- **The process environment is never read for a name the Compose file references** (the Compose file is the repository's text, and it would choose which variables of the operator's shell are copied into the file): `--from-env NAME`
  (repeatable) is the one way. NAME must be a plain variable that the Compose file reads or an option gives: a name that looks like a secret, a third party's key, a URL or a name that changes how a command runs is refused (exit 4), a name that is unset is exit 2.
- A name that changes how a command runs (`envfile.refused`: a proxy, a trust store, the loader, an interpreter's switches, a package tool's configuration, the resolver's files, Compose's own, `PATH`...) is **not written**, whoever gives it: the note on standard
  error and `refused_names` in the report name each one. The lease's shell and the plugin's own tools would honour such a name.
- `--set NAME=VALUE` is for switches only (`SEND_UPDATES=false`). A NAME that holds a sensitive stem of the guard's masking table (token, secret, passw, key, auth, cookie, session) is refused.
- `--generate NAME` (repeatable) gives NAME a fresh `secrets.token_urlsafe(32)` whatever its name looks like (a name the heuristics would leave plain or empty); `--shape NAME=ALPHABET:LENGTH[:PREFIX]` (repeatable) gives it a random
  value of the shape the app checks: ALPHABET is `hex` (`0-9a-f`), `base32` (`A-Z2-7`), `base62` (`A-Za-z0-9`), `urlsafe` (`A-Za-z0-9-_`) or `digits`; LENGTH is 6 to 256 characters after the PREFIX (`[A-Za-z0-9_-]`, up to 16).
  Characters are drawn with `secrets.choice`; a draw that has the shape of a live credential is drawn again (20 times at most, then exit 2). Both are allowed for sensitive names, `--set` is not. An option wins over the
  heuristics; a name in two options is exit 2.
- `--empty NAME` (repeatable) writes `NAME=` and lists it under `empty_explicit`: the way to leave a vendor's value out (a third party's password-stem name would otherwise get a generated value that no service
  accepts). It wins over the heuristics and is allowed for sensitive names. `generated`, `generated_explicit` and `shaped` values are placeholders that no real service accepts: a pilot report says so.
- The note that a scope's role variable is not set is not printed here: the values exist on the lease only (`secrets_scrub.unset_note(False)`).
- A default, a `--set` value or an environment value that has the shape of a live credential (`secrets_scrub.production_shaped`) is refused, naming the variable and never the value; nothing is written.
- It writes only below the project's own `.deep-qa/env/` (it makes `env/` but never `.deep-qa/` itself: a project without `.deep-qa/` is refused, exit 2), there is no `--out`, and no link may stand on that path (`.deep-qa` itself included): every step is opened without following links, relative to
  the folder above it. The file has mode 0600 and the folder 0700. An existing file is not replaced without `--force`, and `--force` replaces only a plain file of that one name there, so it can
  never reach `scope.yml`, an approval or a ledger.

Exit codes: 0 ok; 2 bad input; 4 refused (a live-shaped value, a sensitive `--set` name, an existing file); 5 a link or another thing on the path, or state that cannot be read or written.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import re
import secrets
import stat
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import quote, urlsplit, urlunsplit

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import cmdkit  # noqa: E402
import envfile  # noqa: E402
from cmdkit import Stop  # noqa: E402
from common import paths  # noqa: E402
import importkit  # noqa: E402
from masking import SENSITIVE_NAME_RE  # noqa: E402  (the guard's own table of sensitive stems)
import secrets_scrub  # noqa: E402

SCHEMA_ENV = "deep-qa/pilot-env@1"
ENV_FOLDER = "env"
ENV_FILE = "pilot.env"
MAX_COMPOSE_BYTES = 1048576
MAX_EXAMPLE_BYTES = 262144
MAX_UNREAD_SHOWN = 50                  # names of the example that nothing reads, listed in the report
O_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _emit(obj: object) -> None:
    sys.stdout.write(json.dumps(obj, indent=2) + "\n")


def _read(path: Path, limit: int, what: str, base: Optional[Path] = None) -> bytes:
    try:
        return importkit.read_plain(path, limit, base=base)
    except importkit.Skip:
        raise Stop(2, "%s is not a plain file within %d bytes" % (what, limit)) from None



NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_BRACED = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?+])([^${}]*))?\}")
_BARE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")
_EXAMPLE_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")
VENDOR_WORDS = frozenset(("OPENAI", "ANTHROPIC", "GEMINI", "GOOGLE", "STRIPE", "LIQPAY", "PAYPAL", "TWILIO", "SENDGRID", "MAILGUN", "POSTMARK", "RESEND", "SENTRY", "AWS", "AZURE", "GITHUB",
                          "GITLAB", "SLACK", "DISCORD", "TELEGRAM", "FIREBASE", "FCM", "APNS", "CLOUDFLARE", "FACEBOOK", "META", "TIKTOK", "MAPBOX", "ALGOLIA"))
VENDOR_PARTS = ("API_KEY", "API_TOKEN", "BOT_TOKEN", "OAUTH", "CLIENT_ID", "CLIENT_SECRET")
SECRET_WORDS = frozenset(("SECRET", "PASSWORD", "PASSWD", "PASS", "TOKEN", "SALT", "PRIVATE", "SIGNING", "ENCRYPTION", "CREDENTIAL", "CREDENTIALS"))
# Stems that make a name a secret wherever they stand in it (`PGPASSWORD`, `MYSQL_PWD`, `TG_API_HASH`, `SVC_AUTH`): a database password and an API hash have names that no whole-word table sees. `PASS` and a last word `KEY`
# stay whole-word rules, because they are short words of other names (`PASSENGER`, `MONKEY`).
SECRET_STEMS = ("SECRET", "PASSWORD", "PASSWD", "PASSPHRASE", "PWD", "TOKEN", "SALT", "PRIVATE", "SIGNING", "ENCRYPTION", "CREDENTIAL", "HASH", "AUTH", "DSN", "CERT", "KEY_ID")
NUMERIC_TAILS = frozenset(("TTL", "EXPIRY", "EXPIRES", "EXPIRATION", "LENGTH", "MIN", "MAX", "TIMEOUT", "ENABLED", "DISABLED", "ROUNDS", "COUNT", "SIZE", "FILE", "PATH", "DIR", "NAME", "TYPE",
                          "MODE", "LIMIT", "HEADER", "COOKIE", "FIELD", "PREFIX"))
URL_TAILS = frozenset(("URL", "URI", "ENDPOINT", "HOST", "HOSTNAME", "ADDR", "ADDRESS"))
LOCAL_HOSTS = frozenset(("localhost", "127.0.0.1", "0.0.0.0", "host.docker.internal"))
HOST_NAMES = frozenset(("PATH", "HOME", "USER", "PWD", "OLDPWD", "SHELL", "LOGNAME", "TMPDIR", "HOSTNAME", "LANG", "TERM", "DISPLAY", "LD_LIBRARY_PATH", "LD_PRELOAD"))
GENERIC_WORDS = frozenset(("url", "uri", "host", "hostname", "endpoint", "addr", "address", "base", "api", "internal", "server", "service", "local", "dev", "app", "main", "public", "private"))
SCHEME_TOKENS = {"postgres": ("postgres",), "postgresql": ("postgres",), "mysql": ("mysql", "mariadb"), "mariadb": ("mariadb", "mysql"), "mongodb": ("mongo",), "redis": ("redis",), "rediss": ("redis",),
                 "amqp": ("rabbit",), "amqps": ("rabbit",)}
SQL_SCHEMES = frozenset(("postgres", "postgresql", "mysql", "mariadb"))
_PLAIN_VALUE = re.compile(r"[A-Za-z0-9_@%+=:,./-]*")


def _words(name: str) -> List[str]:
    return [word for word in name.upper().split("_") if word]


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return re.split(r"\s+#", value, 1)[0].strip()


def example_defaults(text: str) -> Dict[str, str]:
    """`NAME=value` lines of an `.env.example`: the first line of a name wins; a commented-out line is no line."""
    found: Dict[str, str] = {}
    for line in text.splitlines():
        match = _EXAMPLE_LINE.match(line)
        if match and not line.lstrip().startswith("#") and match.group(1) not in found:
            found[match.group(1)] = _unquote(match.group(2))
    return found


def _without_comment(line: str) -> str:
    """`line` up to its YAML comment: a `#` at the start of the line or after a blank, outside a single or double quoted value, starts it."""
    quote = ""
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char == "#" and (index == 0 or line[index - 1] in " \t"):
            return line[:index]
    return line


_BLOCK_OPENER = re.compile(r"(?:^|\s)[|>][-+0-9]{0,2}$")


def _opens_block_scalar(code: str) -> bool:
    """True when `code` (a line without its comment) ends in a YAML block scalar indicator: `|` or `>` with an optional `+`, `-` or digit, after a `:`, a `-`, an anchor or a tag, or alone. A `|` that ends a plain value (`echo a |`) is no indicator."""
    code = code.rstrip()
    match = _BLOCK_OPENER.search(code)
    if match is None:
        return False
    before = code[:match.start()].rstrip()
    return before == "" or before.endswith((":", "-")) or before.split()[-1][0] in "&!"


_LIST_ITEM_KEY = re.compile(r"[ \t]*-[ \t]+(?=[^\s#|>&!-][^:]*:[ \t])")


def _block_parent_indent(code: str, indent: int) -> int:
    """The indent of the line that owns a block scalar `code` opens: the column of the line's key, which for a list item opener (`- command: |`) is the column after the dash and its blanks, not the dash's own. The
    keys that follow that item at the key's depth are then siblings, not block text."""
    item = _LIST_ITEM_KEY.match(code)
    return len(item.group(0)) if item else indent


def _without_comments(text: str) -> str:
    """`text` with the comments of its lines removed, except inside a block scalar (`command: |`, `>-`, ...): a line that opens one starts a block that lasts while the next lines are blank or indented deeper than the
    opener, and those lines are kept whole, because a `#` there is part of the script, not a comment."""
    kept: List[str] = []
    opener_indent: Optional[int] = None
    for line in text.splitlines():
        indent = len(line) - len(line.lstrip(" \t"))
        if opener_indent is not None:
            if not line.strip() or indent > opener_indent:
                kept.append(line)
                continue
            opener_indent = None
        code = _without_comment(line)
        kept.append(code)
        if _opens_block_scalar(code):
            opener_indent = _block_parent_indent(code, indent)
    return "\n".join(kept)


def compose_names(text: str) -> Tuple[Dict[str, str], List[str]]:
    """`(defaults, names)` of a Compose file read as text: every `${NAME}`, `${NAME:-default}` and `$NAME` outside a `$$` escape and outside a comment (a whole-line one, or the part of a line after ` #`; a `#` inside a block scalar is no comment). A default that holds another reference is no default."""
    flat = _without_comments(text).replace("$$", "")
    defaults: Dict[str, str] = {}
    names: List[str] = []
    for match in _BRACED.finditer(flat):
        name = match.group(1)
        names.append(name)
        if match.group(2) in ("-", ":-") and match.group(3) and name not in defaults:
            defaults[name] = match.group(3)
    names += _BARE.findall(_BRACED.sub("", flat))
    return defaults, sorted(set(names))


def compose_services(text: str) -> List[Tuple[str, str]]:
    """`(name, image)` of each service of a Compose file, read line by line under the top-level `services:` key. A file it cannot read this way gives none."""
    found: List[List[str]] = []
    inside = False
    child: Optional[int] = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            inside = stripped.rstrip() == "services:"
            child = None
            continue
        if not inside:
            continue
        if child is None:
            child = indent
        if indent == child:
            match = re.match(r"([A-Za-z0-9_.-]+):\s*(?:#.*)?$", stripped)
            if match:
                found.append([match.group(1), ""])
        elif indent > child and found:
            image = re.match(r"image:\s*['\"]?([^\s'\"#]+)", stripped)
            if image and not found[-1][1]:
                found[-1][1] = image.group(1)
    return [(name, image) for name, image in found]


def kind_of(name: str, default: str) -> str:
    """`third_party`, `url`, `secret` or `plain`: what kind of value a variable takes (by its name; a default shaped like a URL makes it a URL)."""
    words = _words(name)
    upper = name.upper()
    if set(words) & VENDOR_WORDS or any(part in upper for part in VENDOR_PARTS):
        return "third_party"
    if "PUBLIC" not in words and (words[-1:] and words[-1] in URL_TAILS or "://" in default):
        return "url"
    numeric = bool(re.fullmatch(r"\d+[smhd]?|true|false|yes|no|on|off", default, re.I))
    if (set(words) & SECRET_WORDS or words[-1:] == ["KEY"] or any(stem in upper for stem in SECRET_STEMS)) and not numeric and not (words[-1:] and words[-1] in NUMERIC_TAILS) and "PUBLIC" not in words:
        return "secret"
    return "plain"


def secret_looking(name: str) -> bool:
    """Whether a variable name looks like it holds a secret: a sensitive stem of the guard's masking table or one of `SECRET_STEMS`, anywhere in the name (a number's name such as `AUTH_TTL` is no exception here)."""
    return SENSITIVE_NAME_RE.search(name) is not None or any(stem in name.upper() for stem in SECRET_STEMS)


def pick_service(services: Sequence[Tuple[str, str]], name: str, scheme: str) -> Optional[str]:
    """The service of the sandbox's network that a variable or a URL scheme points at: the first token (a word of the variable's name, the scheme's database names, `db`) that a service's name, then its image, holds."""
    tokens = [w.lower() for w in _words(name) if w.lower() not in GENERIC_WORDS]
    tokens += list(SCHEME_TOKENS.get(scheme, ()))
    if scheme in SQL_SCHEMES:
        tokens += ["db", "database"]
    for token in tokens:
        for index in (0, 1):
            for service in services:
                if token in service[index].lower():
                    return service[0]
    return None


def new_secret() -> str:
    """A fresh `secrets.token_urlsafe(32)` that does not happen to look like a live credential."""
    for _ in range(50):
        value = secrets.token_urlsafe(32)
        if not secrets_scrub.production_shaped(value):
            return value
    raise RuntimeError("could not generate a secret")


ALPHABETS = {"hex": "0123456789abcdef", "base32": "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", "base62": "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789",
             "urlsafe": "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_", "digits": "0123456789"}
SHAPE_MIN, SHAPE_MAX, SHAPE_REDRAWS = 6, 256, 20
_PREFIX_RE = re.compile(r"[A-Za-z0-9_-]{0,16}")


def shape_value(name: str, spec: str) -> str:
    """A random value of `ALPHABET:LENGTH[:PREFIX]` (see the module text); a draw that looks like a live credential is drawn again, 20 times at most. `Stop(2)` on a bad spec or when no draw passes."""
    parts = spec.split(":")
    if len(parts) not in (2, 3) or parts[0] not in ALPHABETS or re.fullmatch(r"[0-9]{1,4}", parts[1]) is None:
        raise Stop(2, "--shape %s takes ALPHABET:LENGTH[:PREFIX] with ALPHABET one of %s" % (name, ", ".join(sorted(ALPHABETS))))
    length = int(parts[1])
    prefix = parts[2] if len(parts) == 3 else ""
    if not SHAPE_MIN <= length <= SHAPE_MAX or _PREFIX_RE.fullmatch(prefix) is None:
        raise Stop(2, "--shape %s: LENGTH is %d to %d, PREFIX is up to 16 of A-Za-z0-9_-" % (name, SHAPE_MIN, SHAPE_MAX))
    alphabet = ALPHABETS[parts[0]]
    for _ in range(SHAPE_REDRAWS):
        value = prefix + "".join(secrets.choice(alphabet) for _ in range(length))
        if not secrets_scrub.production_shaped(value):
            return value
    raise Stop(2, "--shape %s: every draw has the shape of a live credential; choose another alphabet, length or prefix" % name)


def _url_value(name: str, default: str, services: Sequence[Tuple[str, str]], generated: Mapping[str, str]) -> str:
    """The local form of a URL or host default: a loopback host becomes the service's name, and a password in it the generated one of that service."""
    if not default:
        return ""
    if "://" not in default:
        host = default
        if host.lower() in LOCAL_HOSTS:
            service = pick_service(services, name, "")
            return service or default
        return default
    parts = urlsplit(default)
    host = parts.hostname or ""
    if ":" in host:
        return default                                       # an IPv6 literal is left as it is
    scheme = parts.scheme.lower()
    service = pick_service(services, name, scheme) if host.lower() in LOCAL_HOSTS else None
    shown_host = service or host
    user = parts.username
    password = parts.password
    if password is not None:
        wanted = [service.upper().replace("-", "_")] if service else []
        wanted += [t.upper() for t in SCHEME_TOKENS.get(scheme, (scheme,))]
        candidates = [stem + tail for stem in wanted for tail in ("_PASSWORD", "_PASS", "_ROOT_PASSWORD")]
        if scheme in SQL_SCHEMES:
            candidates += ["DB_PASSWORD", "DATABASE_PASSWORD"]
        password = next((generated[c] for c in candidates if c in generated), None) or new_secret()
    netloc = ""
    if user is not None:
        netloc += quote(user, safe="") + ((":" + quote(password, safe="")) if password is not None else "") + "@"
    elif password is not None:
        netloc += ":" + quote(password, safe="") + "@"
    netloc += shown_host + ((":%d" % parts.port) if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _format_value(name: str, value: str) -> str:
    if "\n" in value or "\r" in value or "\0" in value:
        raise Stop(2, "the value of %s holds a line break" % name)
    if _PLAIN_VALUE.fullmatch(value):
        return value
    if "'" in value:
        raise Stop(2, "the value of %s holds a quote that an env file cannot carry" % name)
    return "'%s'" % value


def _read_example(root: Path, compose: Path) -> Dict[str, str]:
    """The defaults of `.env.example` or `.env.sample`, next to the Compose file and in the project root: those four names and no other file."""
    found: Dict[str, str] = {}
    seen: Set[Path] = set()
    for folder in (compose.parent, root):
        for name in (".env.example", ".env.sample"):
            path = folder / name
            if path in seen:
                continue
            seen.add(path)
            try:
                text = importkit.read_plain(path, MAX_EXAMPLE_BYTES, base=root).decode("utf-8", "replace")
            except importkit.Skip:
                continue
            for key, value in example_defaults(text).items():
                found.setdefault(key, value)
    return found


def _open_below(parent_fd: int, name: str, label: str, create: bool) -> int:
    """A folder `name` of the folder `parent_fd`, opened without following a link; made (mode 0700) when it is missing and `create` is set. A link, a file or any other thing there is `Stop(5)`."""
    try:
        return os.open(name, O_DIR, dir_fd=parent_fd)
    except FileNotFoundError:
        if not create:
            raise
    except OSError:
        raise Stop(5, "%s is a link or not a folder; it must be a real folder" % label) from None
    try:
        os.mkdir(name, 0o700, dir_fd=parent_fd)
        return os.open(name, O_DIR, dir_fd=parent_fd)
    except OSError:
        raise Stop(5, "%s cannot be made as a real folder" % label) from None


def _env_folder(root: Path) -> int:
    """A descriptor of `<root>/.deep-qa/env`, every step opened without following a link (the root itself is the folder the caller resolved)."""
    try:
        state_link = os.lstat(str(paths.state_dir(root)))
    except FileNotFoundError:
        raise Stop(2, "the project has no .deep-qa/ yet: make it first (`state.py init`, or the scope draft); its .gitignore is what keeps pilot.env out of git") from None
    if not stat.S_ISDIR(state_link.st_mode):
        raise Stop(5, ".deep-qa is a link or not a folder; it must be a real folder")
    fds: List[int] = []
    try:
        fds.append(os.open(str(root), O_DIR & ~getattr(os, "O_NOFOLLOW", 0)))
        fds.append(_open_below(fds[-1], paths.STATE_DIR, ".deep-qa", False))
        fds.append(_open_below(fds[-1], ENV_FOLDER, ".deep-qa/env", True))
        os.fchmod(fds[-1], 0o700)
        keep = fds.pop()
        return keep
    finally:
        for fd in fds:
            os.close(fd)


def _write_private(folder_fd: int, name: str, text: str, force: bool) -> None:
    """The file `name` in the folder `folder_fd`, mode 0600, never partial: the text is written to a new file under a temporary name (`O_EXCL`, no link followed) and only a whole file is published under `name`. Without `force`
    it is published by a hard link, so a name that exists (a link included) is refused and stays untouched; with `force` an existing plain file of that name is replaced by a rename; a link or any other thing standing
    there is `Stop(5)` and its target is never opened. The temporary file is removed on every path, so a failed write leaves neither `name` nor a `.name.*.tmp`."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    if force:
        try:
            existing = os.stat(name, dir_fd=folder_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing is not None and not stat.S_ISREG(existing.st_mode):
            raise Stop(5, ".deep-qa/env/%s is a link or not a plain file; remove it by hand (nothing was written)" % name)
    temp = ".%s.%s.tmp" % (name, secrets.token_hex(6))
    fd = os.open(temp, flags, 0o600, dir_fd=folder_fd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(text)
        if force:
            os.replace(temp, name, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
        else:
            try:
                os.link(temp, name, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
            except FileExistsError:
                raise Stop(4, "refused: .deep-qa/env/%s exists; use --force to replace it" % name) from None
            os.unlink(temp, dir_fd=folder_fd)
    except BaseException:
        try:
            os.unlink(temp, dir_fd=folder_fd)
        except OSError:
            pass
        raise


def cmd_env(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    real_root = Path(os.path.realpath(str(root)))
    given = Path(os.path.abspath(args.compose))
    compose = Path(os.path.realpath(str(given.parent))) / given.name
    try:
        compose.relative_to(real_root)
    except ValueError:
        raise Stop(2, "--compose must be a file inside the project") from None
    if compose.name.lower().startswith(".env") or compose.suffix.lower() not in (".yml", ".yaml"):
        raise Stop(2, "--compose must be a Compose file (.yml or .yaml), never an .env file")
    compose_text = _read(compose, MAX_COMPOSE_BYTES, "the Compose file", base=real_root).decode("utf-8", "replace")
    example = _read_example(real_root, compose)
    compose_defaults, compose_wanted = compose_names(compose_text)
    services = compose_services(compose_text)
    chosen: Dict[str, str] = {}
    explicit_generate: List[str] = []
    shapes: Dict[str, str] = {}
    for name in args.generate or []:
        if NAME_RE.fullmatch(name) is None:
            raise Stop(2, "--generate takes a variable name")
        explicit_generate.append(name)
    for item in args.shape or []:
        name, sep, spec = item.partition("=")
        if not sep or NAME_RE.fullmatch(name) is None:
            raise Stop(2, "--shape takes NAME=ALPHABET:LENGTH[:PREFIX]")
        if name in shapes:
            raise Stop(2, "%s is named by more than one of --set, --generate and --shape (or twice by one)" % name)
        shapes[name] = spec
    shaped_values = {name: shape_value(name, spec) for name, spec in shapes.items()}
    empty_names: List[str] = []
    for name in args.empty or []:
        if NAME_RE.fullmatch(name) is None:
            raise Stop(2, "--empty takes a variable name")
        empty_names.append(name)
    from_env: List[str] = []
    for name in args.from_env or []:
        if NAME_RE.fullmatch(name) is None:
            raise Stop(2, "--from-env takes a variable name")
        if name not in from_env:
            from_env.append(name)
    for item in args.set or []:
        name, sep, value = item.partition("=")
        if not sep or NAME_RE.fullmatch(name) is None:
            raise Stop(2, "--set takes NAME=VALUE")
        if name in chosen:
            raise Stop(2, "%s is named by more than one of --set, --generate and --shape (or twice by one)" % name)
        chosen[name] = value
    given_twice = sorted({name for name in set(chosen) | set(shaped_values) | set(explicit_generate) | set(empty_names)
                          if (name in chosen) + (name in shaped_values) + explicit_generate.count(name) + empty_names.count(name) > 1})
    if given_twice:                                                    # exit 2 in every combination, before the sensitive-name refusal of `--set` (4)
        raise Stop(2, "%s is named by more than one of --set, --generate, --shape and --empty (or twice by one)" % ", ".join(given_twice))
    for name in chosen:
        if SENSITIVE_NAME_RE.search(name):
            raise Stop(4, "refused: %s holds a sensitive stem (token, secret, passw, key, auth, cookie, session); --set is for switches only" % name)
    explicit = set(chosen) | set(shaped_values) | set(explicit_generate) | set(empty_names)
    wanted = sorted(set(compose_wanted) | explicit)
    if not wanted:
        raise Stop(2, "the Compose file names no variable and no option gives one")
    skipped = [name for name in wanted if envfile.refused(name)]        # a name that changes how a command runs: the Compose file is the repository's text, and the lease's shell and tools would honour it
    names = [name for name in wanted if name not in skipped]
    if skipped:
        cmdkit.warn("%d name(s) change how a command runs (a proxy, a trust store, a loader, a package tool, Compose itself) and are not written: %s" % (len(skipped), ", ".join(skipped)))
    if not names:
        raise Stop(2, "every name that the Compose file reads or an option gives is one that changes how a command runs (%s): nothing is written" % ", ".join(skipped))
    overridden = set(explicit_generate) | set(shaped_values) | set(empty_names)      # a name an option generates or empties takes nothing from the example, the Compose default or the environment: none of those is looked at
    refused = sorted({name for name in names if name not in overridden
                      and any(secrets_scrub.production_shaped(v) for v in ((chosen[name],) if name in chosen else (example.get(name), compose_defaults.get(name))))})
    values: Dict[str, str] = {}
    groups: Dict[str, List[str]] = {"generated": [], "generated_explicit": [], "shaped": [], "third_party_empty": [], "urls": [], "defaults": [], "set": [], "from_environment": [], "empty": [], "empty_explicit": []}
    plain_taken: Dict[str, str] = {}
    for name in from_env:                                              # the controller's environment is read for these names only: the repository's Compose file picks no variable of the operator's shell
        if name in skipped:
            raise Stop(4, "refused: --from-env %s names a variable that changes how a command runs" % name)
        if name not in names:
            raise Stop(2, "--from-env %s names no variable that the Compose file reads or an option gives" % name)
        if name in overridden or name in chosen:
            raise Stop(2, "%s is named by --from-env and by another option" % name)
        if name in HOST_NAMES or secret_looking(name):
            raise Stop(4, "refused: --from-env %s names a variable whose name looks like a secret or a setting of the machine; give it with an option or leave it to the generated value" % name)
        if kind_of(name, example.get(name) or compose_defaults.get(name) or "") != "plain":
            raise Stop(4, "refused: --from-env %s names a secret, a third party's key or a URL, which are generated or left empty, never taken from the environment" % name)
        if not isinstance(environ.get(name), str) or not environ[name]:
            raise Stop(2, "--from-env %s names a variable that is not set (or empty) in this command's environment" % name)
        plain_taken[name] = environ[name]
    refused = sorted(set(refused) | {name for name, value in plain_taken.items() if secrets_scrub.production_shaped(value)})
    if refused:
        raise Stop(4, "refused: the value of %s has the shape of a live credential; nothing was written (remove it from the example, the command or the environment)" % ", ".join(refused))
    kinds = {name: kind_of(name, example.get(name) or compose_defaults.get(name) or "") for name in names}
    for name in names:                                                 # the secrets first: a URL reuses a service's password
        if name in explicit_generate:
            values[name] = new_secret()
            groups["generated_explicit"].append(name)
        elif name in shaped_values:
            values[name] = shaped_values[name]
            groups["shaped"].append(name)
        elif name not in chosen and name not in empty_names and kinds[name] == "secret":
            values[name] = new_secret()
            groups["generated"].append(name)
    for name in names:
        default = example.get(name) or compose_defaults.get(name) or ""
        if name in explicit_generate or name in shaped_values:
            continue
        if name in empty_names:
            values[name] = ""
            groups["empty_explicit"].append(name)
        elif name in chosen:
            values[name] = chosen[name]
            groups["set"].append(name)
        elif kinds[name] == "secret":
            continue
        elif kinds[name] == "third_party":
            values[name] = ""
            groups["third_party_empty"].append(name)
        elif kinds[name] == "url":
            values[name] = _url_value(name, default, services, values)
            groups["urls" if values[name] else "empty"].append(name)
        elif name in plain_taken:
            values[name] = plain_taken[name]
            groups["from_environment"].append(name)
        else:
            values[name] = default
            groups["defaults" if default else "empty"].append(name)
    if any(secrets_scrub.production_shaped(value) for value in values.values()):          # what is written is checked too, whatever the path it took
        raise Stop(4, "refused: a value has the shape of a live credential; nothing was written")
    lines = ["# local values of a pilot's stack, written by pilot_env.py; never committed;",
             "# it goes to a lease only through `remote.py secrets --env-file`, and locally to `sandbox.py up --env-file`"]
    lines += ["%s=%s" % (name, _format_value(name, values[name])) for name in sorted(values)]
    folder_fd = _env_folder(root)
    try:
        _write_private(folder_fd, ENV_FILE, "\n".join(lines) + "\n", args.force)
    finally:
        os.close(folder_fd)
    unread = sorted(name for name in example if name not in values)                                 # in the example, neither read by Compose nor given: not written
    report: Dict[str, object] = {"schema": SCHEMA_ENV, "file": ".deep-qa/%s/%s" % (ENV_FOLDER, ENV_FILE), **{key: sorted(found) for key, found in groups.items()}}
    report["refused_names"] = sorted(skipped)
    report["example_unread"] = unread[:MAX_UNREAD_SHOWN]
    if len(unread) > MAX_UNREAD_SHOWN:
        report["example_unread_total"] = len(unread)
    if unread:
        cmdkit.warn("%d name(s) of the example are not in the Compose file and were not written: %s%s"
                    % (len(unread), ", ".join(unread[:MAX_UNREAD_SHOWN]), ", ..." if len(unread) > MAX_UNREAD_SHOWN else ""))
    _emit(report)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pilot_env.py", allow_abbrev=False,
        description="Write the local values of a pilot's stack to .deep-qa/env/pilot.env (mode 0600, names only on screen). It never reads the project's own .env files, writes nowhere else "
                    "and follows no link. The Compose file is read as text only: include, extends and env_file are not followed.")
    parser.add_argument("--root", help="the pilot project (default: the current directory)")
    parser.add_argument("--compose", required=True, metavar="FILE", help="the project's Compose file (inside the project), read as text")
    parser.add_argument("--set", action="append", metavar="NAME=VALUE", help="switches only: a value for one dev switch such as SEND_UPDATES=false (repeatable); a name with a sensitive stem "
                                                                            "(token, secret, passw, key, auth, cookie, session) and a value shaped like a live credential are refused")
    parser.add_argument("--generate", action="append", metavar="NAME", help="give NAME a fresh random secret whatever its name looks like (repeatable; allowed for sensitive names)")
    parser.add_argument("--shape", action="append", metavar="NAME=ALPHABET:LENGTH[:PREFIX]",
                        help="give NAME a random value of that shape (repeatable; ALPHABET hex, base32, base62, urlsafe or digits; LENGTH 6 to 256; PREFIX up to 16 of A-Za-z0-9_-); allowed for sensitive names")
    parser.add_argument("--empty", action="append", metavar="NAME", help="write NAME with an empty value whatever its name looks like (repeatable; allowed for sensitive names): the way to leave a vendor's value out")
    parser.add_argument("--from-env", action="append", metavar="NAME", help="take the value of NAME from this command's environment (repeatable): the only way an environment value gets in. NAME must be a variable that the Compose "
                                                                          "file reads and a plain one: never a name that looks like a secret or changes how a command runs")
    parser.add_argument("--force", action="store_true", help="replace an existing pilot.env (only that file, only there)")
    parser.set_defaults(func=cmd_env)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    with secrets_scrub.unset_note(False):             # a role's variable is set on the lease only: here the note that it is not would be noise that hides the real warnings
        return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
