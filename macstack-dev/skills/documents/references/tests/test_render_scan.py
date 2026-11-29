# -*- coding: utf-8 -*-
"""`scan_tests` counts coverage over ONE tree, not over all that lie inside it.

The defect this file was written for (measured 2026-08-27 on a live project): in
`.claude/worktrees/` lay four agent worktrees, full checkouts of the same
repository. The scanner walked them on a par with the working tree, and lines of this kind
ended up in `TEST-CASES.md`

    - `X-01` Task feed … — `.claude/worktrees/agent-a52f8dda…/tests/e2e/panels.e2e.spec.ts`

This is a document the customer reads as a readiness report. Worse than
an ugly path: a case could turn out "verified" by a test from SOMEONE ELSE'S branch, which
is not merged and perhaps never will be.

The second case is the same in nature and is not caught by a list of names: a checkout placed
inside the project by hand. So there are two checks: by directory name and by the presence of a
nested `.git`.
"""
import io
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import render  # noqa: E402


def _spec(path, body):
    os.makedirs(os.path.dirname(path))
    with io.open(path, 'w', encoding='utf-8') as f:
        f.write(body)


class ScanTestsSkipsNestedCheckouts(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='macstack-scan-')
        _spec(os.path.join(self.root, 'tests', 'a.spec.ts'),
              u"it('the real tree proves this (C-01)', () => {})\n")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_the_working_tree_is_counted(self):
        hits = render.scan_tests(self.root)
        self.assertIn('C-01', hits)

    def test_a_worktree_under_dot_claude_is_not(self):
        _spec(os.path.join(self.root, '.claude', 'worktrees', 'agent-x', 'tests', 'b.spec.ts'),
              u"it('a branch nobody merged (C-02)', () => {})\n")
        hits = render.scan_tests(self.root)
        self.assertIn('C-01', hits)
        self.assertNotIn('C-02', hits, u'тест из worktree агента попал в покрытие')

    def test_a_worktree_under_dot_codex_is_not(self):
        _spec(os.path.join(self.root, '.codex', 'worktrees', '1543', 'tests', 'c.spec.ts'),
              u"it('another tool branch (C-03)', () => {})\n")
        self.assertNotIn('C-03', render.scan_tests(self.root))

    def test_any_nested_checkout_is_not_however_it_is_named(self):
        # Neither `.claude` nor `.codex` is an ordinary name. Only the nested `.git` catches it.
        nested = os.path.join(self.root, 'vendor', 'copy-of-the-repo')
        _spec(os.path.join(nested, 'tests', 'd.spec.ts'),
              u"it('a checkout somebody dropped in (C-04)', () => {})\n")
        os.makedirs(os.path.join(nested, '.git'))
        self.assertNotIn('C-04', render.scan_tests(self.root))

    def test_an_ordinary_vendor_directory_is_still_counted(self):
        # The other side: we exclude checkouts, not everything. Without this case
        # the previous three are green on a scanner that counts nothing.
        _spec(os.path.join(self.root, 'packages', 'ui', 'tests', 'e.spec.ts'),
              u"it('an ordinary workspace package (C-05)', () => {})\n")
        self.assertIn('C-05', render.scan_tests(self.root))


if __name__ == '__main__':
    unittest.main(verbosity=2)
