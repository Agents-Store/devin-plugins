#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A task's status against the audit verdict: the missing link of the feedback loop.

`conformance` writes into the ledger a verdict on a CASE: done, partial, absent.
`TASKS.md` holds the status on a TASK. The link between them, the "Closes" bullet (a Russian label in the file), has until now
been read in exactly one direction: `uncovered.py` asked "does this case have a
task?", so as not to propose work twice. The reverse question, "is this task still
current?", nobody asked, and both its consequences are silent:

  * a task hangs at `todo` although the code long since does what was promised. The work list shows
    a volume that is not there, and a person plans what is already done;
  * a task stands at `done` although the audit found `absent`. This is worse than the first: the work list
    looks shorter than the truth, and nobody looks for what is considered closed.

Hence both sides, not one. Closing on a verdict without reopening means
building a ratchet that can only shrink the work list.

## The freshness rule: evidence is newer than the claim

A verdict applies only if it is DATED LATER than the freshest date of the task's own
(`Created`/`Taken`/`Closed`, the Russian labels in the file). Otherwise an audit run before the work would, on every
following run, reopen a task closed after it, and the script would argue
with a human who has more information. It is the same distinction as `reviewed` and
`updated` on documents: the date of checking and the date of change are different claims.

## A task that closes several cases

`done` only if EVERY named case is `implemented`. Reopening if AT LEAST ONE is `absent` or `partial`.
Both rules are conservative in the same direction:
do not count as done what is not proven.

## The status vocabulary

It is taken from the contract (`fields.status.enum`), the same place that linter rule 12.14
judges by, minus the tokens of `fields.status.deprecated` (`doing`,
`blocked`, `dropped`): the linter allows them but warns about each, and the
script must not write them. A hardcoded list would silently diverge from the contract. The map
`documents.tasks.statuses` is read by nobody, so it is not a source here.

Usage: task_status.py <macstack-dir> [--apply] [--json]
       exit 1 if there are divergences (without --apply), 0 if applied or clean
"""
import sys, os, io, json, re, datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.normpath(os.path.join(_HERE, '..', '..', 'documents',
                                                 'references')))
import v3                                                      # noqa: E402
from i18n import doc_lang, msg                                 # noqa: E402
import ledger as _L                                            # noqa: E402

CONTRACT = os.path.normpath(os.path.join(_HERE, '..', '..', 'documents',
                                         'references', 'doc-contracts.json'))
TASK_ID = re.compile(r'^M\d+-T\d+$')
CASE_ID = re.compile(r'\b(C?[A-Z]-\d{2})\b')
DATE = re.compile(r'(\d{4})-(\d{2})-(\d{2})')

# A verdict -> the status it moves the task to. The values are checked against the contract's enum
# before use: if a project renames a status, the script refuses to
# write instead of writing a non-existent token.
FROM_VERDICT = {
    'implemented': 'done',
    'absent': 'todo',
    'partial': 'in_progress',
    # `externally-blocked` deliberately does NOT reopen: the code is finished, something
    # external interferes (a letter of credit, the client's answer, someone else's account). A reopened task
    # would put back in the queue work that whoever takes it cannot finish.
}
NEVER_TOUCH = ('cancelled', 'dropped', 'backlog')


def _contract():
    return json.load(io.open(CONTRACT, encoding='utf-8'))


def _date(value):
    m = DATE.search(str(value or ''))
    if not m:
        return None
    try:
        return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def newest_verdicts(root):
    """{case_id: (verdict, date, evidence)} from the freshest `audit` row."""
    out = {}
    for r in _L.read(root):
        if r.get('kind') != 'audit' or not r.get('item') or not r.get('now'):
            continue
        d = _date(r.get('date'))
        if d is None:
            continue
        prev = out.get(r['item'])
        if prev is None or d >= prev[1]:
            out[r['item']] = (str(r['now']).strip().lower(), d, r.get('why') or '')
    return out


def task_claim_date(item):
    """The task's own freshest date, or None.

    This is "when something was last asserted about this task". A verdict older than
    it is information stale relative to the claim, and one must not act on it.
    """
    best = None
    for key in ('finished', 'started', 'opened'):
        d = _date(item.get(key))
        if d and (best is None or d > best):
            best = d
    return best


def cases_of(item):
    """The cases a task closes. `closes` is the "Closes" bullet."""
    raw = item.get('closes')
    if isinstance(raw, (list, tuple)):
        raw = ' '.join(str(x) for x in raw)
    return sorted(set(CASE_ID.findall(str(raw or ''))))


def decide(status, cases, verdicts, claim):
    """-> (new_status | None, reason, evidence).

    None means "do not touch", and the reason explains why: silent
    inaction is indistinguishable from "no divergences", and those are different things.
    """
    status = (status or '').strip().lower()
    if status in NEVER_TOUCH:
        return None, 'status %s is a decision, not a measurement' % status, ''
    if not cases:
        return None, 'closes no case — nothing to measure it against', ''

    seen = [(c, verdicts[c]) for c in cases if c in verdicts]
    if not seen:
        return None, 'no audit verdict for %s' % ', '.join(cases), ''

    # The evidence must be newer than the claim.
    fresh = [(c, v) for c, v in seen if claim is None or v[1] > claim]
    if not fresh:
        newest = max(v[1] for _, v in seen)
        return None, ('verdict %s is older than the task\'s own %s — stale evidence'
                      % (newest.isoformat(), claim.isoformat() if claim else '?')), ''

    why = '; '.join('%s=%s%s' % (c, v[0], (' (%s)' % v[2]) if v[2] else '')
                    for c, v in fresh)

    bad = [(c, v) for c, v in fresh if v[0] in ('absent', 'partial')]
    if bad and status == 'done':
        # Reopening. `absent` is stronger than `partial`: if at least one case is not
        # built at all, the task is not "in progress", it is not started for that case.
        want = 'todo' if any(v[0] == 'absent' for _, v in bad) else 'in_progress'
        return want, 'audit found %s' % ', '.join('%s %s' % (c, v[0]) for c, v in bad), why

    if status != 'done' and all(v[0] == 'implemented' for _, v in fresh) \
            and len(fresh) == len(cases):
        return 'done', 'every case it closes is confirmed implemented', why

    return None, 'status %s agrees with the verdicts' % (status or '—'), why


def writable_statuses(contract):
    """The statuses the script may WRITE: the contract's vocabulary without the obsolete ones.

    The linter allows `doing`, `blocked` and `dropped` (otherwise every
    existing file would break), but warns about each, so they must not be written:
    a script that wrote a token the linter immediately warns about itself creates
    findings (the owner's decision, 2026-10-04)."""
    f = (contract.get('fields') or {}).get('status') or {}
    return set(f.get('enum') or []) - set(f.get('deprecated') or {})


def run(root, apply=False):
    contract = _contract()
    allowed = writable_statuses(contract)
    tasks_p = os.path.join(root, 'history', 'TASKS.md')
    if not os.path.exists(tasks_p):
        return {'error': 'missing: %s' % tasks_p}

    # The language is taken from the document's HEADER (`lang=` in the first line), not from the
    # project's `docs.language`. The schema allows a language per document
    # (`docs.files.<key>.language`), so a project in English legitimately keeps
    # a Russian TASKS.md, and a reader that trusted the project setting would parse the
    # Russian labels with the English table and see a document WITHOUT A SINGLE FIELD. Not an
    # error, not an exception: zero tasks, that is, "nothing to move".
    doc = v3.load_doc(tasks_p)
    items = [i for i in doc.items if i.id and TASK_ID.match(i.id)]
    if not items:
        # v2 (`<!-- macstack:task= -->` + a yaml block) is read by `uncovered.py`, but it has
        # no writer. Quietly doing nothing here is not allowed: a report "0
        # divergences" on an unread file is a lie, not a clean run.
        return {'error': 'no v3 tasks in %s — migrate it first '
                         '(/macstack-dev:start --migrate), then re-run' % tasks_p}

    verdicts = newest_verdicts(root)
    moves, held = [], []
    for it in items:
        cases = cases_of(it)
        was = str(it.get('status') or '').strip().lower()
        want, why, evidence = decide(was, cases, verdicts, task_claim_date(it))
        if want is None:
            held.append({'task': it.id, 'status': was, 'cases': cases, 'why': why})
            continue
        if want not in allowed:
            held.append({'task': it.id, 'status': was, 'cases': cases,
                         'why': 'would need status %r, which the contract does not '
                                'allow (%s)' % (want, ', '.join(sorted(allowed)))})
            continue
        moves.append({'task': it.id, 'was': was, 'now': want, 'cases': cases,
                      'why': why, 'evidence': evidence, 'item': it})

    if apply and moves:
        today = datetime.date.today().isoformat()
        rows = []
        for m in moves:
            it = m['item']
            v3.set_field(doc, it, 'status', m['now'])
            # The closing date is part of the claim "done"; without it the next
            # run cannot tell fresh evidence from old.
            if m['now'] == 'done':
                v3.set_field(doc, it, 'finished', today)
            rows.append({'date': today, 'doc': 'history/TASKS.md', 'item': m['task'],
                         'kind': 'changed', 'was': m['was'], 'now': m['now'],
                         'why': '%s — %s' % (m['why'], m['evidence']) if m['evidence']
                                else m['why'],
                         'source': 'task_status', 'by': 'claude'})
        v3.save(doc)
        _L.append(root, rows)

    for m in moves:
        m.pop('item', None)
    return {'moves': moves, 'held': held, 'applied': bool(apply and moves),
            'tasks': len(items), 'verdicts': len(verdicts)}


def main():
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    root = args[0] if args else 'macstack'
    apply = '--apply' in sys.argv
    res = run(root, apply)

    if '--json' in sys.argv:
        print(json.dumps(res, ensure_ascii=False, indent=1, sort_keys=True))
        return 1 if res.get('error') or (res.get('moves') and not apply) else 0

    if res.get('error'):
        print(res['error'])
        return 2
    moves, held = res['moves'], res['held']
    lang = doc_lang(root)
    print(msg(lang, 'ts_summary', tasks=res['tasks'], verdicts=res['verdicts']))
    if not moves:
        print(msg(lang, 'ts_agree'))
    for m in moves:
        arrow = msg(lang, 'ts_close' if m['now'] == 'done' else 'ts_reopen')
        print('  %s %-10s %s -> %s   %s' % (arrow, m['task'], m['was'] or '—',
                                            m['now'], m['why']))
        if m['evidence']:
            print('              %s' % m['evidence'])
    # Only the reasons for inaction that mean a lack of information are printed:
    # "agrees with the verdict" is the norm, and in the list it would be noise, in which
    # "no verdict at all" would be lost.
    quiet = [h for h in held if 'agrees with' not in h['why']]
    if quiet:
        print('\n' + msg(lang, 'ts_held', n=len(quiet)))
        for h in quiet:
            print('  %-10s %-12s %s' % (h['task'], h['status'] or '—', h['why']))
    if res['applied']:
        print('\n' + msg(lang, 'ts_applied', n=len(moves)))
        return 0
    if moves:
        print('\n' + msg(lang, 'ts_apply_hint'))
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
