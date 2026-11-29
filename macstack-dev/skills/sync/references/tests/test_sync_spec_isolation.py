# -*- coding: utf-8 -*-
"""`sync-spec.py` writes nothing into `roles[].isolation` except a string the schema knows.

Run: python3 skills/sync/references/tests/test_sync_spec_isolation.py

The document contract declared the `isolation` field boolean (the Russian label "Does not see others': yes/no"),
while the schema (`roles[].isolation`) says STRING: "Tenant isolation
(e.g.: by the company field)". A live specification carries strings ("own records only (entries via
own Einsätze)"), the seed (`seed.py`) writes that string into the document as it is, and the reader, meeting
the Russian "yes" in a document, returns `True`. `--apply` would write `True` as JSON `true` into a field where the schema
requires a string: the file is written, there is no error, the schema rejects it on the next read.

The rule, as for the gate: a divergence may always be shown, only a value the schema
permits may be written. A boolean yes/no carries no description of isolation, therefore:

  * Russian "yes" and a non-empty string in the spec: agreement, no divergence;
  * Russian "yes", and the spec has no isolation: a divergence in the report, nothing to write;
  * Russian "no", and the spec describes isolation: a divergence in the report, not written;
  * a string in the document (in Latin script): written as is, as before.

What is permitted is read from the schema, not from a list in the test.
"""
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REF = os.path.dirname(HERE)
SKILLS = os.path.dirname(os.path.dirname(REF))
SCHEMA = os.path.join(SKILLS, 'lint', 'references', 'macstack.schema.json')
CONTRACT = os.path.join(SKILLS, 'documents', 'references', 'doc-contracts.json')


def load_sync_spec():
    spec = importlib.util.spec_from_file_location('sync_spec', os.path.join(REF, 'sync-spec.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ss = load_sync_spec()


def load(path):
    with io.open(path, encoding='utf-8') as fh:
        return json.load(fh)


def schema_isolation():
    return load(SCHEMA)['properties']['roles']['items']['properties']['isolation']


def doc_role(isolation):
    return {'id': 'ops', 'name': 'Operations', 'cases': None, 'sees': None, 'can': None,
            'isolation': isolation}


def changes(doc_isolation, spec_isolation):
    role = {'id': 'ops', 'name': 'Operations'}
    if spec_isolation is not None:
        role['isolation'] = spec_isolation
    _add, _gone, changed = ss.compare_roles([doc_role(doc_isolation)], [role])
    return [c for c in changed if c['field'] == 'isolation'], role


class BooleanAnswers(unittest.TestCase):
    def test_the_schema_wants_a_string(self):
        # the anchor fact: without it "we write only a string" would be somebody's opinion
        self.assertEqual(schema_isolation()['type'], 'string')

    def test_yes_agrees_with_a_described_isolation(self):
        got, _ = changes(True, 'own records only')
        self.assertEqual(got, [], 'да + описанная изоляция — не расхождение')

    def test_yes_over_no_isolation_is_reported_and_not_applied(self):
        got, _ = changes(True, None)
        self.assertEqual(len(got), 1)
        self.assertFalse(got[0]['appliable'], '`true` записался бы в строковое поле')
        self.assertIsNone(got[0]['apply'])

    def test_no_over_a_described_isolation_is_reported_and_not_applied(self):
        got, _ = changes(False, 'own records only')
        self.assertEqual(len(got), 1)
        self.assertFalse(got[0]['appliable'])

    def test_no_over_no_isolation_agrees(self):
        got, _ = changes(False, None)
        self.assertEqual(got, [])


class StringAnswers(unittest.TestCase):
    def test_a_latin_string_is_applied_as_a_string(self):
        got, role = changes('own records only', 'by company')
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0]['appliable'])
        got[0]['apply']()
        self.assertEqual(role['isolation'], 'own records only')
        self.assertIsInstance(role['isolation'], str)

    def test_a_string_in_the_documents_own_script_is_not_applied(self):
        got, _ = changes(u'только свои записи', 'by company')
        self.assertEqual(len(got), 1)
        self.assertFalse(got[0]['appliable'], 'macstack.json всегда латиница')

    def test_a_list_is_not_a_string(self):
        got, _ = changes(['own', 'records'], 'by company')
        self.assertEqual(len(got), 1)
        self.assertFalse(got[0]['appliable'])

    def test_an_appliable_isolation_is_always_what_the_schema_allows(self):
        # a shared lock: whatever comes from the document, what is written is a schema string
        allowed = {'string': str}[schema_isolation()['type']]
        for dv in (True, False, 'x', u'ы', ['a', 'b'], '', None, 3):
            got, _ = changes(dv, 'by company')
            for c in got:
                if c['appliable']:
                    self.assertIsInstance(c['want'], allowed, repr(dv))


class ContractAgreesWithTheSchema(unittest.TestCase):
    def test_the_contract_does_not_call_isolation_a_boolean(self):
        kind = {'string': 'text'}[schema_isolation()['type']]
        self.assertEqual(load(CONTRACT)['fields']['isolation']['type'], kind)


SPEC = {
    'macstack': '1.0', 'name': 'iso', 'version': '0.1.0', 'description': 'x',
    'docs': {'language': 'en'},
    'roles': [{'id': 'ops', 'name': 'Operations', 'isolation': 'by company'}],
    'processes': [], 'triggers': [],
}

AUTOMATION = u"""<!-- macstack:doc=automation lang=en version=1.0 -->
# Automation

## Roles

<!-- macstack:ref=roles[id=ops] -->
### Operations — `ops`

- **Sees nothing else:** {value}

## Tasks

## Triggers
"""


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='macstack-iso-')

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def run_apply(self, spec, written):
        sp = os.path.join(self.root, 'macstack.json')
        with io.open(sp, 'w', encoding='utf-8') as fh:
            json.dump(spec, fh, indent=2)
        os.makedirs(os.path.join(self.root, 'client'))
        with io.open(os.path.join(self.root, 'client', 'AUTOMATION.md'), 'w',
                     encoding='utf-8') as fh:
            fh.write(AUTOMATION.format(value=written))
        subprocess.check_output([sys.executable, os.path.join(REF, 'sync-spec.py'),
                                 self.root, '--apply'], stderr=subprocess.STDOUT)
        return load(sp)

    def test_apply_never_turns_isolation_into_a_boolean(self):
        for written in ('yes', 'no'):
            shutil.rmtree(self.root)
            self.root = tempfile.mkdtemp(prefix='macstack-iso-')
            out = self.run_apply(dict(SPEC), written)
            iso = out['roles'][0].get('isolation')
            self.assertIsInstance(iso, str, '%s -> %r' % (written, iso))

    def test_the_spec_stays_schema_valid(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest('jsonschema is not installed')
        schema = load(SCHEMA)
        cls = jsonschema.validators.validator_for(schema)
        for written in ('yes', 'own records only'):
            shutil.rmtree(self.root)
            self.root = tempfile.mkdtemp(prefix='macstack-iso-')
            out = self.run_apply(dict(SPEC), written)
            errors = [e.message for e in cls(schema).iter_errors(out)]
            self.assertEqual(errors, [], written)


if __name__ == '__main__':
    unittest.main(verbosity=2)
