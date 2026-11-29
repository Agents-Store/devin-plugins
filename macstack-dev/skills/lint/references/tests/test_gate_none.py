# -*- coding: utf-8 -*-
"""`gate: none` is never written; a written one is a warning with a fix.

Run: python3 skills/lint/references/tests/test_gate_none.py

Owner's decision (2026-10-04). In the schema `human.gate` is `approve | input | review |
execute`, and `none` is not there and never will be: a task that only starts a workflow has
no `human` block at all, and a `human` block means there is a human in the chain. The document
contract nevertheless allowed `none` ("nobody's"), `migrate.py` wrote it on every task with an
empty gate cell, and rule 12.22 raised an ERROR for such a document, though the one at fault was not the
document's author but the tool that created the document.

Now:

  * `none` is removed from the contract's `fields.gate.enum`; the contract's list of gates matches
    the schema's `human.gate` (the schema is the canon, so the test reads it, not a list);
  * a document in which `gate: none` already stands gets a 12.22 WARNING
    with a fix, not an error: existing files must not be broken because of someone else's mistake;
  * a mismatch of the gate with a real value is still an error (a guard test), as is
    a task that is in the spec and not named in the document.
"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
LINT = os.path.dirname(HERE)
DOCS = os.path.normpath(os.path.join(LINT, '..', '..', 'documents', 'references'))
sys.path.insert(0, LINT)
import lint_folder as lf                                       # noqa: E402


def load(path):
    with io.open(path, encoding='utf-8') as fh:
        return json.load(fh)


CONTRACT = load(os.path.join(DOCS, 'doc-contracts.json'))
SCHEMA = load(os.path.join(LINT, 'macstack.schema.json'))


def write(path, text):
    d = os.path.dirname(path)
    if not os.path.isdir(d):
        os.makedirs(d)
    with io.open(path, 'w', encoding='utf-8') as fh:
        fh.write(text)


SPEC = {
    'docs': {'language': 'en'},
    'roles': [{'id': 'ops', 'name': 'Operations'}],
    'workflows': [{'id': 'wf-x', 'name': 'X', 'engine': 'script'}],
    'processes': [{'id': 'support', 'name': 'Support', 'type': 'operations', 'tasks': [
        {'id': 'approve-refund', 'name': 'Approve a refund',
         'human': {'role': 'ops', 'gate': 'approve'}},
        {'id': 'send-digest', 'name': 'Send the digest', 'workflow': 'wf-x'}]}],
    'triggers': [],
}


def automation(tasks):
    """AUTOMATION.md v3: a role, a process and the listed tasks. tasks = [(id, role, gate)]."""
    out = ['<!-- macstack:doc=automation lang=en version=1.0 -->', '# Automation', '',
           '## Roles', '',
           '<!-- macstack:ref=roles[id=ops] -->', '### Operations — `ops`', '',
           '## Tasks', '',
           '<!-- macstack:ref=processes[id=support] -->', '### Support — `support`', '']
    for tid, role, gate in tasks:
        out += ['<!-- macstack:ref=processes[id=support].tasks[id=%s] -->' % tid,
                '#### Task %s — `%s`' % (tid, tid), '',
                '- **Who does it:** `%s`' % role,
                '- **What the person must do:** %s' % gate, '',
                '**What happens:**', 'Something.', '']
    out += ['## Triggers', '']
    return '\n'.join(out)


class Folder(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='macstack-gate-')
        write(os.path.join(self.root, 'macstack.json'), json.dumps(SPEC))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def doc(self, tasks):
        write(os.path.join(self.root, 'client', 'AUTOMATION.md'), automation(tasks))

    def lint(self):
        found, _ = lf.run(self.root, only=['12.22'], warnings=True)
        self.assertIsNotNone(found, 'линтер не смог загрузить папку')
        return found


class GateNoneInADocument(Folder):
    def test_the_baseline_is_clean(self):
        self.doc([('approve-refund', 'ops', '`approve`')])
        self.assertEqual(self.lint(), [])

    def test_none_in_the_spec_too_does_not_advise_copying_none(self):
        # Spec `human.gate: none` is itself schema-invalid; "set it to 'none'" would
        # never clear the warning. The fix must point at the spec.
        spec = json.loads(json.dumps(SPEC))
        spec['processes'][0]['tasks'][0]['human']['gate'] = 'none'
        write(os.path.join(self.root, 'macstack.json'), json.dumps(spec))
        self.doc([('approve-refund', 'ops', '`none`')])
        found = self.lint()
        self.assertEqual([(f.rule, f.severity) for f in found], [('12.22', lf.WARNING)], found)
        self.assertNotIn("set it to 'none'", found[0].message)
        self.assertIn('macstack.json', found[0].message)

    def test_none_where_the_spec_has_a_real_gate_is_a_warning_naming_the_real_one(self):
        self.doc([('approve-refund', 'ops', '`none`')])
        found = self.lint()
        self.assertEqual([(f.rule, f.severity) for f in found], [('12.22', lf.WARNING)],
                         found)
        self.assertIn('approve', found[0].message)
        self.assertIn('approve-refund', found[0].message)

    def test_none_on_a_machine_task_is_a_warning_telling_to_remove_the_entry(self):
        # what the old seed wrote: a machine task with the gate none and a role
        self.doc([('approve-refund', 'ops', '`approve`'), ('send-digest', 'ops', '`none`')])
        found = self.lint()
        self.assertEqual([f.severity for f in found], [lf.WARNING], found)
        msg = found[0].message
        self.assertIn('send-digest', msg)
        self.assertIn('gate: none', msg)
        self.assertIn('remove', msg)
        self.assertIn('macstack.json', msg)

    def test_none_is_not_also_reported_as_an_error(self):
        self.doc([('approve-refund', 'ops', '`none`'), ('send-digest', 'ops', '`none`')])
        self.assertEqual([f.severity for f in self.lint()], [lf.WARNING] * 2)


class GuardsThatMustKeepFiring(Folder):
    def test_a_different_real_gate_is_still_an_error(self):
        self.doc([('approve-refund', 'ops', '`review`')])
        found = self.lint()
        self.assertEqual([f.severity for f in found], [lf.ERROR], found)
        self.assertIn('review', found[0].message)

    def test_a_machine_task_with_a_real_gate_is_still_an_error(self):
        self.doc([('approve-refund', 'ops', '`approve`'), ('send-digest', 'ops', '`input`')])
        found = self.lint()
        self.assertEqual([f.severity for f in found], [lf.ERROR], found)

    def test_a_human_task_missing_from_the_document_is_still_an_error(self):
        self.doc([])
        found = self.lint()
        self.assertEqual([f.severity for f in found], [lf.ERROR], found)
        self.assertIn('approve-refund', found[0].message)


class ContractAndSchemaAgree(unittest.TestCase):
    def test_none_is_not_a_gate(self):
        self.assertNotIn('none', CONTRACT['fields']['gate']['enum'])

    def test_the_contract_gates_are_the_schema_gates(self):
        human = (SCHEMA['properties']['processes']['items']['properties']['tasks']['items']
                 ['properties']['human'])
        schema_gates = set(human['properties']['gate']['enum'])
        self.assertNotIn('none', schema_gates)
        self.assertEqual(set(CONTRACT['fields']['gate']['enum']), schema_gates)

    def test_the_value_labels_name_no_none(self):
        labels = CONTRACT['fields']['gate'].get('value_label') or {}
        for lang, table in labels.items():
            self.assertNotIn('none', table, lang)


if __name__ == '__main__':
    unittest.main(verbosity=2)
