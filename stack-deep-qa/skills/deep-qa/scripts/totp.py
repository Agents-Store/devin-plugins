"""One-time codes (RFC 6238) for a test account that has a second factor.

`code --secret-env NAME` reads the base32 secret from the environment variable NAME and prints the current
code. The secret never appears in any output: an unreadable secret exits 2 with a message that names only
the variable. Standard library only. Exit codes: 0 ok, 2 usage or an unreadable secret.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import base64
import binascii
import hashlib
import hmac
import os
import re
import struct
import time
from typing import Optional, Sequence

ALGORITHMS = {"SHA1": hashlib.sha1, "SHA256": hashlib.sha256, "SHA512": hashlib.sha512}
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", re.ASCII)


def _secret_bytes(secret_b32: str) -> bytes:
    text = "".join(str(secret_b32).split()).upper().rstrip("=")
    if not text:
        raise ValueError("empty secret")
    text += "=" * (-len(text) % 8)
    try:
        return base64.b32decode(text)
    except (binascii.Error, ValueError):
        raise ValueError("the secret is not base32") from None


def code(secret_b32: str, at: float, *, digits: int = 6, period: int = 30, algorithm: str = "SHA1") -> str:
    """The code valid at Unix time `at`: HMAC over the big-endian counter `int(at) // period`, dynamic truncation."""
    if algorithm not in ALGORITHMS:
        raise ValueError("algorithm is one of %s" % ", ".join(sorted(ALGORITHMS)))
    if not 6 <= digits <= 10:
        raise ValueError("digits is between 6 and 10")
    if period < 1:
        raise ValueError("period is at least 1 second")
    key = _secret_bytes(secret_b32)
    digest = hmac.new(key, struct.pack(">Q", int(at) // period), ALGORITHMS[algorithm]).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10 ** digits)).zfill(digits)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="totp.py", description="One-time codes for a test account.")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("code", help="print the current code; the secret is read from an environment variable")
    p.add_argument("--secret-env", required=True, metavar="NAME", help="name of the variable holding the base32 secret")
    p.add_argument("--digits", type=int, default=6)
    p.add_argument("--period", type=int, default=30, metavar="S")
    p.add_argument("--algorithm", choices=sorted(ALGORITHMS), default="SHA1")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    name = args.secret_env
    if not _ENV_NAME_RE.fullmatch(name):
        sys.stderr.write("totp: --secret-env is an environment variable name\n")
        return 2
    secret = os.environ.get(name)
    if not secret:
        sys.stderr.write("totp: the variable %s is not set\n" % name)
        return 2
    try:
        sys.stdout.write(code(secret, time.time(), digits=args.digits, period=args.period,
                              algorithm=args.algorithm) + "\n")
    except ValueError as exc:
        reason = "the secret in %s is not valid base32" % name if "secret" in str(exc) else str(exc)
        sys.stderr.write("totp: %s\n" % reason)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
