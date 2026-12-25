"""The `NAME=value` file form that `pilot_env.py` writes, `remote.py secrets --env-file` sends and `sandbox.py up --env-file` reads: one parser, one list of names that never travel.

    parse(text)             {name: value} of the text of such a file
    refused(name)           True for a name that changes how a command runs (`REFUSED_NAMES`, `REFUSED_NAME_PREFIXES`, `REFUSED_NAME_SUFFIXES`)
    shell_case_patterns()   the same list as the patterns of a shell `case` arm
    read_private(path)      the values of a private file (a link at the last component, a file of another user, a group or other permission bit, a big file are refused)

The form: a line is `NAME=value`, the value being the text after the first `=` or, when it starts and ends with one single quote and holds none between, the text between them (`pilot_env.py`
writes those). A blank line and a line that starts with `#` are skipped. The file on a lease (`secrets.env`, written by `remote.py secrets` with `shlex.quote`) is the same form: a value with no
character that needs a quote stands bare, any other is one pair of single quotes. A value that holds a single quote itself comes out of `shlex.quote` as `'a'"'"'b'`, which this form cannot
carry: `strict_quotes=True` (what `sandbox.py` asks for, because it hands the value to a process as it reads it) refuses a value that still holds a quote after the pair is taken off.

Every message names a line number or a variable, never a line's text and never a value. Standard library only.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import os
import re
import stat
from typing import Dict

MAX_BYTES = 256 * 1024
MAX_NAMES = 500
NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}", re.ASCII)

# A secret is sourced with `set -a` into the one command that asks for it, so a name that changes how that command runs is a way to run something else: the loader, an interpreter's switches, a proxy or a
# trust store (the plugin's own scripts and the tools they start read them), a package tool's configuration, the resolver's files. One list for every reader of an env file: `pilot_env.py` (it writes none
# of these), `remote.py secrets` and `exec --with-secrets` (they send and export none), and `sandbox.py up --env-file` (it sets none). Compared in upper case, so `https_proxy` and `npm_config_registry`
# are named too. The locale (`LANG`, `LC_*`) and `TZ` are not on it.
REFUSED_NAME_PREFIXES = ("SCW_",                # the machine renter's credentials never go to a machine it rented
                         "LD_", "DYLD_",        # the dynamic loader
                         "PYTHON",              # the interpreters' own switches (PYTHONPATH, PYTHONSTARTUP, ...)
                         "GIT_", "DOCKER_", "SSH_",
                         "DEEP_QA_",            # this plugin's own settings
                         "BASH_FUNC_",          # exported shell functions
                         "SSL_",                # the trust store and TLS settings (SSL_CERT_FILE, SSL_CERT_DIR)
                         "NPM_CONFIG_", "PIP_", # the package tools' own configuration (script shell, index URL), compared in upper case: `npm_config_*` is named too
                         "XDG_", "MALLOC_",     # the configuration folders, the allocator's tuning
                         "COMPOSE_", "BUILDKIT_", "BUILDX_")     # what Compose and BuildKit read themselves (`COMPOSE_FILE` would name a Compose file nothing has judged)
REFUSED_NAME_SUFFIXES = ("_PROXY",              # HTTP_PROXY, https_proxy, ALL_PROXY, NO_PROXY: what `urllib` and every client of the machine would route through
                         "_CA_BUNDLE")          # REQUESTS_CA_BUNDLE, CURL_CA_BUNDLE, AWS_CA_BUNDLE: a trust store of their own
REFUSED_NAMES = frozenset(("PATH", "HOME", "SHELL", "IFS", "ENV", "BASH_ENV", "PS4", "PROMPT_COMMAND", "SHELLOPTS", "BASHOPTS", "CDPATH", "GLOBIGNORE", "TMPDIR",
                           "NODE_OPTIONS", "NODE_PATH", "NODE_EXTRA_CA_CERTS", "PERL5LIB", "PERL5OPT", "RUBYOPT", "RUBYLIB", "JAVA_TOOL_OPTIONS", "_JAVA_OPTIONS",
                           "HOSTALIASES", "LOCALDOMAIN", "RES_OPTIONS",     # the resolver's own files and options
                           "GCONV_PATH", "NLSPATH"))                        # the C library's loadable modules and message catalogues


class EnvFileError(ValueError):
    """The text or the file is not one this form accepts; the message names a line or a variable, never a value."""


def refused(name: str) -> bool:
    """Whether a variable name is one that never travels in an env file: a name of `REFUSED_NAMES`, one that starts with a `REFUSED_NAME_PREFIXES` entry or ends with a `REFUSED_NAME_SUFFIXES` entry
    (upper case compared)."""
    upper = name.upper()
    return upper in REFUSED_NAMES or upper.startswith(REFUSED_NAME_PREFIXES) or upper.endswith(REFUSED_NAME_SUFFIXES)


def shell_case_patterns() -> str:
    """The list of `refused` as the patterns of a POSIX shell `case` arm (`A|B*|*_C`), for a name already written in upper case: `exec --with-secrets` filters the lease's `secrets.env` with it, so a file that an
    older version wrote exports no name that this list refuses. Every entry is made of letters, digits and `_`, plus the one `*`: nothing in it needs a quote."""
    return "|".join(sorted(REFUSED_NAMES) + [prefix + "*" for prefix in REFUSED_NAME_PREFIXES] + ["*" + suffix for suffix in REFUSED_NAME_SUFFIXES])


def parse(text: str, *, strict_quotes: bool = False, max_names: int = MAX_NAMES) -> Dict[str, str]:
    """The `NAME=value` pairs of `text`, in file order. EnvFileError for a line that is no assignment, a name twice, more than `max_names` names or none at all; `strict_quotes` also for a value that holds a
    single quote after the one pair of quotes is taken off."""
    values: Dict[str, str] = {}
    for number, line in enumerate(text.split("\n"), 1):
        line = line.rstrip("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, sep, value = line.partition("=")
        if not sep or NAME_RE.fullmatch(name) is None:
            raise EnvFileError("line %d is not NAME=value" % number)
        if len(value) >= 2 and value[0] == value[-1] == "'" and "'" not in value[1:-1]:
            value = value[1:-1]
        if strict_quotes and "'" in value:
            raise EnvFileError("line %d holds a quote that this file form cannot carry" % number)
        if name in values:
            raise EnvFileError("names %s twice" % name)
        if len(values) >= max_names:
            raise EnvFileError("names more than %d variables" % max_names)
        values[name] = value
    if not values:
        raise EnvFileError("names no variable")
    return values


def line_for(name: str, value: str) -> str:
    """The `NAME=value` line (no newline) that `parse(..., strict_quotes=True)` reads back to exactly `value`: the value shell-quoted when it needs it. EnvFileError (naming the variable, never the value)
    for a value the strict form cannot hold: one with a single quote, a line break or a NUL. `remote.py secrets` writes its file with this, so `sandbox.py up --env-file` never refuses what it wrote."""
    import shlex
    line = "%s=%s" % (name, shlex.quote(value))
    try:
        held = parse(line, strict_quotes=True)
    except EnvFileError:
        held = None
    if held != {name: value} or "\n" in value or "\r" in value or "\0" in value:
        raise EnvFileError("the value of %s holds a single quote, a line break or a NUL character that the env file form cannot carry" % name)
    return line


def read_private(path: str, *, max_bytes: int = MAX_BYTES, max_names: int = MAX_NAMES) -> Dict[str, str]:
    """The values of the file at `path` (an absolute or a relative path), which must be a regular file opened without following a link at its last component, owned by the current user, with no
    group or other permission bit, of at most `max_bytes` bytes and UTF-8 text. EnvFileError (naming the reason, never a value) otherwise; the parse is `parse(..., strict_quotes=True)`."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        raise EnvFileError("cannot be opened as a plain file (it is missing, unreadable or a link)") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise EnvFileError("is not a regular file")
        if info.st_uid != os.geteuid():
            raise EnvFileError("is not owned by the current user")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise EnvFileError("has group or other permission bits: chmod 600 it")
        if info.st_size > max_bytes:
            raise EnvFileError("is larger than %d bytes" % max_bytes)
        data = b""
        while len(data) <= max_bytes:
            block = os.read(fd, min(65536, max_bytes + 1 - len(data)))
            if not block:
                break
            data += block
    except OSError:
        raise EnvFileError("cannot be read") from None
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise EnvFileError("is larger than %d bytes" % max_bytes)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise EnvFileError("is not UTF-8 text") from None
    return parse(text, strict_quotes=True, max_names=max_names)
