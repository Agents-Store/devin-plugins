#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Reader for the v3 client-document format: headings and lists, nothing else.

v2 put the machine fields in a fenced yaml block under each heading. That made the
parser trivial and the document unreadable — the owner's verdict on the first real one
was that markdown, yaml and tables had been stirred into porridge, and that a client
cannot tell what is safe to edit.

v3 has none of it. A client document is headings and bullet lists, plus ONE comment line
above the document and one above each entity naming where the same data sits in
macstack.json:

    <!-- macstack:ref=triggers[id=trg-report-close] -->
    ### Closing the reporting period — `trg-report-close`

    - **Kind of event:** schedule
    - **Created by:** the clock, on a schedule

    **What happens.** On the 1st and the 16th the shop collects the period…
    (labels are shown in English here; a Russian document carries the Russian ones)

So the reader matches bullet labels through a per-language table. That is the price of
a document a human will actually correct, and it is the right price: the labels are
few, they are declared here, and a project writing in German gets German labels rather
than a document nobody edits.
"""
import io, json, os, re, sys

DOC_HEADER = re.compile(r'^<!--\s*macstack:doc=(\S+)\s+lang=(\S+)\s+version=(\S+)\s*-->')
REF = re.compile(r'^<!--\s*macstack:ref=(.+?)\s*-->\s*$')
HEADING = re.compile(r'^(#{1,6})\s+(.*?)\s*$')
BULLET = re.compile(r'^\s*[-*]\s+\*\*(.+?):\*\*\s*(.*)$')
PROSE = re.compile(r'^\*\*(.+?)[.:]?\*\*\s*(.*)$')

# ---------------------------------------------------------------- labels
# The labels live in doc-contracts.json and are built from there by inversion. They are no
# longer here: two places declaring the same thing diverge, and they did diverge.
# The contract declared ASCII aliases for the generated documents, and the table
# in this file did not know about them, so the linter counted ARCHITECTURE.md as parsed,
# while the reader found zero fields in it and 149 unknown labels.
#
# READ is many-to-one: a field can have more than one name. Goals say "What we
# measure with", results say "What we measure", and that is one field; tasks say "Who
# does it", procedures say "Who". A single name per field silently lost 103 items
# of 430.
#
# EMIT is one-to-one and per kind: the writer never emits an alias.
_CONTRACT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              'doc-contracts.json')


def _tables(contract):
    read_, emit, by_kind, values = {}, {}, {}, {}
    for key, f in (contract.get('fields') or {}).items():
        for lang, lab in (f.get('label') or {}).items():
            emit.setdefault(lang, {})[key] = lab
            read_.setdefault(lang, {})[lab.strip().lower()] = key
        for kind, per in (f.get('label_by_kind') or {}).items():
            for lang, lab in per.items():
                by_kind.setdefault(lang, {}).setdefault(kind, {})[key] = lab
                read_.setdefault(lang, {})[lab.strip().lower()] = key
        for lang, aliases in (f.get('label_aliases') or {}).items():
            for lab in aliases:
                read_.setdefault(lang, {})[lab.strip().lower()] = key
        for lang, vmap in (f.get('value_label') or {}).items():
            for canon, word in vmap.items():
                values.setdefault(lang, {})[word.strip().lower()] = canon
    # values not bound to an enum: yes/no and automatically/by hand
    for lang, extra in ((u'ru', {u'да': True, u'нет': False,
                                 u'автоматически': 'auto', u'руками': 'manual'}),
                        ('en', {'yes': True, 'no': False})):
        values.setdefault(lang, {}).update(extra)
    read_.setdefault('en', {})
    emit.setdefault('en', {})
    return read_, emit, by_kind, values


try:
    with io.open(_CONTRACT_PATH, encoding='utf-8') as _fh:
        READ, EMIT, EMIT_BY_KIND, VALUES = _tables(json.load(_fh))
except (IOError, ValueError) as _e:          # the contract is not lying nearby: read as best we can
    sys.stderr.write('v3: doc-contracts.json could not be read (%s); '
                     'labels are unavailable, fields will not be parsed\n' % _e)
    READ, EMIT, EMIT_BY_KIND, VALUES = {'en': {}}, {'en': {}}, {}, {'en': {}}

LABELS = READ          # the name is kept: five modules import it


class Item(object):
    __slots__ = ('id', 'title', 'level', 'ref', 'fields', 'sections', 'body', 'section',
                 'span', 'head_line', 'ref_line', 'field_lines', 'kind')

    def __init__(self):
        self.id = self.title = self.ref = self.section = self.kind = None
        self.level = 0
        self.fields, self.sections, self.body = {}, {}, []
        # Positions are what makes the writer a patcher and not a renderer.
        # 75 % of a live client document is prose that has no place in the model;
        # a tool that rebuilds the file from the model destroys three quarters of it.
        self.span = (0, 0)
        self.head_line = self.ref_line = None
        self.field_lines = {}          # key -> (lineno, label, raw_value)

    def get(self, key, default=None):
        return self.fields.get(key, default)

    def __repr__(self):
        return '<v3 %s %r>' % (self.id, (self.title or '')[:28])


def _split_heading(text):
    """"C-04 · Title" or "Title — `slug`" -> (id, title)."""
    m = re.match(r'^~*(C?[A-Z]-\d{2}|Q?[AB]\d+|M\d+(?:-T\d+)?)~*\s*·\s*(.+)$', text)
    if m:
        return m.group(1), m.group(2).strip()
    m = re.search(r'^(.*?)\s+—\s+`([A-Za-z0-9][A-Za-z0-9._-]*)`\s*$', text)
    if m:
        return m.group(2), m.group(1).strip()
    return None, text.strip()


IDENT = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._*-]*$')
# The path is split by comma too. IDENT does not know `/`, so "- **Documents:**
# `a/b.md`, `c/d.pdf`" came back as ONE string with backticks inside, while `screens`
# beside it honestly became a list. The requirement "no spaces and there is a `/`" is narrow
# on purpose: the cron `0 6 1,16 * *` contains spaces and stays text, and
# `buecher.price_unit` in a "Where it goes" field contains no slash and stays a scalar.
PATHISH = re.compile(r'^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._#-]+)+$')


def _value(raw, lang):
    """A list only when EVERY part looks like an identifier.

    Naive splitting by comma cut the cron `0 6 1,16 * *` in half and turned
    "the clock, on a schedule" into two values. A comma in text is a comma, not
    a list separator."""
    v = raw.strip().rstrip('.')
    tbl = VALUES.get(lang, {})

    def one(x):
        x = x.strip()
        # the backticks are stripped only if they enclose the WHOLE value: otherwise
        # "workflow `wf-x`" loses its closing one and stops being code
        if len(x) > 1 and x[0] == '`' and x[-1] == '`' and x.count('`') == 2:
            x = x[1:-1].strip()
        return tbl.get(x.lower(), x)

    if ',' in v:
        parts = [p.strip().strip('`').strip() for p in v.split(',')]  # a list only of ids
        if len(parts) > 1 and all(IDENT.match(p) or PATHISH.match(p)
                                  for p in parts if p):
            return [one(p) for p in parts if p]
    return one(v)


def header(text):
    m = DOC_HEADER.match(text.lstrip().splitlines()[0] if text.strip() else '')
    return dict(doc=m.group(1), lang=m.group(2), version=m.group(3)) if m else {}


def read(text, lang=None, undeclared=None):
    """Every heading of the document as an Item, in order.

    A bullet becomes a FIELD only when its label is declared. An undeclared
    label is prose that happens to be bold — `- **Still blocks:** …`
    sits in a plain list beside two ordinary sentences — and inventing a field
    from it puts a raw Cyrillic key into the model that no consumer reads.
    Undeclared labels are collected for lint rather than swallowed or guessed.
    """
    h = header(text)
    lang = lang or h.get('lang') or 'ru'
    labels = READ.get(lang) or READ['en']
    lines = text.splitlines()
    items, cur, pending_ref, pending_ref_line, section = [], None, None, None, None
    for n, line in enumerate(lines):
        m = REF.match(line.strip())
        if m:
            pending_ref, pending_ref_line = m.group(1), n
            continue
        if line.lstrip().startswith('<!--'):
            continue
        hm = HEADING.match(line)
        if hm:
            lvl, txt = len(hm.group(1)), hm.group(2)
            if lvl == 2:
                section = txt
            if cur is not None:
                cur.span = (cur.span[0], pending_ref_line if pending_ref_line is not None
                            and pending_ref_line < n else n)
            it = Item()
            it.level, it.ref, it.section = lvl, pending_ref, section
            it.ref_line, it.head_line = pending_ref_line, n
            it.span = (pending_ref_line if pending_ref is not None else n, len(lines))
            it.id, it.title = _split_heading(txt)
            items.append(it)
            cur, pending_ref, pending_ref_line = it, None, None
            continue
        if cur is None:
            continue
        bm = BULLET.match(line)
        if bm:
            raw_label = bm.group(1).strip()
            key = labels.get(raw_label.lower())
            if key is not None:
                cur.fields[key] = _value(bm.group(2), lang)
                cur.field_lines[key] = (n, raw_label, bm.group(2))
                continue
            if undeclared is not None:
                undeclared.append((n + 1, raw_label))
            # not a field means prose, and it stays prose
        pm = PROSE.match(line.strip())
        if pm:
            cur.sections[pm.group(1).strip()] = [pm.group(2)] if pm.group(2).strip() else []
            cur.body.append(line)
            continue
        if cur.sections:
            last = list(cur.sections)[-1]
            cur.sections[last].append(line)
        cur.body.append(line)
    return items


def entities(items, kind=None, level=None):
    """Only headings that carry an id, optionally filtered by the ref's collection."""
    out = []
    for it in items:
        if it.id is None:
            continue
        if level and it.level != level:
            continue
        if kind and not (it.ref or '').startswith(kind):
            continue
        out.append(it)
    return out


def load(path, lang=None):
    try:
        return read(io.open(path, encoding='utf-8').read(), lang)
    except IOError:
        return []


# ---------------------------------------------------------------- document
class Doc(object):
    """A document is its lines. Nothing else is authoritative.

    A measurement on the live corpus: of the 3837 lines of six client documents the model
    sees 955 (25 %). The remaining 2882 are prose that has no place in the model: introductions
    to roles, "How to read", lists outside the scope. So the writer patches the named
    line, and the whole file is assembled in exactly two cases: seed onto a
    non-existent path and render into generated/.
    """
    __slots__ = ('lines', 'header', 'items', 'lang', 'path', 'dirty',
                 'undeclared', '_final_nl')

    def __init__(self, lines, header, items, lang, path=None,
                 undeclared=None, final_nl=True):
        self.lines, self.header, self.items = lines, header, items
        self.lang, self.path, self.dirty = lang, path, False
        self.undeclared = undeclared or []
        self._final_nl = final_nl

    def text(self):
        return '\n'.join(self.lines) + ('\n' if self._final_nl else '')

    def item(self, ident):
        for it in self.items:
            if it.id == ident:
                return it
        return None

    def by_ref(self, ref):
        return [it for it in self.items if (it.ref or '').startswith(ref)]

    def __repr__(self):
        return '<v3.Doc %s %d lines %d items>' % (
            self.header.get('doc'), len(self.lines), len(self.items))


def read_doc(text, lang=None, path=None):
    h = header(text)
    und = []
    items = read(text, lang, undeclared=und)
    return Doc(text.split('\n') if not text.endswith('\n')
               else text[:-1].split('\n'),
               h, items, lang or h.get('lang') or 'ru', path, und,
               final_nl=text.endswith('\n'))


def load_doc(path, lang=None):
    return read_doc(io.open(path, encoding='utf-8').read(), lang, path)


def save(doc, path=None):
    """Writes only if something changed. Returns whether it wrote."""
    if not doc.dirty:
        return False
    target = path or doc.path
    io.open(target, 'w', encoding='utf-8').write(doc.text())
    doc.dirty = False
    return True


# ---------------------------------------------------------------- emitters
class ContractError(Exception):
    pass


def label_of(key, lang, kind=None):
    by_kind = (EMIT_BY_KIND.get(lang) or {}).get(kind or '', {})
    if key in by_kind:
        return by_kind[key]
    tbl = EMIT.get(lang) or EMIT['en']
    if key not in tbl:
        raise ContractError('no %s label for field %r' % (lang, key))
    return tbl[key]


def _invert_values(lang):
    out = {}
    for word, canon in (VALUES.get(lang) or {}).items():
        out.setdefault(canon, word)
    return out


def value_text(value, lang):
    """The value in the form a human reads it."""
    if value is None:
        return ''
    if isinstance(value, bool):
        return _invert_values(lang).get(value, 'yes' if value else 'no')
    if isinstance(value, (list, tuple)):
        return ', '.join('`%s`' % v for v in value)
    if isinstance(value, str):
        word = _invert_values(lang).get(value)
        if word is not None:
            return word
        if IDENT.match(value) and not value.isdigit():
            return '`%s`' % value
    return '%s' % value


def emit_field(key, value, lang, kind=None):
    """'- **How important:** critical'.

    An empty value gives no dangling space: seed.py wrote '- **Who:** ' and
    left 41 such lines in a live project's HANDBOOK.md.
    """
    text = value_text(value, lang)
    label = label_of(key, lang, kind)
    return '- **%s:**%s' % (label, (' ' + text) if text else '')


def emit_pointer(path):
    return '<!-- macstack:ref=%s -->' % path


def emit_heading(level, ident, title, form='id'):
    if ident and form == 'id':
        return '%s %s · %s' % ('#' * level, ident, title)
    if ident and form == 'slug':
        return '%s %s — `%s`' % ('#' * level, title, ident)
    return '%s %s' % ('#' * level, title)


def emit_entity(kind, ident, title, fields=None, prose=(), pointer=None,
                lang='ru', level=3, form='id', order=None):
    """The lines of ONE entity: without a leading and without a trailing empty line."""
    out = []
    if pointer:
        out.append(emit_pointer(pointer))
    out.append(emit_heading(level, ident, title, form))
    fields = fields or {}
    keys = [k for k in (order or sorted(fields)) if k in fields]
    if keys:
        out.append('')
        out.extend(emit_field(k, fields[k], lang, kind) for k in keys)
    for label, lines in prose:
        out.append('')
        if label:
            out.append('**%s:**' % label)
        out.extend(lines)
    return out


# ---------------------------------------------------------------- patchers
def set_field(doc, item, key, value):
    """Rewrite exactly one item line. Returns whether anything changed.

    THE NO-OP RULE: if the field already exists and the parsed value matches,
    touch nothing. The comparison is by the PARSED value, not by bytes:
    "order." stays "order.", the cron `0 6 1,16 * *` written without backticks
    does not get them, and an item a human moved stays where
    it was put. This is the property that makes `sync --write`
    safe.
    """
    if key in item.field_lines:
        n, label, raw = item.field_lines[key]
        if _value(raw, doc.lang) == value:
            return False
        text = value_text(value, doc.lang)
        doc.lines[n] = '- **%s:**%s' % (label, (' ' + text) if text else '')
        item.fields[key] = value
        item.field_lines[key] = (n, label, text)
        doc.dirty = True
        return True
    # the new field does not exist yet: insert after the last existing one
    if item.field_lines:
        after = max(n for n, _, _ in item.field_lines.values())
    else:
        after = item.head_line + 1
        doc.lines.insert(after, '')
        _shift(doc, after, 1)
    line = emit_field(key, value, doc.lang, item.kind)
    doc.lines.insert(after + 1, line)
    _shift(doc, after + 1, 1)
    item.fields[key] = value
    item.field_lines[key] = (after + 1, label_of(key, doc.lang, item.kind),
                             value_text(value, doc.lang))
    doc.dirty = True
    return True


def _shift(doc, at, by):
    """Shift all remembered positions below the insertion point."""
    for it in doc.items:
        if it.head_line is not None and it.head_line >= at:
            it.head_line += by
        if it.ref_line is not None and it.ref_line >= at:
            it.ref_line += by
        it.span = (it.span[0] + by if it.span[0] >= at else it.span[0],
                   it.span[1] + by if it.span[1] >= at else it.span[1])
        for k, (n, lab, raw) in list(it.field_lines.items()):
            if n >= at:
                it.field_lines[k] = (n + by, lab, raw)


def set_pointer(doc, item, path):
    line = emit_pointer(path)
    if item.ref_line is not None:
        if doc.lines[item.ref_line] == line:
            return False
        doc.lines[item.ref_line] = line
    else:
        doc.lines.insert(item.head_line, line)
        _shift(doc, item.head_line, 1)
        item.ref_line = item.head_line - 1
    item.ref = path
    doc.dirty = True
    return True


def remove_entity(doc, item):
    """Remove an entity entirely. Returns the removed lines, for the census."""
    a, b = item.span
    gone = doc.lines[a:b]
    del doc.lines[a:b]
    _shift(doc, b, -(b - a))
    doc.items.remove(item)
    doc.dirty = True
    return gone


def insert_entity(doc, lines, after=None):
    at = (after.span[1] if after is not None else len(doc.lines))
    doc.lines[at:at] = [''] + lines
    _shift(doc, at, len(lines) + 1)
    doc.dirty = True
    return at
