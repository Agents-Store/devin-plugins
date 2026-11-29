# -*- coding: utf-8 -*-
"""`reconcile.py` does not declare the cases `CX-`, `CS-`, `CZ-` orphans.

Run: python3 skills/sync/references/tests/test_reconcile_reserved.py

Three letters, `X` cross-cutting, `S` scenario, `Z` prohibition, are reserved and never given
to roles (`doc-contracts.json` -> id_spaces.case). In the two-letter form of a case id the
first letter is always `C`, and the kind letter stands before the hyphen: `CX-01`, `CS-01`, `CZ-01`.
The reconciliation took all of `c.split('-')[0]`, got `CX` and compared it with `('X', 'S', 'Z')`.
So every cross-cutting case, scenario and prohibition of a project moved to the new form
landed in the line "cases not covered by any roles[].cases", a hole that
cannot be closed: no role should own these cases.

The guard in the other direction: the case of a role nobody declared (`CT-01`) is still a
hole, otherwise the test would pass even on a reconciliation that is silent about everything.
"""
import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import reconcile                                               # noqa: E402


def write(path, text):
    d = os.path.dirname(path)
    if not os.path.isdir(d):
        os.makedirs(d)
    with io.open(path, 'w', encoding='utf-8') as fh:
        fh.write(text)


def cases_doc(*ids):
    out = ['<!-- macstack:doc=user_cases lang=en version=1.0 -->', '# User cases', '']
    for i in ids:
        out += ['### %s · Case %s' % (i, i), '', '- **Priority:** critical', '']
    return '\n'.join(out)


class Reconcile(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='macstack-reconcile-')

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def run_on(self, role_globs, *case_ids):
        write(os.path.join(self.root, 'macstack.json'), json.dumps({
            'docs': {'language': 'en'},
            'roles': [{'id': 'customer', 'name': 'Customer', 'cases': role_globs}],
            'lifecycle': {'needs_from_client': []}}))
        write(os.path.join(self.root, 'client', 'USER-CASES.md'), cases_doc(*case_ids))
        for name in ('AUTOMATION', 'UX-UI'):
            write(os.path.join(self.root, 'client', name + '.md'),
                  '<!-- macstack:doc=x lang=en version=1.0 -->\n# Doc\n')
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            reconcile.run(self.root)
        return buf.getvalue()

    def orphans(self, out):
        m = re.search(r'(\d+) cases are not covered by any roles\[\]\.cases: (.*)', out)
        return [x.strip() for x in m.group(2).split(',')] if m else []

    def reserved_count(self, out):
        m = re.search(r"nobody's by definition \(X/S/Z\) — (\d+)", out)
        self.assertIsNotNone(m, out)
        return int(m.group(1))

    def test_two_letter_reserved_cases_are_nobodys_by_definition(self):
        out = self.run_on(['CC-*'], 'CC-01', 'CX-01', 'CS-01', 'CZ-01')
        self.assertEqual(self.orphans(out), [], out)
        self.assertEqual(self.reserved_count(out), 3, out)

    def test_the_legacy_one_letter_forms_are_still_reserved(self):
        out = self.run_on(['C-*'], 'C-01', 'X-01', 'S-01', 'Z-01')
        self.assertEqual(self.orphans(out), [], out)
        self.assertEqual(self.reserved_count(out), 3, out)

    def test_a_case_of_an_undeclared_role_is_still_a_hole(self):
        out = self.run_on(['CC-*'], 'CC-01', 'CX-01', 'CT-01')
        self.assertEqual(self.orphans(out), ['CT-01'], out)
        self.assertEqual(self.reserved_count(out), 1, out)

    # A role and its cases do not migrate in one step: roles[].cases may still hold `A-*`
    # when USER-CASES.md already writes `CA-01`, and vice versa. That is one role, not an orphan.
    def test_a_legacy_role_glob_covers_a_migrated_case(self):
        out = self.run_on(['A-*'], 'CA-01')
        self.assertEqual(self.orphans(out), [], out)

    def test_a_migrated_role_glob_covers_a_legacy_case(self):
        out = self.run_on(['CA-*'], 'A-01')
        self.assertEqual(self.orphans(out), [], out)

    def test_mixed_forms_do_not_hide_a_different_role(self):
        out = self.run_on(['A-*'], 'CA-01', 'CB-01')
        self.assertEqual(self.orphans(out), ['CB-01'], out)


if __name__ == '__main__':
    unittest.main(verbosity=2)
