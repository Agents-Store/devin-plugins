"""The test patch of `build_app.py build-android-debug --cleartext-sandbox`: a network security config that allows cleartext HTTP to loopback hosts and to nothing else.

Android 9 (API 28) and later refuse cleartext HTTP unless the app's network security config allows it. The sandbox of a run listens on a loopback address, which the app reaches over `adb reverse`
as plain HTTP, so a build that is to talk to it needs one exception. This module makes it in the scratch copy that the build was extracted into, never in the owner's tree:

- `res/xml/deepqa_network_security_config.xml` holds one `domain-config` with `cleartextTrafficPermitted="true"` and one `domain` (`includeSubdomains="false"`) per loopback host (an IPv4 address of
  127.0.0.0/8, `::1` or `localhost`). No `base-config`: every other host keeps the platform default of the app's target API level.
- the application element of the manifest gets `android:networkSecurityConfig="@xml/deepqa_network_security_config"`. It is added as text right after `<application`, so the prefix the manifest
  uses for the Android namespace, its comments, its other namespaces and every other attribute stay byte for byte as they were. The result is read again with `xmlsafe` before anything is written.

It refuses (`PatchRefused`, a ValueError; the caller exits 4) and writes nothing when: the manifest has a `networkSecurityConfig` already (named; there is no merge), the config file exists, the manifest has no
application element or not exactly one, a host is not loopback, no host is loopback ("nothing to allow"), the manifest is missing, larger than `LIMIT`, not UTF-8, not XML (`xmlsafe` also refuses a
document type declaration), or a path on the way is a link. An explicit `android:usesCleartextTraffic="false"` stays as it is: on API 24 and later the config overrides it.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import ipaddress
import os
import re
import stat
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple
from xml.sax.saxutils import escape

_HERE = Path(__file__).resolve().parent
_DEEP = _HERE.parents[1] / "deep-qa" / "scripts"
if str(_DEEP) not in sys.path:
    sys.path.insert(0, str(_DEEP))

import xmlsafe  # noqa: E402

MANIFEST = "AndroidManifest.xml"
CONFIG_REL = "res/xml/deepqa_network_security_config.xml"
CONFIG_NAME = "deepqa_network_security_config"
LIMIT = 1024 * 1024                                       # a manifest of an app is a few kilobytes; one of a megabyte is not one to patch
ANDROID_NS = "http://schemas.android.com/apk/res/android"
MAX_DEPTH, MAX_ELEMENTS = 64, 20000
_PREFIX = re.compile(r"""xmlns:([A-Za-z_][A-Za-z0-9_.-]*)\s*=\s*(["'])%s\2""" % re.escape(ANDROID_NS))


class PatchRefused(ValueError):
    """The manifest is not patched: the message says why, and nothing was written."""


def is_loopback_host(host: str) -> bool:
    """`localhost`, an IPv4 address of 127.0.0.0/8 or `::1`, spelled exactly so. Nothing else is loopback here: an IPv4-mapped IPv6 address, a name that only starts with one of these, a host
    with a space or a newline."""
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip == ipaddress.IPv6Address("::1") if ip.version == 6 else ip.is_loopback


def check_hosts(hosts: Sequence[str]) -> List[str]:
    """The hosts without repeats, first seen first. PatchRefused when none is loopback ("nothing to allow") or when one is not (only loopback hosts may be allowed)."""
    unique = list(dict.fromkeys(hosts))
    if not any(is_loopback_host(h) for h in unique):
        raise PatchRefused("nothing to allow: no backend of the scope is a loopback address (127.0.0.1, ::1 or localhost)")
    other = [h for h in unique if not is_loopback_host(h)]
    if other:
        raise PatchRefused("only loopback hosts may be allowed; this is not one: %s" % ", ".join(repr(h)[:80] for h in other))
    return unique


def config_xml(hosts: Sequence[str]) -> str:
    """The text of `res/xml/deepqa_network_security_config.xml` for these loopback hosts."""
    unique = check_hosts(hosts)
    rows = "".join('        <domain includeSubdomains="false">%s</domain>\n' % escape(h) for h in unique)
    return ('<?xml version="1.0" encoding="utf-8"?>\n'
            "<!-- Added by deep-qa to the scratch copy of this app: a test build patch that allows cleartext HTTP to loopback hosts. It is not part of the app's own source. -->\n"
            "<network-security-config>\n"
            '    <domain-config cleartextTrafficPermitted="true">\n%s'
            "    </domain-config>\n"
            "</network-security-config>\n" % rows)


def _application_tag(text: str) -> Tuple[int, int]:
    """`(start, end)` of the start tag of the application element that is a child of the root, found by reading the text as a parser does: comments, CDATA sections and instructions are skipped
    whole, attribute values are read to their closing quote (a `>` inside one is text). The document was parsed already, so it is well formed."""
    at, end, depth = 0, len(text), 0
    while at < end:
        found = text.find("<", at)
        if found < 0:
            break
        for opening, closing in (("<!--", "-->"), ("<![CDATA[", "]]>"), ("<?", "?>")):
            if text.startswith(opening, found):
                at = text.find(closing, found + len(opening)) + len(closing)
                break
        else:
            if text.startswith("</", found):
                depth -= 1
                at = text.find(">", found) + 1
                continue
            name = re.compile(r"<([^\s/>]+)").match(text, found)
            scan, quote = found + 1, ""
            while scan < end:
                c = text[scan]
                if quote:
                    if c == quote:
                        quote = ""
                elif c in "\"'":
                    quote = c
                elif c == ">":
                    break
                scan += 1
            selfclosing = text[scan - 1] == "/"
            if name is not None and name.group(1) == "application" and depth == 1:
                return found, scan + 1
            if not selfclosing:
                depth += 1
            at = scan + 1
    raise PatchRefused("the manifest has no application element to patch")


def patch_text(text: str, hosts: Optional[Sequence[str]] = None) -> str:
    """The manifest text with `android:networkSecurityConfig` added to its application element, and nothing else changed. PatchRefused for a manifest that is no Android manifest, has no application
    element or more than one, or has a `networkSecurityConfig` already. `hosts` is not read here (`apply` and `config_xml` check them)."""
    try:
        root = xmlsafe.parse(text, max_depth=MAX_DEPTH, max_elements=MAX_ELEMENTS)
    except xmlsafe.XmlRefused as exc:
        raise PatchRefused("the manifest is not read: %s" % exc) from None
    if xmlsafe.local(root.tag) != "manifest" or "}" in root.tag:
        raise PatchRefused("the file is no Android manifest (its root element is not manifest)")
    applications = [c for c in root if c.tag == "application"]
    if not applications:
        raise PatchRefused("the manifest has no application element to patch")
    if len(applications) > 1:
        raise PatchRefused("the manifest has more than one application element")
    existing = applications[0].attrib.get("{%s}networkSecurityConfig" % ANDROID_NS)
    if existing is not None:
        raise PatchRefused("the manifest already has android:networkSecurityConfig=%r: this tool does not merge into an existing network security config" % existing[:120])
    start, close = _application_tag(text)
    found = _PREFIX.search(text[:close])
    if found is None:
        raise PatchRefused("the manifest does not declare the android namespace (xmlns:NAME=\"%s\") on its root or application element" % ANDROID_NS)
    attribute = ' %s:networkSecurityConfig="@xml/%s"' % (found.group(1), CONFIG_NAME)
    at = start + len("<application")
    patched = text[:at] + attribute + text[at:]
    try:                                                                  # what is about to be written is read once more: the one new attribute, the same elements
        again = xmlsafe.parse(patched, max_depth=MAX_DEPTH, max_elements=MAX_ELEMENTS)
    except xmlsafe.XmlRefused:
        raise PatchRefused("the patched manifest could not be read again: it was not written") from None
    new = [c for c in again if c.tag == "application"][0].attrib
    if new.get("{%s}networkSecurityConfig" % ANDROID_NS) != "@xml/" + CONFIG_NAME or len(new) != len(applications[0].attrib) + 1 or len(list(again.iter())) != len(list(root.iter())):
        raise PatchRefused("the patched manifest is not the manifest plus one attribute: it was not written")
    return patched


def _lstat(path: Path) -> Optional[os.stat_result]:
    try:
        return os.lstat(str(path))
    except FileNotFoundError:
        return None


def _plain_folder(path: Path) -> bool:
    """True for a folder, False when it is missing; PatchRefused for a link or anything that is not a folder."""
    info = _lstat(path)
    if info is None:
        return False
    if stat.S_ISLNK(info.st_mode):
        raise PatchRefused("%s is a link: a link in the copy is never followed" % path.name)
    if not stat.S_ISDIR(info.st_mode):
        raise PatchRefused("%s is not a folder" % path.name)
    return True


def read_manifest(folder: Path) -> Tuple[str, os.stat_result]:
    """The text of `folder/AndroidManifest.xml` and its stat. PatchRefused for a missing one, a link, a file that is not a regular file, larger than `LIMIT` or not UTF-8."""
    path = folder / MANIFEST
    info = _lstat(path)
    if info is None:
        raise PatchRefused("there is no %s in the copy at %s" % (MANIFEST, folder.name))
    if stat.S_ISLNK(info.st_mode):
        raise PatchRefused("%s is a link: a link in the copy is never followed" % MANIFEST)
    if not stat.S_ISREG(info.st_mode):
        raise PatchRefused("%s is not a regular file" % MANIFEST)
    if info.st_size > LIMIT:
        raise PatchRefused("%s is larger than %d bytes" % (MANIFEST, LIMIT))
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(path), flags)
    try:
        data = b""
        while len(data) <= LIMIT:
            block = os.read(fd, 1 << 16)
            if not block:
                break
            data += block
    finally:
        os.close(fd)
    if len(data) > LIMIT:
        raise PatchRefused("%s is larger than %d bytes" % (MANIFEST, LIMIT))
    try:
        return data.decode("utf-8"), info
    except UnicodeDecodeError:
        raise PatchRefused("%s is not UTF-8" % MANIFEST) from None


def apply(folder: Path, hosts: Sequence[str]) -> Dict[str, object]:
    """Patch the manifest in `folder` (the `src/main` folder of the scratch copy) and write the config next to the `res` folder there. Everything is checked before the first write; a
    failure after it removes what was made. Returns `{"manifest", "config", "hosts"}`."""
    unique = check_hosts(hosts)
    folder = Path(folder)
    text, info = read_manifest(folder)
    patched = patch_text(text)
    res, xml = folder / "res", folder / "res" / "xml"
    res_there = _plain_folder(res)
    xml_there = res_there and _plain_folder(xml)
    target = folder / CONFIG_REL
    if xml_there and _lstat(target) is not None:
        raise PatchRefused("%s exists already: this tool never overwrites it" % CONFIG_REL)
    made: List[Path] = []
    try:
        for path, there in ((res, res_there), (xml, xml_there)):
            if not there:
                os.mkdir(str(path), 0o755)
                made.append(path)
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), 0o644)
        made.append(target)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(config_xml(unique))
        temp = folder / (".%s.deepqa-%d" % (MANIFEST, os.getpid()))
        fd = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), stat.S_IMODE(info.st_mode) or 0o644)
        made.append(temp)
        with os.fdopen(fd, "wb") as handle:
            handle.write(patched.encode("utf-8"))
        os.chmod(str(temp), stat.S_IMODE(info.st_mode))
        os.replace(str(temp), str(folder / MANIFEST))
        made.remove(temp)
    except BaseException:
        for path in reversed(made):
            try:
                os.rmdir(str(path)) if path.is_dir() and not path.is_symlink() else os.unlink(str(path))
            except OSError:
                pass
        raise
    return {"manifest": MANIFEST, "config": CONFIG_REL, "hosts": unique}
