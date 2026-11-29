#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""List what is in the code, by the conventions the spec has declared.

This is NOT a Payload parser and not a Next.js parser. The plugin is technology-neutral: it has no
right to know one stack better than another. What it knows is `software[].category` from
`macstack.json` and a table of conventions for categories. The spec names the stack, the table
says where such a stack keeps entities, screens, jobs and permissions.

And it decides nothing. Each output line is a CANDIDATE: a file, a kind, a name, a path.
The agent matches them with the documents, because "is the Sessions collection the entity
session or part of the entity buch" is a question of subject matter, not of files.

The rule that costs more here than the others: **an invented id is worse than an empty field.**
An empty field is visible and gets asked about. An invented id passes downstream, and every
check on it reports green.

Usage:
    inventory.py <project-dir> [--json] [--kind entity] [--macstack macstack]

Exit: 0 - listed; 2 - could not start.
"""
import glob as _glob
import io
import json
import os
import re
import sys

sys.path.insert(0, os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '..', '..', 'documents', 'references')))
from i18n import doc_lang, msg                                # noqa: E402

# ------------------------------------------------------------------ conventions
# The key is 'category' or 'category:software-id'. The more precise one wins.
# `glob` is from the project root. `id_from` is how to get the candidate's name:
#   stem  - the file name without the extension
#   slug  - the slug: '...' field inside the file, otherwise stem
#   route - the path as a URL: src/app/(group)/customer/orders/page.tsx -> /customer/orders
PROBES = {
    'cms:payload': [
        ('entity',      'src/collections/*.ts',        'slug'),
        ('entity',      'src/globals/*.ts',            'slug'),
        ('job',         'src/jobs/*.ts',               'stem'),
        ('workflow',    'src/workflows/*.ts',          'stem'),
        ('access',      'src/access/*.ts',             'stem'),
        ('hook',        'src/hooks/**/*.ts',           'stem'),
        ('endpoint',    'src/endpoints/**/*.ts',       'stem'),
    ],
    'cms': [
        ('entity',      'src/collections/*.*',         'slug'),
    ],
    'frontend-frameworks:nextjs': [
        ('interface',   'src/app/**/page.tsx',         'route'),
        ('endpoint',    'src/app/**/route.ts',         'route'),
        ('action',      'src/actions/**/*.ts',         'stem'),
    ],
    'frontend-frameworks': [
        ('interface',   'src/pages/**/*.vue',          'stem'),
        ('interface',   'src/routes/**/+page.svelte',  'route'),
    ],
    'databases': [
        ('migration',   'src/migrations/*.*',          'stem'),
        ('migration',   'migrations/*.*',              'stem'),
    ],
    'communication': [
        ('notification', 'src/notifications/**/*.*',   'stem'),
        ('notification', 'src/email/**/*.*',           'stem'),
    ],
    'automation': [
        ('workflow',    'src/workflows/**/*.*',        'stem'),
    ],
}

SLUG = re.compile(r"""^\s*slug\s*:\s*(['"])(.+?)\1""", re.M)
SKIP_DIRS = ('node_modules', '.next', 'dist', 'build', '.git', 'coverage')


def _probes_for(software):
    """The probes that apply to this stack. The precise one displaces the general one.

    'cms:payload' describes Payload more precisely than 'cms'. If a precise one exists, the general one
    for the same software must NOT be taken: it adds nothing, while its empty probes
    would print three warnings that a Next.js project has no Vue files.
    A warning that is always false teaches people not to read warnings.
    """
    keys, seen = [], set()
    for s in software:
        cat, sid = s.get('category') or '', s.get('id') or ''
        exact = '%s:%s' % (cat, sid)
        for k in ((exact,) if exact in PROBES else (cat,)):
            if k in PROBES and k not in seen:
                seen.add(k)
                keys.append((k, sid))
    return keys


def _route_of(path):
    """src/app/(payload)/api/health/route.ts -> /api/health

    Parenthesised segments are Next.js grouping and are not in the URL. Dynamic
    segments stay as they are: `[id]` in a route is part of its name, and
    substituting anything there would mean inventing.
    """
    p = path.replace(os.sep, '/')
    for root in ('src/app/', 'app/', 'src/routes/', 'routes/'):
        if p.startswith(root):
            p = p[len(root):]
            break
    p = re.sub(r'/(page|route|\+page)\.[a-z]+$', '', p)
    parts = [x for x in p.split('/') if x and not (x.startswith('(') and x.endswith(')'))]
    return '/' + '/'.join(parts) if parts else '/'


def _name_of(path, how, root):
    full = os.path.join(root, path)
    if how == 'route':
        return _route_of(path)
    if how == 'slug':
        try:
            m = SLUG.search(io.open(full, encoding='utf-8', errors='replace').read(200000))
            if m:
                return m.group(2)
        except IOError:
            pass
    return os.path.splitext(os.path.basename(path))[0]


def _iglob(root, pattern):
    out = []
    for p in _glob.glob(os.path.join(root, pattern), recursive=True):
        rel = os.path.relpath(p, root).replace(os.sep, '/')
        if any(('/' + d + '/') in ('/' + rel) for d in SKIP_DIRS):
            continue
        if os.path.isfile(p):
            out.append(rel)
    return sorted(set(out))


def collect(root, mac='macstack', lang=None):
    lang = lang or doc_lang(os.path.join(root, mac))
    specp = os.path.join(root, mac, 'macstack.json')
    if not os.path.exists(specp):
        return None, [msg(lang, 'inv_no_spec', path=specp)]
    spec = json.load(io.open(specp, encoding='utf-8'))
    software = spec.get('software') or []
    if not software:
        return None, [msg(lang, 'inv_no_software')]

    keys = _probes_for(software)
    notes, cands, seen = [], [], set()
    empty = {}          # (key, kind) -> the list of patterns that produced nothing
    filled = set()      # (key, kind) where at least one pattern worked
    for key, sid in keys:
        for kind, pattern, how in PROBES[key]:
            hits = _iglob(root, pattern)
            if not hits:
                empty.setdefault((key, kind, sid), []).append(pattern)
                continue
            filled.add((key, kind))
            for rel in hits:
                if rel in seen:
                    continue
                seen.add(rel)
                cands.append({'kind': kind, 'name': _name_of(rel, how, root),
                              'path': rel, 'by': key})
    # Loudly, but only when ALL the patterns of this kind are empty. One and the same kind
    # often lies in one of several places (`migrations/` or `src/migrations/`),
    # and complaining about the place not chosen means printing noise.
    #
    # When really everything is empty, it is either a convention that misses or no code, and
    # staying silent is not allowed: a silent zero is indistinguishable from "checked, all in place".
    # The very defect for which rule 12.0 lives in the linter.
    for (key, kind, sid), pats in sorted(empty.items()):
        if (key, kind) in filled:
            continue
        notes.append(msg(lang, 'inv_nothing_found', kind=kind, sid=sid or key,
                         pats=', '.join(pats)))
    if not keys:
        notes.append(msg(lang, 'inv_no_convention',
                         stack=', '.join('%s/%s' % (s.get('id'), s.get('category'))
                                         for s in software)))
    return {'root': os.path.abspath(root), 'software': [s.get('id') for s in software],
            'candidates': cands, 'notes': notes}, []


def main():
    argv = sys.argv[1:]
    flags = {a[2:].split('=')[0]: (a.split('=', 1)[1] if '=' in a else True)
             for a in argv if a.startswith('--')}
    args = [a for a in argv if not a.startswith('--')]
    root = args[0] if args else '.'
    mac = flags.get('macstack')
    mac = mac if isinstance(mac, str) and mac else 'macstack'
    lang = doc_lang(os.path.join(root, mac))
    if not os.path.isdir(root):
        sys.stderr.write(msg(lang, 'inv_no_dir', path=root) + '\n')
        return 2
    data, errs = collect(root, mac, lang)
    if errs:
        for e in errs:
            sys.stderr.write(e + '\n')
        return 2
    if flags.get('kind'):
        data['candidates'] = [c for c in data['candidates'] if c['kind'] == flags['kind']]
    if flags.get('json'):
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    by = {}
    for c in data['candidates']:
        by.setdefault(c['kind'], []).append(c)
    print(msg(lang, 'inv_header', root=data['root'], software=', '.join(data['software'])))
    print('')
    for kind in sorted(by, key=lambda k: -len(by[k])):
        items = by[kind]
        print('%-12s %3d' % (kind, len(items)))
        for c in items[:8]:
            print('    %-28s %s' % (c['name'][:28], c['path']))
        if len(items) > 8:
            print('    ' + msg(lang, 'inv_more', n=len(items) - 8))
        print('')
    for n in data['notes']:
        print('  ! ' + n)
    print(msg(lang, 'inv_total', n=len(data['candidates'])))
    print('')
    print(msg(lang, 'inv_hint1'))
    print(msg(lang, 'inv_hint2'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
