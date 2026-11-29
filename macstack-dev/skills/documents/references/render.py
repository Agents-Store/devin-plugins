#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Render the three GENERATED documents of a macstack/ folder. Three documents,
three different sources:

    generated/ARCHITECTURE.md   <- macstack.json                 how it is built
    generated/INDEX.md          <- client/*.md + TEST-CASES.md    the folder's own index
    README.md                   <- doc-contracts.json             the folder's own contract

Deterministic BY DESIGN. Lint rule 12.18 re-renders and compares, so a renderer whose
output varies between runs would make that rule permanently red. Everything here is a
pure function of its source: no timestamps in the body, no dict iteration that depends
on hash order (every grouping key is sorted explicitly before it is walked), no prose
invented at render time.

The ONE exception is the journal: those rows are human history and must survive a
rebuild. They are read back out of the existing file and carried forward. A new row is
appended only when the rendered body actually changed, which is what keeps a second run
byte-identical to the first.

Usage:  render.py <macstack-dir> [--date YYYY-MM-DD] [--check] [--only architecture|index|readme]
        --check   render into memory and report differences without writing (12.18)
"""
import sys, os, io, re, json, datetime, difflib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# Only the section/doc anchors are still mdblocks' — every entity below is v3's now.
from mdblocks import anchor, doc_header
from i18n import doc_lang, msg, out
import v3                                            # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CONTRACT_PATH = os.path.join(HERE, 'doc-contracts.json')


def load_contract():
    with io.open(CONTRACT_PATH, encoding='utf-8') as f:
        return json.load(f)


def load_spec(root):
    try:
        with io.open(os.path.join(root, 'macstack.json'), encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def esc(s):
    return str(s).replace('|', '\\|').replace('\n', ' ').strip() if s is not None else ''


def L(table, lang):
    return table.get(lang) or table['en']


# ---------------------------------------------------------------- prose catalogue
# Headings, one-line explanations and grouping labels, per document. Anchors and
# YAML keys never appear here — only what docs.language governs.
TITLE = {
    'ru': dict(architecture="Архитектура — как здесь строят",
               index="Индекс — кейсы, экраны, триггеры, покрытие",
               readme="Карта папки macstack/"),
    'en': dict(architecture="Architecture — how this is built",
               index="Index — cases, screens, triggers, coverage",
               readme="Map of the macstack/ folder"),
}

HEAD = {
    'ru': dict(howto="Как читать этот документ", stack="Чем собрано",
               entities="Сущности и где они лежат", workflows="Что исполняется",
               integrations="Интеграции и контекст", journal="Журнал документа",
               cases="Кейсы", screens="Экраны", triggers="Триггеры", coverage="Покрытие",
               map="Карта", ownership="Кто чем владеет", idspaces="Пространства id",
               loop="Цикл работы",
        processes='Процессы',
        roles='Роли',
        tasks='Задачи',
        invariants='Правила, которые не нарушаются',
        prohibitions='Запреты',
        glossary='Словарь',
        open_questions='Открытые вопросы',
    ),
    'en': dict(howto="How to read this", stack="What it is made of",
               entities="Entities and where they live", workflows="What runs",
               integrations="Integrations and context", journal="Document journal",
               cases="Cases", screens="Screens", triggers="Triggers", coverage="Coverage",
               map="Map", ownership="Who owns what", idspaces="ID spaces",
               loop="Working loop",
        processes='Processes',
        roles='Roles',
        tasks='Tasks',
        invariants='Invariants',
        prohibitions='Prohibitions',
        glossary='Glossary',
        open_questions='Open questions',
    ),
}

MISC = {
    'ru': dict(
        banner_note="Собран из `{src}`. Правки руками теряются при следующей сборке — правьте источник.",
        rebuilt="пересобран из `{src}`", created="создан",
        col_date="дата", col_what="что изменилось",
        arch_howto=(
            "Машинная половина спецификации, разложенная для человека и для агента, которому предстоит\n"
            "здесь строить: чем собрано, что хранится и где, что исполняется и в каком файле."),
        patterns="паттерны", no_software="В спецификации нет ни одного software.",
        no_entities="В спецификации нет ни одной сущности.",
        single_master="**master для всех сущностей этого раздела:** `{master}`.",
        master_label="master", status_label="статус",
        no_workflows="В спецификации нет ни одного workflow.",
        mcp_label="MCP-соединения", interfaces_label="Интерфейсы", plugins_label="Плагины",
        no_cases="Пока нет `client/USER-CASES.md` — кейсов нет.",
        no_screens="Пока нет `client/UX-UI.md` — экранов нет.",
        no_triggers="Пока нет `client/AUTOMATION.md` — триггеров нет.",
        no_coverage="Нет кейсов, покрывать нечего.",
        role_col="роль", cases_col="кейсов", acc_col="пунктов приёмки", tests_col="тестов",
        tests_cell="{n} (авто {auto} / вручную {manual}, без теста {open})",
        coverage_line="кейсов: {cases} · пунктов приёмки: {acc} · тестов: {tests} (авто {auto} / вручную {manual}, без теста {open})",
        owned_generated="генерируется из `{source}`",
        owned_derived="сеется из {sources}, дальше ведётся руками",
        owned_authored="авторский документ, аудитория: {audience}",
        loop_lines=[
            "Материал клиента ложится в `inbox/` и получает запись в `history/log.md`.",
            "Анализ становится дельтой в `history/deltas/` — что противоречит, что добавляется.",
            "Дельта разрешается решениями в `history/decisions/` — что принято и почему.",
            "Принятое применяется к `client/*.md`, откуда `render.py` пересобирает генерируемые документы.",
        ],
        value_prose={
            'interface': "Обеспечивает интерфейс — то, через что человек или агент видит систему.",
            'workflows': "Исполняет процессы — то, что двигает данные и запускает действия.",
            'data': "Держит данные — источник фактов для остального стека.",
            'storage': "Хранит и раздаёт — инфраструктурный слой под данными и процессами.",
        },
    
        nothing_found='В %s не нашлось ни одной сущности — либо документ пуст, либо его формат не разбирается',
        requirements_lead='Каждое проверяемое утверждение клиентских документов, с его постоянным адресом. Ничего руками: правьте client/.',
        tests_lead="Кейс проверен, когда есть сценарный тест, проходящий его целиком. Связь — в названии теста: `test('... (CC-04)')`. Инженерные тесты показаны отдельно: они поддержка, а не доказательство.",
        no_acceptance='нет пунктов приёмки',
        no_scenario='сценарного теста нет',
        supported_by='есть инженерные: %d',
        not_covered='не покрыт',
        cov_line='- **{key}** — кейсов {cases}, пунктов приёмки {acc}, покрыто тестами {cov}{gap}',
        cov_gap=', без теста {n}',
        proven_line='**Проверено сценарием: {proven} из {total} · {pct}%.** Ещё {supported} '
                    'имеют только инженерные тесты.',
    ),
    'en': dict(
        banner_note="Generated from `{src}`. Hand edits are lost on the next render — edit the source.",
        rebuilt="rebuilt from `{src}`", created="created",
        col_date="date", col_what="what changed",
        arch_howto=(
            "The machine half of the spec laid out for a human and for the agent that has to build here:\n"
            "what it is made of, what is stored and where, what runs and in which file."),
        patterns="patterns", no_software="The spec declares no software.",
        no_entities="The spec declares no entities.",
        single_master="**master for every entity in this section:** `{master}`.",
        master_label="master", status_label="status",
        no_workflows="The spec declares no workflows.",
        mcp_label="MCP connections", interfaces_label="Interfaces", plugins_label="Plugins",
        no_cases="No `client/USER-CASES.md` yet — no cases.",
        no_screens="No `client/UX-UI.md` yet — no screens.",
        no_triggers="No `client/AUTOMATION.md` yet — no triggers.",
        no_coverage="No cases, nothing to cover.",
        role_col="role", cases_col="cases", acc_col="acceptance bullets", tests_col="tests",
        tests_cell="{n} (auto {auto} / manual {manual}, {open} without a test)",
        coverage_line="cases: {cases} · acceptance bullets: {acc} · tests: {tests} (auto {auto} / manual {manual}, {open} without a test)",
        owned_generated="generated from `{source}`",
        owned_derived="seeded from {sources}, maintained by hand from there",
        owned_authored="authored document, audience: {audience}",
        loop_lines=[
            "Client material lands in `inbox/` and gets an entry in `history/log.md`.",
            "Analysis becomes a delta in `history/deltas/` — what contradicts, what is added.",
            "The delta is resolved by decisions in `history/decisions/` — what was ruled, and why.",
            "What was accepted is applied to `client/*.md`, from which `render.py` rebuilds the generated documents.",
        ],
        value_prose={
            'interface': "Provides the interface — what a person or an agent sees the system through.",
            'workflows': "Runs the processes — what moves data and fires actions.",
            'data': "Holds the data — the source of facts for the rest of the stack.",
            'storage': "Stores and serves — the infrastructure layer under the data and the processes.",
        },
    
        nothing_found='No entities were found in %s — the document is either empty or its format does not parse',
        requirements_lead='Every checkable statement of the client documents, at its permanent address. Nothing by hand: edit client/.',
        tests_lead="A case is verified when a scenario test covers it end to end. The link is in the test title: `test('... (CC-04)')`. Engineering tests are shown separately: they are support, not proof.",
        no_acceptance='no acceptance bullets',
        no_scenario='no scenario test',
        supported_by='engineering tests: %d',
        not_covered='not covered',
        cov_line='- **{key}** — cases {cases}, acceptance bullets {acc}, covered by tests {cov}{gap}',
        cov_gap=', {n} without a test',
        proven_line='**Proven by a scenario: {proven} of {total} · {pct}%.** {supported} more '
                    'with engineering tests only.',
    ),
}


# ---------------------------------------------------------------- ARCHITECTURE.md
# form='slug' on every entity here, never form='id'. v3 takes the id from the
# HEADING, not from the pointer, and _split_heading's id-first branch only
# accepts a spoken id — CC-04, QA5, M3-T1, CZ-03. software/entities/workflows are
# technical slugs (payload, customer, wf-order-capture), so '### payload · Payload'
# parses as a titled heading with NO id: 39 pointers, 39 headings, 0 entities,
# and not one error. The em-dash form '### Payload — `payload`' is what
# format-rules §3 declares for a slug, and it is the only one v3 can read back.
def _bullet(key, value, lang):
    """'- **key:** value'.

    The key is the literal ASCII macstack.json field name, never translated —
    doc-contracts.format.yaml_rule already made that promise for the fenced yaml
    block this line replaces, and a bullet label is that same key wearing v3's
    punctuation instead of a colon inside a fence. Only the VALUE goes through
    v3's own rules (v3.value_text): booleans become words, bare identifiers get
    backticked, an empty value leaves no trailing space rather than a dash.
    """
    text = v3.value_text(value, lang)
    return '- **%s:**%s' % (key, (' ' + text) if text else '')


def _agentic_text(agentic, lang):
    """'mcp yes, api yes, cli yes, rating `full`' (the yes/no words are Russian in a Russian document) — macstack.json nests this one field;
    everything else in a software entity is already flat. The old dump_yaml path
    pre-stringified True/False here because a nested Python bool round-tripped as
    the WORD 'True'; v3.value_text has no such bug, so mcp/api/cli/partial go
    through it exactly like any other bullet value, in the one order the schema
    declares them (never dict order, which agentic dicts don't reliably keep).

    A key present but empty is DROPPED rather than rendered as a bare word: it
    would leave '- **agentic:** rating ' with a hanging space, which is the same
    defect v3.emit_field guards against and which put 41 such lines into a live
    HANDBOOK.md. False is not empty — it renders as the word for "no" (Russian "net") and stays."""
    parts = []
    for k in ('mcp', 'api', 'cli', 'rating'):
        text = v3.value_text(agentic[k], lang) if k in agentic else ''
        if text:
            parts.append('%s %s' % (k, text))
    return ', '.join(parts)


def render_architecture(spec, lang):
    h, m = L(HEAD, lang), L(MISC, lang)
    out_lines = ['# ' + L(TITLE, lang)['architecture'], '',
                 anchor('section', 'howto'), '## ' + h['howto'], '', m['arch_howto'], '']

    # ---- stack ----
    out_lines += [anchor('section', 'stack'), '## ' + h['stack'], '']
    patterns = ((spec.get('profile') or {}).get('architecture_patterns')) or []
    if patterns:
        out_lines += ['**%s:** %s' % (m['patterns'], ' · '.join('`%s`' % p for p in patterns)), '']
    software = spec.get('software') or []
    if not software:
        out_lines += ['_%s_' % m['no_software'], '']
    for s in software:
        bullets = [
            _bullet('category', s.get('category'), lang),
            _bullet('type', s.get('type'), lang),
            _bullet('layers', s.get('layers') or [], lang),
            _bullet('license', s.get('license'), lang),
            _bullet('hosting', s.get('hosting'), lang),
            _bullet('agentic', _agentic_text(s.get('agentic') or {}, lang), lang),
            _bullet('role', s.get('role'), lang),
        ]
        prose = [(None, bullets)]
        if s.get('value'):
            prose.append((None, [m['value_prose'].get(s['value'], s['value'])]))
        out_lines += v3.emit_entity('software', s['id'], s.get('name', s['id']),
                                     prose=prose, pointer='software[id=%s]' % s['id'],
                                     lang=lang, level=3, form='slug')
        out_lines.append('')

    # ---- entities ----
    out_lines += [anchor('section', 'entities'), '## ' + h['entities'], '']
    ents = spec.get('entities') or []
    if not ents:
        out_lines += ['_%s_' % m['no_entities'], '']
    else:
        masters = sorted(set(e.get('master') for e in ents))
        single_master = masters[0] if len(masters) == 1 else None
        if single_master:
            out_lines += [m['single_master'].format(master=single_master), '']
            for e in ents:
                bullets = [
                    _bullet('stores', [st.get('software') for st in (e.get('stores') or [])], lang),
                    _bullet('volume', e.get('volume'), lang),
                ]
                out_lines += v3.emit_entity('entity', e['id'], e.get('name', e['id']),
                                             prose=[(None, bullets)],
                                             pointer='entities[id=%s]' % e['id'],
                                             lang=lang, level=3, form='slug')
                out_lines.append('')
        else:
            by_master = {}
            for e in ents:
                by_master.setdefault(e.get('master') or '', []).append(e)
            for master in sorted(by_master):
                out_lines += ['**%s:** `%s`' % (m['master_label'], master or '—'), '']
                for e in by_master[master]:
                    # Without `master`: the entity already stands under its master's heading,
                    # and the `master` label is not declared in doc-contracts.json, so 12.31
                    # complained about every entity of the generated file.
                    bullets = [
                        _bullet('stores', [st.get('software') for st in (e.get('stores') or [])], lang),
                        _bullet('volume', e.get('volume'), lang),
                    ]
                    out_lines += v3.emit_entity('entity', e['id'], e.get('name', e['id']),
                                                 prose=[(None, bullets)],
                                                 pointer='entities[id=%s]' % e['id'],
                                                 lang=lang, level=3, form='slug')
                    out_lines.append('')

    # ---- workflows ----
    out_lines += [anchor('section', 'workflows'), '## ' + h['workflows'], '']
    wfs = spec.get('workflows') or []
    if not wfs:
        out_lines += ['_%s_' % m['no_workflows'], '']
    else:
        by_status = {}
        for w in wfs:
            by_status.setdefault(w.get('status') or '', []).append(w)
        for status in sorted(by_status):
            out_lines += ['**%s:** `%s`' % (m['status_label'], status or '—'), '']
            for w in by_status[status]:
                bullets = [
                    _bullet('engine', w.get('engine'), lang),
                    _bullet('triggers', w.get('triggers') or [], lang),
                    _bullet('invocation', w.get('invocation') or [], lang),
                    _bullet('implements', w.get('implements'), lang),
                    _bullet('location', w.get('location'), lang),
                ]
                out_lines += v3.emit_entity('workflow', w['id'], w.get('name', w['id']),
                                             prose=[(None, bullets)],
                                             pointer='workflows[id=%s]' % w['id'],
                                             lang=lang, level=3, form='slug')
                out_lines.append('')

    # ---- integrations ----
    out_lines += [anchor('section', 'integrations'), '## ' + h['integrations'], '']
    mcp = ((spec.get('connections') or {}).get('mcp')) or []
    if mcp:
        out_lines += ['**%s**' % m['mcp_label'], '']
        for c in mcp:
            out_lines.append('- `%s`' % esc(c.get('software') or c.get('id')))
        out_lines.append('')
    ifs = spec.get('interfaces') or []
    if ifs:
        out_lines += ['**%s**' % m['interfaces_label'], '']
        for i in ifs:
            out_lines.append('- `%s` — %s' % (esc(i['id']), esc(i.get('type') or '—')))
        out_lines.append('')
    plugins = ((spec.get('context') or {}).get('plugins')) or {}
    flat = []
    if isinstance(plugins, dict):
        for host in sorted(plugins):
            lst = plugins[host]
            if isinstance(lst, list):
                for p in lst:
                    flat.append((host, p))
    if flat:
        out_lines += ['**%s**' % m['plugins_label'], '']
        for host, p in flat:
            name = p.get('name') if isinstance(p, dict) else str(p)
            covers = ' · '.join(p.get('covers') or []) if isinstance(p, dict) else ''
            out_lines.append('- `%s` (%s) — %s' % (esc(name), esc(host), esc(covers or '—')))
        out_lines.append('')

    return '\n'.join(out_lines).rstrip('\n') + '\n'


# ---------------------------------------------------------------- INDEX.md
def render_index(root, lang):
    """The table of contents: all cases, screens and triggers plus the coverage count.

    Reads the CLIENT documents in v3 format, headings and lists. The v2 reader looked for entity
    anchors here and, when they were removed, silently returned an empty pointer: five
    sections with zero items each, and not one error. Hence the rule: a generator that found
    not one element where the document is not empty must say so out loud.
    """
    h, m = L(HEAD, lang), L(MISC, lang)
    out_lines = ['# ' + L(TITLE, lang)['index'], '']

    cases = [i for i in v3.load(os.path.join(root, 'client', 'USER-CASES.md'), lang) if i.id]
    screens = [i for i in v3.load(os.path.join(root, 'client', 'UX-UI.md'), lang)
               if i.id and (i.ref or '').startswith('interfaces[')]
    triggers = [i for i in v3.load(os.path.join(root, 'client', 'AUTOMATION.md'), lang)
                if i.id and (i.ref or '').startswith('triggers[id=')]
    tests = [i for i in v3.load(os.path.join(root, 'generated', 'TEST-CASES.md'), lang) if i.id]

    # ---- cases, grouped by the document's section ----
    out_lines += ['## ' + h['cases'], '']
    if not cases:
        out_lines += ['_%s_' % m['no_cases'], '']
    else:
        by_sec = []
        for c in cases:
            key = c.section or '—'
            if not by_sec or by_sec[-1][0] != key:
                by_sec.append((key, []))
            by_sec[-1][1].append(c)
        for sec, items in by_sec:
            out_lines += ['**%s**' % esc(sec), '']
            for c in items:
                prio = c.get('priority')
                out_lines.append('- **%s** · %s%s' % (
                    c.id, esc(c.title or ''), (' — `%s`' % esc(prio)) if prio else ''))
            out_lines.append('')

    # ---- screens ----
    out_lines += ['## ' + h['screens'], '']
    if not screens:
        out_lines += ['_%s_' % m['no_screens'], '']
    else:
        for sc in sorted(screens, key=lambda b: b.id):
            path = sc.get('path')
            roles = sc.get('roles')
            roles_s = ', '.join(roles) if isinstance(roles, list) else (roles or '')
            out_lines.append('- **%s** · %s%s%s' % (
                sc.id, esc(sc.title or ''),
                (' — `%s`' % esc(str(path))) if path else '',
                (' (%s)' % esc(str(roles_s))) if roles_s else ''))
        out_lines.append('')

    # ---- triggers ----
    out_lines += ['## ' + h['triggers'], '']
    if not triggers:
        out_lines += ['_%s_' % m['no_triggers'], '']
    else:
        for tg in sorted(triggers, key=lambda b: b.id):
            bits = [x for x in (tg.get('type'), tg.get('source')) if x]
            raises = tg.get('raises')
            out_lines.append('- **%s** · %s%s%s' % (
                tg.id, esc(tg.title or ''),
                (' — %s' % esc(' / '.join(str(b) for b in bits))) if bits else '',
                (' — %s' % esc(str(raises))) if raises else ''))
        out_lines.append('')

    # ---- coverage ----
    out_lines += ['## ' + h['coverage'], '']
    if not cases:
        out_lines += ['_%s_' % m['no_coverage'], '']
    else:
        out_lines += _coverage_v3(cases, tests, lang)

    return '\n'.join(out_lines).rstrip('\n') + '\n'


def _coverage_v3(cases, tests, lang):
    """The coverage count as a list: acceptance items against tests, by the document's sections."""
    m = L(MISC, lang)
    covered = set()
    for t in tests:
        cov = t.get('covers')
        for aid in (cov if isinstance(cov, list) else ([cov] if cov else [])):
            covered.add(str(aid))
    per = []
    for c in cases:
        key = c.section or '—'
        bullets = 0
        for label, body in c.sections.items():
            if any(w in label.lower() for w in ('готово', 'done when', 'acceptance')):
                bullets = sum(1 for ln in body if ln.strip().startswith('-'))
        ids = ['%s.a%d' % (c.id, i + 1) for i in range(bullets)]
        if not per or per[-1][0] != key:
            per.append([key, 0, 0, 0])
        per[-1][1] += 1
        per[-1][2] += len(ids)
        per[-1][3] += sum(1 for a in ids if a in covered)
    lines = []
    for key, n_cases, n_acc, n_cov in per:
        gap = n_acc - n_cov
        lines.append(m['cov_line'].format(
            key=esc(key), cases=n_cases, acc=n_acc, cov=n_cov,
            gap=m['cov_gap'].format(n=gap) if gap else ''))
    lines.append('')
    return lines


# ---------------------------------------------------------------- README.md
def _first_sentence(text):
    text = (text or '').strip()
    if not text:
        return ''
    idx = text.find('. ')
    return text[:idx + 1] if idx != -1 else text.split('\n')[0]


TEST_TITLE = re.compile(r"""^\s*(?:it|test)\s*\(\s*(['"`])(.*?)\1""", re.M)
COVERS = re.compile(r'\b(C?[A-Z]-\d{2})(\.a\d+)?\b')
# Directories the test scanner does not enter. Besides the obvious rubbish, here are
# `.claude` and `.codex`: both hold worktrees, and a worktree is a second copy
# of the same tree. The neighbouring check for a nested `.git` catches the other cases,
# including a checkout placed inside the project by hand.
SKIP_DIRS = ('node_modules', '.git', '.next', 'dist', 'build', 'coverage',
             '.turbo', '.claude', '.codex', '.venv', '__pycache__')

TEST_EXT = ('.spec.ts', '.test.ts', '.spec.tsx', '.test.tsx', '.spec.js', '.test.js',
            '_test.py', '_spec.rb') + ('.test.sh', '_test.sh', '.spec.sh', '.bats')

# Tests in shell. A bash suite has no `it()`: the name is the first string argument of a
# call at the start of a line (`ok "C-04 …"`, `expect_fail "C-04 …" …`), in bats it is
# `@test "…"`. Without this a bash scenario test could not prove a case at all, and
# 12.11 called every case "not covered" in a project whose tests are shell. A line without a case id
# (`echo "…"`) means nothing: COVERS cuts it off.
SHELL_EXT = ('.test.sh', '_test.sh', '.spec.sh', '.bats')
SHELL_TITLE = re.compile(r"""^\s*(?:@test|[A-Za-z_][\w-]*)\s+(['"])(.*?)\1""", re.M)


def scan_tests(project_root):
    """-> {covered_id: [(file, title)]}: what the tests THEMSELVES say about themselves.

    The link lives in the test's name, not in a separate correspondence table. A table
    is a second document that has to be kept in agreement with the first, and it lies
    from exactly the day a test was deleted: coverage stays green while the check
    is gone. A test's name is deleted together with the test.

    The convention already existed here informally: in a live suite 36 files
    name the case right in the title, `(C-10)`, `(C-07/Z-03)`. This is its
    continuation, only more precise: down to the acceptance item, not just to the case.
    """
    hits = {}
    for base, dirs, files in os.walk(project_root):
        # `.claude` and `.codex` hold agent worktrees, which are FULL checkouts
        # of the same repository, and without this line coverage is counted over someone else's
        # branch, and paths of the form
        # `.claude/worktrees/agent-…/tests/e2e/…` end up in TEST-CASES.md. The customer reads the document.
        dirs[:] = [d for d in dirs
                   if d not in SKIP_DIRS
                   and not os.path.exists(os.path.join(base, d, '.git'))]
        for f in files:
            if not f.endswith(TEST_EXT):
                continue
            p = os.path.join(base, f)
            try:
                text = io.open(p, encoding='utf-8', errors='replace').read()
            except IOError:
                continue
            rel = os.path.relpath(p, project_root)
            titles = SHELL_TITLE if f.endswith(SHELL_EXT) else TEST_TITLE
            for m in titles.finditer(text):
                title = m.group(2)
                for c in COVERS.finditer(title):
                    key = c.group(1) + (c.group(2) or '')
                    hits.setdefault(key, []).append((rel, title))
    return hits


def render_test_cases(root, lang):
    """Coverage is counted PER CASE, not per acceptance item.

    The first version counted by items: 384 promises, 384 links. That is the wrong
    unit. An acceptance item is not a test but a checklist line INSIDE a case: "the button is
    visible", "the return deadline is checked", "a refusal names the date"; a person
    walks through these in one scenario, not in five.

    So there are two different layers here, and they must not be confused:

    - A SCENARIO test walks through a case as a whole, like a person. It is the proof
      of the promise. In this project they live in tests/e2e/.
    - An ENGINEERING test checks a function or a piece of code. There are 2315 of them, they are needed, and
      they need no marking: they answer the question "the code did not break", not the
      question "the promise is kept".

    An engineering test that names a case is shown as support but is not counted as
    proof: "this function works" and "a person can do this" are
    different claims.
    """
    h, m = L(HEAD, lang), L(MISC, lang)
    spec = load_spec(root)
    project = os.path.normpath(os.path.join(root, '..'))
    hits = scan_tests(project)

    def is_scenario(path):
        p = path.replace(os.sep, '/')
        return '/e2e/' in p or 'scenario' in p or p.endswith('.e2e.spec.ts')

    out_lines = ['# ' + L(TITLE, lang).get('test_cases', 'Test cases'), '']
    out_lines += [m['tests_lead'], '']

    rows = []
    for c in (spec.get('cases') or []):
        rows.append((c['id'], c.get('name') or '', len(c.get('acceptance') or [])))
    for pr in (spec.get('prohibitions') or []):
        rows.append((pr['id'], pr.get('name') or '', 0))

    proven = supported = 0
    body = []
    for cid, name, n_acc in rows:
        found = hits.get(cid) or []
        scen = [f for f, _ in found if is_scenario(f)]
        eng = sorted({f for f, _ in found if not is_scenario(f)})
        if scen:
            proven += 1
            mark = '`%s`' % sorted(set(scen))[0]
        elif eng:
            supported += 1
            mark = '%s · %s' % (m['no_scenario'], m['supported_by'] % len(eng))
        else:
            mark = m['not_covered']
        body.append('- `%s` %s — %s' % (cid, name[:52], mark))

    total = len(rows)
    pct = (100 * proven // total) if total else 0
    out_lines += [m['proven_line'].format(proven=proven, total=total, pct=pct,
                                          supported=supported), '']
    out_lines += body
    return '\n'.join(out_lines).rstrip('\n') + '\n'


def render_requirements(root, lang):
    """Everything the client documents assert, in machine form and on one screen.

    This is the file by which an agent (Claude Code, Codex, any other) checks the code against
    the agreement. INDEX.md lists WHAT exists; here it is written WHAT IS PROMISED:
    every acceptance item with its permanent address, every screen prohibition, every
    invariant, every open question.

    Completeness is checked, not promised: rule 12.35 compares the set of ids here with
    the set of ids in client/, and a divergence is an error. "Absolutely all the information"
    becomes a check.
    """
    h, m = L(HEAD, lang), L(MISC, lang)
    spec = load_spec(root)
    cl = os.path.join(root, 'client')
    cases = [i for i in v3.load(os.path.join(cl, 'USER-CASES.md'), lang) if i.id]
    screens = [i for i in v3.load(os.path.join(cl, 'UX-UI.md'), lang)
               if i.id and (i.ref or '').startswith('interfaces[')]
    trig = [i for i in v3.load(os.path.join(cl, 'AUTOMATION.md'), lang)
            if i.id and (i.ref or '').startswith('triggers[id=')]
    tasks = [i for i in v3.load(os.path.join(cl, 'AUTOMATION.md'), lang)
             if i.id and '.tasks[' in (i.ref or '')]
    opens = [i for i in v3.load(os.path.join(cl, 'OPEN-QUESTIONS.md'), lang) if i.id]

    def prose(it, name):
        for k, v in it.sections.items():
            if k.rstrip(':.').strip() == name:
                return [x for x in v if x.strip().startswith('-')]
        return []

    acc_label = _prose_label('acceptance', lang)
    forb_label = _prose_label('forbidden', lang)
    shows_label = _prose_label('content', lang)
    does_label = _prose_label('actions', lang)

    out_lines = ['# ' + L(TITLE, lang).get('requirements', 'Requirements'), '']
    out_lines += [m['requirements_lead'], '']

    out_lines += ['## ' + h.get('cases', 'Cases'), '']
    if not cases:
        out_lines += ['**' + m['nothing_found'] % 'client/USER-CASES.md' + '**', '']
    for it in cases:
        bits = []
        for k in ('priority', 'screens', 'triggers', 'workflow'):
            v = it.get(k)
            if v:
                bits.append('%s=%s' % (k, ','.join(v) if isinstance(v, list) else v))
        role = ''
        mm = re.findall(r'roles\[id=([^\]]+)\]', it.ref or '')
        if mm:
            role = 'role=%s ' % mm[0]
        out_lines.append('### %s · %s' % (it.id, it.title))
        out_lines.append('')
        if role or bits:
            out_lines += ['- ' + role + ' '.join(bits), '']
        acc = prose(it, acc_label)
        for n, a in enumerate(acc, 1):
            out_lines.append('- `%s.a%d` %s' % (it.id, n, a.lstrip('- ').rstrip(';')))
        if not acc:
            out_lines.append('- ' + m['no_acceptance'])
        out_lines.append('')

    out_lines += ['## ' + h.get('screens', 'Screens'), '']
    for it in screens:
        out_lines += ['### %s · %s' % (it.id, it.title), '']
        p_ = it.get('path')
        r_ = it.get('roles')
        out_lines += ['- path=%s roles=%s' % (p_ or '—',
                                              ','.join(r_) if isinstance(r_, list) else (r_ or '—')), '']
        for lbl, tag in ((shows_label, 'c'), (does_label, 'd'), (forb_label, 'f')):
            items = prose(it, lbl)
            for n, x in enumerate(items, 1):
                out_lines.append('- `%s.%s%d` %s' % (it.id, tag, n, x.lstrip('- ').rstrip(';')))
        out_lines.append('')

    procs = [i for i in v3.load(os.path.join(cl, 'AUTOMATION.md'), lang)
             if i.id and (i.ref or '').startswith('processes[id=')]
    roles = [i for i in v3.load(os.path.join(cl, 'AUTOMATION.md'), lang)
             if i.id and (i.ref or '').startswith('roles[id=')]
    out_lines += ['## ' + h.get('processes', 'Processes'), '']
    for it in procs:
        out_lines.append('- `%s` %s' % (it.id, it.title))
    out_lines.append('')
    out_lines += ['## ' + h.get('roles', 'Roles'), '']
    for it in roles:
        out_lines.append('- `%s` %s' % (it.id, it.title))
    out_lines.append('')
    # goals, results and integrations are named by the document in OVERVIEW.md, and without them
    # "everything that is promised" is incomplete by exactly ten records
    for key in ('goals', 'results', 'integrations'):
        rows = [i for i in v3.load(os.path.join(cl, 'OVERVIEW.md'), lang)
                if i.id and (i.ref or '').startswith(key + '[id=')]
        if not rows:
            continue
        out_lines += ['## ' + h.get(key, key.title()), '']
        for it in rows:
            extra = ' '.join('%s=%s' % (k, v) for k, v in sorted(it.fields.items()))
            out_lines.append('- `%s` %s%s' % (it.id, it.title, (' · ' + extra) if extra else ''))
        out_lines.append('')

    out_lines += ['## ' + h.get('triggers', 'Triggers'), '']
    for it in trig:
        out_lines += ['- `%s` type=%s source=%s raises=%s' %
                      (it.id, it.get('type') or '—', it.get('source') or '—',
                       it.get('raises') or '—')]
    out_lines.append('')

    out_lines += ['## ' + h.get('tasks', 'Tasks'), '']
    for it in tasks:
        out_lines.append('- `%s` role=%s gate=%s' %
                         (it.id, it.get('role') or '—', it.get('gate') or '—'))
    out_lines.append('')

    for key, label in (('invariants', h.get('invariants', 'Invariants')),
                       ('prohibitions', h.get('prohibitions', 'Prohibitions')),
                       ('glossary', h.get('glossary', 'Glossary'))):
        rows = spec.get(key) or []
        out_lines += ['## ' + label, '']
        for r in rows:
            out_lines.append('- `%s` %s' % (r.get('id'), r.get('name') or r.get('term') or ''))
        out_lines.append('')

    out_lines += ['## ' + h.get('open_questions', 'Open questions'), '']
    for it in opens:
        out_lines.append('- `%s` %s' % (it.id, it.title))
    return '\n'.join(out_lines).rstrip('\n') + '\n'


def _prose_label(key, lang):
    pr = (load_contract().get('prose') or {}).get(key) or {}
    return (pr.get('label') or {}).get(lang, key)


def render_readme(contract, lang):
    h, m = L(HEAD, lang), L(MISC, lang)
    docs = contract.get('documents') or {}
    dirs = contract.get('dirs') or {}
    id_spaces = contract.get('id_spaces') or {}

    out_lines = ['# ' + L(TITLE, lang)['readme'], '']

    # ---- map ----
    out_lines += [anchor('section', 'map'), '## ' + h['map'], '']
    root_docs = [(k, d) for k, d in docs.items() if '/' not in d.get('path', '')]
    for key, d in sorted(root_docs, key=lambda kv: kv[1]['path']):
        out_lines.append('- **%s** — %s' % (d['path'], esc(_first_sentence(d.get('note')))))
    for dirname in sorted(dirs):
        if dirname.startswith('_'):
            continue
        out_lines.append('- **%s/** — %s' % (dirname, esc(_first_sentence(dirs[dirname]))))
        entries = [(k, d) for k, d in docs.items() if d.get('path', '').startswith(dirname + '/')]
        for key, d in sorted(entries, key=lambda kv: kv[1]['path']):
            out_lines.append('  - `%s` — %s' % (d['path'], esc(_first_sentence(d.get('note')))))
    out_lines.append('')

    # ---- ownership ----
    out_lines += [anchor('section', 'ownership'), '## ' + h['ownership'], '']
    for key, d in sorted(docs.items(), key=lambda kv: kv[1]['path']):
        if d.get('generated'):
            line = m['owned_generated'].format(source=d['generated'])
        elif d.get('derived_from'):
            line = m['owned_derived'].format(sources=', '.join(d['derived_from']))
        else:
            line = m['owned_authored'].format(audience=d.get('audience', '—'))
        out_lines.append('- **%s** — %s' % (d['path'], line))
    out_lines.append('')

    # ---- idspaces ----
    out_lines += [anchor('section', 'idspaces'), '## ' + h['idspaces'], '']
    for space in sorted(id_spaces):
        info = id_spaces[space]
        out_lines.append('- **%s** — `%s` — %s' % (space, info.get('pattern', ''), info.get('owner', '')))
    out_lines.append('')

    # ---- loop ----
    out_lines += [anchor('section', 'loop'), '## ' + h['loop'], '']
    for i, line in enumerate(m['loop_lines'], 1):
        out_lines.append('%d. %s' % (i, line))
    out_lines.append('')

    return '\n'.join(out_lines).rstrip('\n') + '\n'


# ---------------------------------------------------------------- journal
# The journal is a list, not a table. A v2-format row is still read, so that history
# written before the transition is not lost on the very first rebuild.
JOURNAL_ROW = re.compile(r'^\|\s*(\d{4}-\d{2}-\d{2})\s*\|\s*(.+?)\s*\|\s*$')
JOURNAL_ITEM = re.compile(r'^-\s+\*\*(\d{4}-\d{2}-\d{2})\*\*\s+—\s+(.+?)\s*$')


def split_journal(text):
    """The document body and the journal rows: (date, what)."""
    head = None
    for cand in ('## ' + L(HEAD, 'ru')['journal'], '## ' + L(HEAD, 'en')['journal'],
                 anchor('section', 'journal')):
        if cand in text:
            head = cand
            break
    if head is None:
        return text, []
    body, _, jr = text.partition(head)
    rows = []
    for ln in jr.split('\n'):
        m = JOURNAL_ROW.match(ln) or JOURNAL_ITEM.match(ln)
        if m:
            item = (m.group(1), m.group(2).strip())
            # "rebuilt from client/*.md" five times in a row is not history,
            # it is the noise of five runs. Consecutive identical ones are collapsed.
            if rows and rows[-1][1] == item[1]:
                rows[-1] = item
                continue
            rows.append(item)
    return body, rows


def with_journal(body, rows, lang, date, changed, seed_text):
    m = L(MISC, lang)
    if changed:
        # one and the same entry in a row says nothing: five "rebuilt from
        # client/*.md" in a live document appeared exactly like that
        if not rows or rows[-1][1] != seed_text:
            rows = rows + [(date, seed_text)]
        else:
            rows = rows[:-1] + [(date, seed_text)]
    if not rows:
        rows = [(date, m['created'])]
    j = ['## ' + L(HEAD, lang)['journal'], '']
    j += ['- **%s** — %s' % (d, w) for d, w in rows]
    return body.rstrip('\n') + '\n\n' + '\n'.join(j) + '\n'


def build_full(doc_key, lang, src, body):
    header = doc_header(doc_key, lang, 1)
    banner = '<!-- macstack:generated from=%s -->' % src
    note = '> ' + L(MISC, lang)['banner_note'].format(src=src)
    return '%s\n%s\n\n%s\n\n%s' % (header, banner, note, body)


# ---------------------------------------------------------------- main
# The usage text lives in the catalogue (i18n.py, key `render_usage`): it is tool output.


def main():
    argv = sys.argv[1:]
    check = '--check' in argv
    date, only = None, None
    positional = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == '--date' and i + 1 < len(argv):
            date = argv[i + 1]; i += 2; continue
        if a == '--only' and i + 1 < len(argv):
            only = argv[i + 1]; i += 2; continue
        if a == '--check':
            i += 1; continue
        if a in ('-h', '--help'):
            print(msg(doc_lang(positional[0] if positional else 'macstack'),
                      'render_usage')); return 0
        # Otherwise `--help` ended up in positional and became the PROJECT ROOT:
        # the script created a directory named `--help` and wrote five
        # documents into it. Any flag we do not know is a typo, and
        # silently taking it for a path costs more than refusing.
        if a.startswith('-'):
            ulang = doc_lang(positional[0] if positional else 'macstack')
            sys.stderr.write('%s\n\n%s\n' % (msg(ulang, 'render_unknown_flag', flag=a),
                                              msg(ulang, 'render_usage')))
            return 2
        positional.append(a); i += 1
    root = positional[0] if positional else 'macstack'
    date = date or datetime.date.today().isoformat()

    lang = doc_lang(root)
    contract = load_contract()
    spec = load_spec(root)
    if not spec and only in (None, 'architecture'):
        out(lang, 'no_spec', dir=root)

    jobs = []
    if only in (None, 'architecture'):
        jobs.append(('architecture', os.path.join('generated', 'ARCHITECTURE.md'), 'macstack.json',
                      render_architecture(spec, lang)))
    if only in (None, 'index'):
        jobs.append(('index', os.path.join('generated', 'INDEX.md'), 'client/*.md',
                      render_index(root, lang)))
    if only in (None, 'requirements'):
        jobs.append(('requirements', os.path.join('generated', 'REQUIREMENTS.md'),
                     'client/*.md', render_requirements(root, lang)))
    if only in (None, 'test_cases'):
        jobs.append(('test_cases', os.path.join('generated', 'TEST-CASES.md'),
                     'client/USER-CASES.md + tests/', render_test_cases(root, lang)))
    if only in (None, 'readme'):
        jobs.append(('readme', 'README.md', 'doc-contracts.json', render_readme(contract, lang)))

    rc = 0
    for key, relpath, src, body in jobs:
        path = os.path.join(root, relpath)
        full = build_full(key, lang, src, body)

        old = ''
        if os.path.exists(path):
            with io.open(path, encoding='utf-8') as f:
                old = f.read()
        old_body, old_rows = split_journal(old)
        changed = old_body.rstrip('\n') != full.rstrip('\n')
        seed_text = L(MISC, lang)['rebuilt'].format(src=src)
        new = with_journal(full, old_rows, lang, date, changed or not old, seed_text)

        if check:
            if old != new:
                rc = 1
                out(lang, 'drift', path=path)
                print('  ' + msg(lang, 'drift_hint'))
                for ln in list(difflib.unified_diff(old.split('\n'), new.split('\n'),
                                                      'disk', 'spec', lineterm=''))[:12]:
                    print('   ' + ln)
            else:
                out(lang, 'in_sync', path=path)
        else:
            os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
            if old != new:
                with io.open(path, 'w', encoding='utf-8') as f:
                    f.write(new)
                out(lang, 'wrote', path=path)
            else:
                out(lang, 'unchanged', path=path)
    return rc


if __name__ == '__main__':
    sys.exit(main())
