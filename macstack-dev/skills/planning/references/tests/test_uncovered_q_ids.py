# -*- coding: utf-8 -*-
"""`uncovered.py` recognises an open question in the form `QA5`, not only `A5`.

Run: python3 skills/planning/references/tests/test_uncovered_q_ids.py

The report splits cases without a plan into "work" and "waiting for the client's answer". The second group is
the cases whose text names a still-open `A<n>` from OPEN-QUESTIONS.md: no task is created for
them until the answer arrives (owner's decision of 2026-08-27).

The pattern `\\b([AB]\\d+)\\b` does not see `QA5`: there is no word boundary between `Q` and `A`, and the
heading `### QA5 · …` itself did not pass `OPEN_ID.match`. After `migrate_ids.py`, which
rewrites `A5` to `QA5`, no case was counted as waiting any more, and the whole "waiting for client" list
slid into "work": the report, in the same words, proposed creating tasks
that must not be written.

Here too is the reverse case: a closed (struck-through) question in the new form blocks
nothing, just as in the old one.
"""
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), 'uncovered.py')


def write(path, text):
    d = os.path.dirname(path)
    if not os.path.isdir(d):
        os.makedirs(d)
    with io.open(path, 'w', encoding='utf-8') as fh:
        fh.write(text)


CASES = u'''<!-- macstack:doc=user_cases lang=en version=1.0 -->
# User cases

## Roles

<!-- macstack:ref=cases[id=CA-01] -->
### CA-01 · Pay an invoice

- **Priority:** critical

**Done if:**
- The invoice is paid once {waits} is answered.

<!-- macstack:ref=cases[id=CA-02] -->
### CA-02 · A plain case

- **Priority:** critical

**Done if:**
- Something works.
'''

QUESTIONS = u'''<!-- macstack:doc=open_questions lang=en version=1.0 -->
# Open questions

## Client inputs

### {heading}

- **Asked on:** 2026-09-01
- **Goes to:** client
'''

TASKS = u'''<!-- macstack:doc=tasks lang=en version=1.0 -->
# Tasks

## Tasks
'''


class Uncovered(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='macstack-uncovered-')
        self.ms = os.path.join(self.root, 'macstack')
        write(os.path.join(self.ms, 'macstack.json'), u'{"docs": {"language": "en"}}')
        write(os.path.join(self.ms, 'history', 'TASKS.md'), TASKS)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def report(self, waits, heading):
        write(os.path.join(self.ms, 'client', 'USER-CASES.md'),
              CASES.format(waits=waits))
        write(os.path.join(self.ms, 'client', 'OPEN-QUESTIONS.md'),
              QUESTIONS.format(heading=heading))
        return subprocess.check_output(
            [sys.executable, SCRIPT, self.ms], stderr=subprocess.STDOUT).decode('utf-8')

    def awaiting(self, out):
        m = re.search(r'awaiting the client, NOT a task: (\d+)', out)
        self.assertIsNotNone(m, out)
        return int(m.group(1))

    def test_the_legacy_form_blocks_the_case(self):
        # The anchor case: without it "and in the new form zero" could mean "zero everywhere".
        out = self.report('A5', 'A5 · Which provider')
        self.assertEqual(self.awaiting(out), 1, out)

    def test_the_q_form_blocks_the_case_too(self):
        out = self.report('QA5', 'QA5 · Which provider')
        self.assertEqual(self.awaiting(out), 1, out)
        self.assertRegex(out, r'CA-01.*QA5')

    def test_a_struck_q_question_blocks_nothing(self):
        out = self.report('QA5', '~~QA5~~ · CLOSED D1, 2026-09-02')
        self.assertEqual(self.awaiting(out), 0, out)

    def test_a_question_nobody_cites_blocks_nothing(self):
        out = self.report('QA9', 'QA5 · Which provider')
        self.assertEqual(self.awaiting(out), 0, out)


if __name__ == '__main__':
    unittest.main(verbosity=2)
