#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The package is the only artifact of this plugin that is EXECUTED at the reader's.

Run: python3 skills/client-package/references/tests/test_package.py

Why these tests appeared only on 2026-08-27. Before them `client-package` had no
checks at all, and the "Collect my answers" button (a Russian label in the page) did not work IN ANY package for
the whole life of the plugin: the script read `PKG_DATE` and `COUNTED`, which the builder
never emitted, and `save()` died with a `ReferenceError` on its very first line,
before anything reached the field. The `#cnt` element, where the number of collected
answers is written, did not exist in the markup at all.

It went unnoticed because an exception in a click handler is invisible to the person who clicked: the field
just stays empty. In the journal this looked like "the client does not answer"
(thirteen packages issued and zero answers) and was recorded exactly so.

**Hence the rule these tests hold: a page that contains a script
is checked by executing it, not by reading it.** Everything checked earlier worked with
the page's text: counted items, looked for leaks, reconciled markup. No
check asked whether the script would run.

There are no dependencies; the plugin deliberately uses none. The defect class ("the script
reads what the page does not declare") is caught statically and completely. A run in a
real browser exists in `test_button_browser.py`; it is skipped where
Playwright is not installed, so it cannot become a dependency.
"""
import io, json, os, re, shutil, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REF = os.path.dirname(HERE)
sys.path.insert(0, REF)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(REF)),
                                'documents', 'references'))
import package as pk                                              # noqa: E402
import i18n                                                       # noqa: E402

CORPUS = os.path.join(os.path.dirname(os.path.dirname(REF)),
                      'documents', 'references', 'tests', 'corpus')

# Identifiers the script may read without declaring them: the browser provides them.
BROWSER = {
    'JSON', 'Math', 'Date', 'Object', 'Array', 'String', 'Number', 'Boolean',
    'RegExp', 'Promise', 'Error', 'NaN', 'Infinity',
}


def build_root():
    """A minimal `macstack/` from the shared corpus of documents.

    There is one corpus for the whole plugin: a second set of sample documents would diverge
    from the first, and would diverge silently.
    """
    root = tempfile.mkdtemp(prefix='macstack-pkg-')
    os.makedirs(os.path.join(root, 'client'))
    os.makedirs(os.path.join(root, 'history', 'handoffs'))
    for f in os.listdir(CORPUS):
        if f.endswith('.md') and f != 'README.md':
            shutil.copy(os.path.join(CORPUS, f), os.path.join(root, 'client', f))
    io.open(os.path.join(root, 'macstack.json'), 'w', encoding='utf-8').write(
        json.dumps({'name': 'bike-rental',
                    'identity': {'title': 'Прокат велосипедов'},
                    'docs': {'language': 'ru', 'files': {
                        'user_cases': {'version': '1.0'},
                        'open_questions': {'version': '1.0'},
                        'ux_ui': {'version': '1.0'},
                        'automation': {'version': '1.0'},
                        'overview': {'version': '1.0'},
                        'handbook': {'version': '1.0'}}}},
                   ensure_ascii=False, indent=2))
    io.open(os.path.join(root, 'history', 'ledger.jsonl'), 'w',
            encoding='utf-8').write('')
    return root


class PageScript(unittest.TestCase):
    """The page's script must RUN, not merely be present."""

    @classmethod
    def setUpClass(cls):
        cls.root = build_root()
        cls.page, _, cls.counted, _ = pk.build(cls.root, '2026-01-02', 'x')
        cls.art, _, _, _ = pk.build(cls.root, '2026-01-02', 'x', artifact=True)
        cls.js = re.search(r'<script>(.*?)</script>', cls.page, re.S).group(1)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def test_every_constant_the_script_reads_is_declared(self):
        """THIS is the very defect: `PKG_DATE` was read and never declared.

        The plugin's convention is that an inserted constant is written in CAPITALS. We check
        every such one, not a list of known ones: a list would have to be remembered, and
        the next forgotten constant would pass silently, exactly like this one.
        """
        used = set(re.findall(r'\b([A-Z][A-Z0-9_]{2,})\b', self.js)) - BROWSER
        declared = set(re.findall(r'\bvar\s+([A-Z][A-Z0-9_]{2,})\s*=', self.js))
        declared |= set(re.findall(r',\s*([A-Z][A-Z0-9_]{2,})\s*=', self.js))
        self.assertEqual(used - declared, set(),
                         'скрипт читает необъявленное — нажатие упадёт на '
                         'ReferenceError и не покажет ничего')

    def test_every_element_the_script_looks_up_exists(self):
        """`#cnt` was looked up and was not in the markup. Silently: the lookup returned null."""
        want = set(re.findall(r"getElementById\('([^']+)'\)", self.js))
        want |= set(re.findall(r"querySelector\('#([^']+)'\)", self.js))
        self.assertTrue(want, 'скрипт не ищет ни одного элемента — проверка мертва')
        for i in sorted(want):
            self.assertIn('id="%s"' % i, self.page,
                          'скрипт ищет #%s, а страница его не содержит' % i)

    def test_button_is_bound_from_script_not_by_attribute(self):
        """An inline `onclick` is forbidden by a security policy stricter than the one
        under which the script itself still runs, and the button is silent with no message."""
        self.assertIn("addEventListener('click'", self.js)
        markup = re.sub(r'<script>.*?</script>', '', self.page, flags=re.S)
        self.assertNotIn('onclick=', markup)

    def test_collect_reads_the_sections_the_page_actually_writes(self):
        """The script's selector and the markup are two descriptions of one thing, and they diverge.

        Last time they diverged during the move to cards: the script kept
        asking for `tr[data-id]` and collected zero answers, because an empty
        list is also a list.
        """
        sel = re.search(r"querySelectorAll\('([^']+)'\)", self.js).group(1)
        tag = sel.split('.')[0] or 'section'
        cls = re.search(r'\.([a-z-]+)', sel).group(1)
        self.assertRegex(self.page, r'<%s class="%s[^"]*"[^>]*data-id=' % (tag, cls),
                         'скрипт ищет «%s», а страница пишет другое' % sel)

    def test_script_is_valid_javascript(self):
        """A syntax error breaks the whole script, and just as silently.

        Skipped where there is no `node`: this is the one check that
        needs an outside executor, and making it a dependency of the plugin for
        its sake is not allowed. Everything else in this file is pure Python.
        """
        node = shutil.which('node')
        if not node:
            self.skipTest('node не установлен')
        d = tempfile.mkdtemp()
        try:
            f = os.path.join(d, 's.js')
            io.open(f, 'w', encoding='utf-8').write(self.js)
            r = subprocess.run([node, '--check', f], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_artifact_is_a_body_and_the_file_is_a_page(self):
        """The artifact body cannot be opened in a browser and cannot be given to the client."""
        for t in ('<!doctype', '<html', '<body>'):
            self.assertNotIn(t, self.art.lower(), 'в теле артефакта есть %s' % t)
        self.assertIn('<!doctype html>', self.page.lower())
        self.assertIn('<title>', self.art, 'без <title> артефакт безымянный')
        # The script and the button must be in BOTH: the client answers on the page too.
        for doc, what in ((self.page, 'файл'), (self.art, 'артефакт')):
            self.assertIn('id="go"', doc, '%s без кнопки' % what)
            self.assertIn('<script>', doc, '%s без скрипта' % what)


class Selection(unittest.TestCase):
    """`--only` / `--skip` split the package without losing or doubling anything."""

    @classmethod
    def setUpClass(cls):
        cls.root = build_root()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def test_split_partitions_the_package(self):
        _, _, whole, _ = pk.build(self.root, '2026-01-02', 'x')
        _, _, without, _ = pk.build(self.root, '2026-01-02', 'x', skip='questions')
        _, _, only, _ = pk.build(self.root, '2026-01-02', 'x', only='questions')
        self.assertEqual(whole, without + only,
                         'раздел потерян или посчитан дважды')

    def test_one_section_package_names_itself_after_that_section(self):
        doc, _, _, _ = pk.build(self.root, '2026-01-02', 'x', artifact=True,
                                only='questions')
        title = re.search(r'<title>(.*?)</title>', doc).group(1)
        h1 = re.search(r'<h1>(.*?)</h1>', doc).group(1)
        self.assertIn('Вопросы', title)
        self.assertEqual(h1, 'Вопросы к вам')
        self.assertEqual(doc.count('<h2>'), 0, 'заголовок раздела задвоен с <h1>')

    def test_questions_are_what_the_client_owes_not_what_we_deferred(self):
        """§B dropped out only because its headings are typed with a dash."""
        doc, _, _, _ = pk.build(self.root, '2026-01-02', 'x', artifact=True,
                                only='questions')
        ids = re.findall(r'data-id="([^"]+)"', doc)
        self.assertTrue(ids, 'раздел вопросов пуст — проверка ничего не значит')
        self.assertEqual([i for i in ids if i.startswith('B')], [],
                         'наша отложенная работа ушла клиенту вопросом')

    def test_unknown_section_is_refused(self):
        for bad in ('question', 'screens,nonsense'):
            with self.assertRaises(SystemExit):
                pk.build(self.root, '2026-01-02', 'x', only=bad)

    def test_scaffolder_prompt_is_not_content(self):
        """An unfilled HANDBOOK: headings with a request addressed to US."""
        doc, _, _, data = pk.build(self.root, '2026-01-02', 'x')
        self.assertNotIn('Опишите шаги', doc)
        self.assertNotIn('handbook', [k for k, v in data if v])


class Cli(unittest.TestCase):
    def test_unknown_flag_is_refused_not_ignored(self):
        """The shell glued the arguments into one: no flag was recognised, and the package
        was built by default, recording itself in the journal as a round that took place."""
        root = build_root()
        try:
            for argv in (['--slugg', 'x'], ['--slug x --only questions']):
                r = subprocess.run([sys.executable, os.path.join(REF, 'package.py'),
                                    root] + argv, capture_output=True, text=True)
                self.assertEqual(r.returncode, 2, argv)
                # the fixture project is Russian (docs.language = ru), so the refusal is too
                self.assertIn(i18n.msg('ru', 'pkg_unknown_flag', flags='').strip(),
                              r.stdout + r.stderr)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_record_url_writes_the_ledger_row(self):
        """The artifact URL is entered by a command, not by editing the JSONL by hand."""
        root = build_root()
        try:
            subprocess.run([sys.executable, os.path.join(REF, 'package.py'), root,
                            '--slug', 'p', '--artifact'], capture_output=True)
            r = subprocess.run([sys.executable, os.path.join(REF, 'package.py'), root,
                                '--record-url', 'https://example.invalid/a',
                                '--handoff', '%s-p-artifact.html' % pk._today(root)],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            rows = [json.loads(l) for l in
                    io.open(os.path.join(root, 'history', 'ledger.jsonl'),
                            encoding='utf-8').read().splitlines() if l.strip()]
            urls = [x.get('url') for x in rows if x.get('kind') == 'handoff']
            self.assertIn('https://example.invalid/a', urls)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_answers_from_the_button_are_readable_back(self):
        """Both halves of the loop, in one check: the format the button prints
        must be parseable by `--read`. Before, only intention linked them."""
        root = build_root()
        try:
            payload = {'package': 'x', 'date': '2026-01-02', 'answers': [
                {'id': 'A1', 'answer': 'ok', 'comment': ''},
                {'id': 'A2', 'answer': 'no', 'comment': 'не так'},
                {'id': 'A3', 'answer': '', 'comment': 'ответим позже'}]}
            p = os.path.join(root, 'answers.json')
            io.open(p, 'w', encoding='utf-8').write(
                json.dumps(payload, ensure_ascii=False))
            rows = pk.read_answers(root, p)
            self.assertEqual(len(rows), 3)
            self.assertEqual([r['verdict'] for r in rows], ['ok', 'no', ''])
            self.assertEqual(rows[2]['why'], 'ответим позже')
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
