# -*- coding: utf-8 -*-
"""Moving ids to the new form renames what is declared and NOTHING else.

There are two ways to do this migration wrongly, and both were measured on a live project:

1. **A blind regex.** `^[A-Z]-\\d{2}$` matches more than our cases. On
   a live project the ids of SOMEONE ELSE'S document are written in the same form: the customer's German
   technical specification (`E-05`, `A-08`, `NF-07`). By renaming them we would have
   broken the reference to a paper we do not own, and silently.

2. **Forgetting the immutable.** The first version of the script compared the path with the start of
   the string, but `inbox/` and `history/handoffs/` lie INSIDE `macstack/`, so the check
   never fired. The difference was measured: 9041 replacements against 2964. Two thirds
   of all matches sat in packages already sent to the customer, where an id is what
   he read, and rewriting them retroactively means putting his
   copy out of sync with ours without a trace.
"""
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), 'migrate_ids.py')
sys.path.insert(0, os.path.dirname(HERE))
import i18n                                                    # noqa: E402


def write(path, text):
    d = os.path.dirname(path)
    if not os.path.isdir(d):
        os.makedirs(d)
    with io.open(path, 'w', encoding='utf-8') as f:
        f.write(text)


def read(path):
    return io.open(path, encoding='utf-8').read()


class MigrateIds(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='macstack-migrate-')
        ms = os.path.join(self.root, 'macstack')
        write(os.path.join(ms, 'client', 'USER-CASES.md'),
              u'### C-14 · Сообщить о проблеме\n\n### T-19 · Инвентаризация склада\n')
        write(os.path.join(ms, 'client', 'OPEN-QUESTIONS.md'),
              u'### A27 · Роли на смене\n\n### A2 · Реквизиты\n\n### B1 · Отложенное\n')
        write(os.path.join(ms, 'history', 'TASKS.md'),
              u'Закрывает `C-14`. Заблокирована `A27`. Задача M15-T11.\n')
        write(os.path.join(self.root, 'tests', 'a.spec.ts'),
              u"it('делает своё дело (C-14)', () => {})\n")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def run_script(self, *args):
        return subprocess.check_output(
            [sys.executable, SCRIPT, self.root] + list(args),
            stderr=subprocess.STDOUT).decode('utf-8')

    def test_declared_ids_are_renamed_everywhere_they_are_cited(self):
        self.run_script('--apply')
        tasks = read(os.path.join(self.root, 'macstack', 'history', 'TASKS.md'))
        self.assertIn('CC-14', tasks)
        self.assertIn('QA27', tasks)
        self.assertIn('M15-T11', tasks, u'задача не должна меняться — M это веха')
        self.assertIn('(CC-14)', read(os.path.join(self.root, 'tests', 'a.spec.ts')))

    def test_both_a_short_and_a_long_id_sharing_a_prefix_survive(self):
        # `A2` and `A27` are both declared. The danger is that the short one eats the prefix
        # of the long one. It is checked on a text where BOTH stand: had it eaten, instead of
        # `QA2` and `QA27` we would get `QA2` and `QA2` with a dangling seven.
        p = os.path.join(self.root, 'macstack', 'history', 'DECISIONS.md')
        write(p, u'Вопрос A2 про реквизиты и вопрос A27 про роли.\n')
        self.run_script('--apply')
        got = read(p)
        self.assertIn(u'Вопрос QA2 про реквизиты', got)
        self.assertIn(u'вопрос QA27 про роли', got)

    def test_a_lookalike_from_someone_elses_document_is_left_alone(self):
        # Exactly that form, but NOT declared by a heading in USER-CASES.md.
        p = os.path.join(self.root, 'macstack', 'history', 'DECISIONS.md')
        write(p, u'По §14 UStG, требования `E-05`, `A-08` и `NF-07` из ТЗ заказчика.\n')
        self.run_script('--apply')
        kept = read(p)
        for foreign in (u'E-05', u'A-08', u'NF-07'):
            self.assertIn(foreign, kept)
        self.assertNotIn(u'CE-05', kept)
        self.assertNotIn(u'CA-08', kept)

    def test_material_already_sent_to_the_client_is_never_rewritten(self):
        sent = os.path.join(self.root, 'macstack', 'history', 'handoffs', 'p.html')
        raw = os.path.join(self.root, 'macstack', 'inbox', 'brief.md')
        write(sent, u'<p>Кейс C-14, вопрос A27</p>\n')
        write(raw, u'Кейс C-14 из письма клиента\n')
        self.run_script('--apply')
        self.assertIn(u'C-14', read(sent))
        self.assertNotIn(u'CC-14', read(sent))
        self.assertIn(u'C-14', read(raw))
        self.assertNotIn(u'CC-14', read(raw))

    def test_an_open_item_id_is_left_alone_outside_macstack(self):
        """`A4` outside macstack/ is a page size, not a question for the customer.

        Measured on a live project: `<Page size="A4">` in the invoice generator and
        `export const A4 = {width: 595.28, …}` in a test helper. Had we renamed
        either of them, we would have silently broken PDF output: the type does not object, the string
        simply stops being a known paper format.
        """
        pdf = os.path.join(self.root, 'src', 'InvoiceDocument.tsx')
        write(pdf, u'export const A4 = { width: 595.28 }\n<Page size="A4" />\n// см. вопрос A2\n')
        self.run_script('--apply')
        got = read(pdf)
        self.assertIn(u'size="A4"', got)
        self.assertIn(u'const A4 =', got)
        self.assertNotIn(u'QA4', got)
        self.assertNotIn(u'QA2', got, u'вне macstack/ вопросы не трогаются вовсе')

    def test_a_case_id_is_renamed_even_outside_macstack(self):
        """A case that carries a hyphen is a peculiar form and gives no collisions.

        The other side of the previous case: without it "do not touch outside macstack" is
        green on a script that touches nothing.
        """
        src = os.path.join(self.root, 'src', 'notes.ts')
        write(src, u"// закрывает C-14\nconst msg = 'Beleg unverändert (T-19).'\n")
        self.run_script('--apply')
        got = read(src)
        self.assertIn(u'CC-14', got)
        self.assertIn(u'CT-19', got)

    def test_role_globs_in_the_spec_follow_the_cases(self):
        """`roles[].cases` is a `C-*` template, not an id, and the id regex does not see it.

        Without this fix the lint after migration reports "cases C-* belong to
        no role" and "glob 'C-*' matches no heading": the role
        silently loses its cases, while the documents look sound.
        """
        spec = os.path.join(self.root, 'macstack', 'macstack.json')
        write(spec, u'{"roles": [{"id": "customer", "cases": ["C-*"]},'
                    u' {"id": "team", "cases": ["T-*"]}]}\n')
        self.run_script('--apply')
        got = read(spec)
        self.assertIn(u'"CC-*"', got)
        self.assertIn(u'"CT-*"', got)

    def test_showing_changes_nothing(self):
        before = read(os.path.join(self.root, 'macstack', 'history', 'TASKS.md'))
        out = self.run_script()
        self.assertIn(u'--apply', out)
        self.assertEqual(before, read(os.path.join(self.root, 'macstack', 'history', 'TASKS.md')))

    def test_running_twice_does_not_double_the_prefix(self):
        self.run_script('--apply')
        again = self.run_script('--apply')
        # zero replacements with a non-empty map; the text comes from the catalogue, in the
        # language the script resolves for this project
        want = i18n.msg(i18n.doc_lang(os.path.join(self.root, 'macstack')), 'mig_nothing_left')
        self.assertIn(want, again)
        tasks = read(os.path.join(self.root, 'macstack', 'history', 'TASKS.md'))
        self.assertIn('CC-14', tasks)
        self.assertNotIn('CCC-14', tasks)
        self.assertNotIn('QQA27', tasks)


if __name__ == '__main__':
    unittest.main(verbosity=2)
