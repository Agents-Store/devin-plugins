# -*- coding: utf-8 -*-
"""`migrate.py` never writes `gate: none`.

Run: python3 skills/documents/references/tests/test_migrate_gate.py

Owner's decision (2026-10-04). An empty gate cell in the v1 table meant "there is no human
here": a machine task; such a task gets no "what is required of the human" item at all.
The schema has no `human.gate: none` and never will: a task that only
starts a workflow has no `human` block. `none` itself read as "nobody's", that is,
the opposite of what the row said, and a converter that did not know the word in the
cell quietly wrote it on every such task (33 of them on a live project).
"""
import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.dirname(HERE)
sys.path.insert(0, DOCS)
import migrate                                                 # noqa: E402

TASKS = u"""### Customer — `customer`

| Task | Starts | Gate | Workflow |
|---|---|---|---|
| Approve | — | approve | wf-a |
| Cleanup nightly | — | — | wf-b |
| Cleanup weekly | — | | wf-c |
| Odd | — | whatever | — |
"""



class GateNone(unittest.TestCase):
    def convert(self):
        _roles, tasks, _trig = migrate.convert_roles_tasks(TASKS, 'en', {})
        return dict((re.search(r'role_task=(\S+)', t).group(1), t) for t in tasks)

    def test_a_human_gate_is_written(self):
        tasks = self.convert()
        self.assertRegex(tasks['approve'], r'(?m)^gate: approve$')

    def test_a_task_without_a_human_gate_gets_no_gate_line(self):
        tasks = self.convert()
        for ident in ('cleanup-nightly', 'cleanup-weekly'):
            self.assertNotRegex(tasks[ident], r'(?m)^gate:', ident)

    def test_none_is_never_written(self):
        for text in self.convert().values():
            self.assertNotRegex(text, r'(?m)^gate:\s*none\b')

    def test_the_rest_of_the_row_survives(self):
        tasks = self.convert()
        self.assertRegex(tasks['cleanup-nightly'], r'(?m)^workflow: wf-b$')
        self.assertRegex(tasks['cleanup-nightly'], r'(?m)^role: customer$')

    def test_an_unrecognised_gate_word_is_not_guessed(self):
        # "whatever" is neither a gate nor empty: not `none`, not any other word.
        self.assertNotRegex(self.convert()['odd'], r'(?m)^gate:')

    def test_the_gate_table_has_no_none_in_it(self):
        self.assertNotIn('none', set(migrate.GATES.values()))


if __name__ == '__main__':
    unittest.main(verbosity=2)
