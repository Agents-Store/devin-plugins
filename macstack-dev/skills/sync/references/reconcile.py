#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Reconciling the documents and macstack.json in both directions.

It answers two questions that nobody has answered until now:

  1. Does every entity of a document have an address in the machine specification?
  2. Does every record of the specification have a place in at least one document?

The second question matters more and was never asked. The check "the label resolves"
catches a document's lying; it does not catch silence: a section of the spec that no
document said a word about. On a live project goals, results and
integrations were silent like that: eleven records the client never saw.

Usage: reconcile.py <macstack-dir>      exit 1 if there are holes
"""
import sys, os, io, re, json

sys.path.insert(0, os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '..', '..', 'documents', 'references')))
import v3
from i18n import doc_lang, msg                    # noqa: E402
import render as _render                   # coverage is counted by ITS function, not our own                                              # noqa: E402

RESERVED = ('X', 'S', 'Z')          # cross-cutting, scenarios, prohibitions: nobody's by definition


def kind_letter(case_id):
    """The letter standing immediately before the hyphen: `X-01` -> `X`, `CX-01` -> `X`.

    In the two-letter form the first letter is always `C` ("case"), and `split('-')[0]` whole
    is `CX`, which never equals `X`: every cross-cutting case, scenario and prohibition
    of a project on the new id form was counted as an orphan. The same KIND letter that the linter rules
    read (rules_ids.py, 12.4): one way to read an id, not two.
    """
    return case_id.split('-')[0][-1:]
NOT_SCREENS = ('channel', 'api_portal', 'report')      # interfaces a human does not open

HOLE, INFO, OK = 'hole', 'info', 'ok'      # internal marks; shown through the catalogue


def run(root):
    spec = json.load(io.open(os.path.join(root, 'macstack.json'), encoding='utf-8'))
    C = os.path.join(root, 'client')
    G = os.path.join(root, 'generated')
    rep = []
    lang = doc_lang(root)

    def T(key, **kw):
        return msg(lang, key, **kw)

    def say(mark, text):
        rep.append((mark, text))

    def docs_text():
        t = []
        for f in sorted(os.listdir(C)):
            if f.endswith('.md'):
                t.append(io.open(os.path.join(C, f), encoding='utf-8').read())
        return u'\n'.join(t)

    def ids_of(fname, coll):
        return [i for i in v3.load(os.path.join(C, fname))
                if i.id and (i.ref or '').startswith(coll)]

    all_client = docs_text()

    # ── document -> spec
    def ref_target(item):
        """The id a label points at: `interfaces[id=customer-portal]` -> customer-portal.

        What must be compared is the ADDRESS IN THE LABEL, not the id of the document's entity. There are
        thirty-seven screens in UX-UI.md, while interfaces[] is deliberately kept at the level of areas: twenty-eight
        of them have no record of their own in the spec and never will, and the label honestly leads to an
        area. Comparing by id declared all twenty-eight holes."""
        m = re.search(r'\[id=([^\]]+)\]', item.ref or '')
        return m.group(1) if m else None

    for coll, fname, label in (('roles', 'AUTOMATION.md', T('rec_coll_roles')),
                               ('triggers', 'AUTOMATION.md', T('rec_coll_triggers')),
                               ('interfaces', 'UX-UI.md', T('rec_coll_interfaces'))):
        sids = set(x['id'] for x in (spec.get(coll) or []))
        items = ids_of(fname, coll + '[id=')
        dids = set(i.id for i in items)
        targets = set(x for x in (ref_target(i) for i in items) if x)
        extra = set(t for t in targets if t not in sids)     # the label leads nowhere
        missing = sids - targets                             # a spec record is named by nothing
        say(OK, T('rec_counts', label=label, s=len(sids), d=len(dids)))
        for x in sorted(extra):
            say(HOLE, T('rec_dangling', x=x))
        for x in sorted(missing):
            kind = next((i.get('type') for i in (spec.get(coll) or []) if i['id'] == x), None)
            if coll == 'interfaces' and kind in NOT_SCREENS:
                say(INFO, T('rec_not_screen', x=x, kind=kind))
            else:
                say(HOLE, T('rec_spec_only', x=x))

    # process tasks
    stasks = {}
    for p in (spec.get('processes') or []):
        for t in (p.get('tasks') or []):
            stasks[t['id']] = bool((t.get('human') or {}).get('role'))
    dtasks = set()
    for i in ids_of('AUTOMATION.md', 'processes['):
        m = re.search(r'\.tasks\[id=([^\]]+)\]', i.ref or '')
        # Without `.tasks[` this is the process ITSELF, not its task. It used to land here
        # by its own id and was compared with the list of tasks: eight processes gave
        # eight "in the document, not in the spec" for records that are in the spec.
        if m:
            dtasks.add(m.group(1))
    human = set(k for k, v in stasks.items() if v)
    say(OK, T('rec_tasks', s=len(stasks), h=len(human), d=len(dtasks)))
    for x in sorted(human - dtasks):
        say(HOLE, T('rec_human_missing', x=x))
    for x in sorted(dtasks - set(stasks)):
        say(HOLE, T('rec_doc_only', x=x))

    # cases and roles
    cases = [i.id for i in v3.load(os.path.join(C, 'USER-CASES.md'))
             if i.id and re.match(r'^C?[A-Z]-\d{2}$', i.id)]
    # A role and its cases are compared by the role's letter, not by the whole prefix: the glob
    # `A-*` in roles[].cases and the case `CA-01` (or `CA-*` and `A-01`) are one role in two
    # id forms, and the migration converts the document and the spec not in one step.
    declared = {}
    for r in (spec.get('roles') or []):
        for pat in (r.get('cases') or []):
            declared[kind_letter(pat)] = r['id']
    orphan = [c for c in cases
              if kind_letter(c) not in declared and kind_letter(c) not in RESERVED]
    say(OK, T('rec_cases', n=len(cases), reserved=u'/'.join(RESERVED),
              r=sum(1 for c in cases if kind_letter(c) in RESERVED)))
    if orphan:
        say(HOLE, T('rec_orphans', n=len(orphan), ids=u', '.join(orphan[:10])))

    # open questions: a showcase of only the live ones
    lc = spec.get('lifecycle') or {}
    nf = [x for x in (lc.get('needs_from_client') or []) if isinstance(x, dict)]
    closed = [x['id'] for x in nf if x.get('status') != 'open']
    if closed:
        say(HOLE, T('rec_needs_closed', ids=u', '.join(closed)))
    else:
        say(OK, T('rec_needs_ok', n=len(nf)))

    # ── spec -> documents: what is mentioned nowhere
    for key, label in (('goals', T('rec_lbl_goals')), ('results', T('rec_lbl_results')),
                       ('processes', T('rec_lbl_processes')),
                       ('integrations', T('rec_lbl_integrations')),
                       ('workflows', T('rec_lbl_workflows')),
                       ('entities', T('rec_lbl_entities_data')),
                       ('software', T('rec_lbl_software'))):
        recs = [i for i in (spec.get(key) or []) if isinstance(i, dict) and i.get('id')]
        # `technical: true`: the record exists in the system and has no place in the client
        # documents: file storage, a delivery log, a number
        # sequence. Without this "not described to the client" and "must not
        # be described" are indistinguishable, the report repeats the same
        # infrastructure every run and people stop reading it.
        tech = [i['id'] for i in recs if i.get('technical')]
        ids = [i['id'] for i in recs if not i.get('technical')]
        miss = [i for i in ids if i not in all_client]
        if not ids:
            continue
        if len(miss) == len(ids):
            say(HOLE, T('rec_none_mentioned', label=label, n=len(ids)))
        elif miss:
            say(INFO, T('rec_some_mentioned', label=label, a=len(ids) - len(miss),
                        b=len(ids), ids=u', '.join(miss[:6])))
        else:
            say(OK, T('rec_all_mentioned', label=label, n=len(ids),
                      tech=T('rec_tech', n=len(tech)) if tech else u''))

    # ── generated
    arch = io.open(os.path.join(G, 'ARCHITECTURE.md'), encoding='utf-8').read() \
        if os.path.exists(os.path.join(G, 'ARCHITECTURE.md')) else u''
    for key, label in (('software', T('rec_lbl_software')), ('entities', T('rec_lbl_entities')),
                       ('workflows', T('rec_lbl_workflows')),
                       ('interfaces', T('rec_lbl_interfaces'))):
        ids = [i.get('id') for i in (spec.get(key) or []) if isinstance(i, dict)]
        hit = [i for i in ids if i and i in arch]
        say(OK if len(hit) == len(ids) else HOLE,
            T('rec_arch', label=label, a=len(hit), b=len(ids)))
    # Coverage is counted PER CASE. The previous version looked here for entities with an id
    # of the form `C-04.T1`, a form the document has not been written in since
    # the unit of coverage became the case, not the acceptance item. It found zero and
    # printed "tests 0 of 78 cases" beside a document that says 14.
    # A zero from a form mismatch is indistinguishable from a zero from the absence of tests.
    tc = os.path.join(G, 'TEST-CASES.md')
    if not os.path.exists(tc):
        say(HOLE, T('rec_no_testcases'))
    else:
        # Counted by the SAME function as the render, not by parsing the finished
        # document. Parsing depends on the "not covered" string, which the render takes
        # from the catalog and translates; the very first attempt to match it blindly gave
        # "covered 71 of 78" beside a document that says 14.
        hits = _render.scan_tests(os.path.normpath(os.path.join(root, '..')))
        def _scenario(path):
            q = path.replace(os.sep, '/')
            return '/e2e/' in q or 'scenario' in q or q.endswith('.e2e.spec.ts')
        covered = {cid for cid, refs in hits.items()
                   if any(_scenario(f) for f, _ in refs)}
        covered &= set(cases)
        if not cases:
            say(HOLE, T('rec_no_cases'))
        else:
            say(OK if covered else HOLE,
                T('rec_scenario_cov', a=len(covered), b=len(cases)))

    holes = sum(1 for m, _ in rep if m == HOLE)
    marks = {HOLE: T('rec_hole'), INFO: T('rec_info'), OK: T('rec_ok')}
    for m, txt in rep:
        print(u'  %-5s %s' % (marks[m], txt))
    print(u'\n  ' + T('rec_holes', n=holes))
    return 1 if holes else 0


if __name__ == '__main__':
    sys.exit(run(sys.argv[1] if len(sys.argv) > 1 else 'macstack'))
