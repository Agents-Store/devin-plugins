#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared language resolution and tool-output catalogue for the macstack-dev scripts.

Why this exists: docs.language governed what the DOCUMENTS said, while every script in
the plugin printed its own output in Russian regardless — including `render.py --check`,
whose output lint reads. A German project got German documents and Russian diagnostics.

Resolution order: explicit --lang → docs.language in macstack.json → MACSTACK_LANG in the
environment → 'en'. An unknown language falls back to English rather than failing: a
missing translation must never stop a render.

Import from anywhere under skills/*/references/:

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from i18n import doc_lang, msg
"""
import os, io, json

DEFAULT = 'en'
SUPPORTED = ('en', 'ru', 'de', 'uk')


def spec_path(macstack_dir):
    """<dir>/macstack.json, falling back to a legacy ./macstack.json beside it."""
    p = os.path.join(macstack_dir, 'macstack.json')
    if os.path.exists(p):
        return p
    legacy = os.path.join(os.path.dirname(os.path.abspath(macstack_dir)), 'macstack.json')
    return legacy if os.path.exists(legacy) else p


def load_spec(macstack_dir):
    p = spec_path(macstack_dir)
    try:
        with io.open(p, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def doc_lang(macstack_dir, override=None):
    """The language the documents' prose is written in."""
    if override:
        return override if override in SUPPORTED else DEFAULT
    spec = load_spec(macstack_dir)
    lang = (spec.get('docs') or {}).get('language') or os.environ.get('MACSTACK_LANG') or DEFAULT
    lang = str(lang).split('-')[0].lower()
    return lang if lang in SUPPORTED else DEFAULT


# --------------------------------------------------------------- tool output
# Keys are stable ASCII ids. Every catalogue falls back to 'en' key by key, so a
# partially translated language degrades to English per string instead of crashing.
CAT = {
    'en': {
        'dry_run':        'dry run — nothing written',
        'applied':        'applied',
        'wrote':          'wrote {path}',
        'unchanged':      '{path} unchanged',
        'would_write':    'would write {path}',
        'refuse_exists':  'refusing to overwrite {path} — pass --force to replace it',
        'no_spec':        'no macstack.json under {dir}',
        'no_folder':      'no macstack/ folder at {dir}',
        'drift':          'DIFFERS from its source: {path}',
        'drift_hint':     'either the file was edited by hand or the source moved and nobody re-rendered',
        'in_sync':        'in sync with its source: {path}',
        'cases_total':    '=== CASES: {n} ===',
        'cases_planned':  'already planned: {n}',
        'cases_audited':  'confirmed by audit: {n}',
        'cases_partial':  'audit found partial or blocked: {n}',
        'cases_open':     'NOT planned and NOT checked: {n}',
        'cases_await':    'awaiting the client, NOT a task: {n}',
        'emit_hint':      'run again with --emit to print task skeletons for these',
        'sections':       'sections',
        'entities':       'entities',
        'table_over':     'table over budget: {where} — {cols} columns, longest cell {chars} chars',
        'lang_off':       'language: {ratio:.0%} of prose is not {lang}',
        'summary_ok':     'OK',
        'summary_warn':   '{n} warnings',
        'summary_err':    '{n} errors',
        'usage':          'usage: {usage}',
        # ---- ledger.py
        'ledger_head':         'entries: {n} · items: {items}',
        'ledger_by_kind':      'by kind : {v}',
        'ledger_by_doc':       'by file : {v}',
        'ledger_last_pkg':     'last package to the client: {v}',
        'ledger_none_yet':     'none yet',
        'ledger_was':          'was: {v}',
        'ledger_nothing':      'nothing found',
        # ---- migrate_ids.py
        'mig_not_project':     'neither USER-CASES.md nor OPEN-QUESTIONS.md in {root} — this is not a macstack project',
        'mig_already':         'no old-form ids in the headings — the project is already migrated, nothing to do',
        'mig_declared':        'declared cases: {cases}, questions: {opens}',
        'mig_scope':           'cases are rewritten everywhere; questions only inside {dir}/ (outside it A4 is a page size)',
        'mig_totals':          'files: {files}, replacements: {n}',
        'mig_nothing_left':    'no old form left — the project is already migrated, nothing to do',
        'mig_preview':         'this is a preview. to rewrite, add --apply',
        'mig_done':            'rewritten. next: rebuild generated/ and run the lint',
        # ---- inventory.py
        'inv_no_spec':         'no {path} — nothing to enumerate by: conventions come from software[].category, not guessed from the file tree',
        'inv_no_software':     'macstack.json declares no software[] — there is no way to tell which conventions apply',
        'inv_nothing_found':   'nothing found: {kind} (the stack declares {sid}) — looked in {pats}',
        'inv_no_convention':   'no convention fits the declared stack: {stack}. Add a probe to PROBES or name the category more precisely.',
        'inv_no_dir':          'no folder {path}',
        'inv_header':          '{root}  ·  stack: {software}',
        'inv_more':            '… {n} more',
        'inv_total':           'candidates in total: {n}',
        'inv_hint1':           'These are candidates, not conclusions. Compare them with the documents:',
        'inv_hint2':           '  not in the documents · not in the code · contradicts',
        # ---- reconcile.py
        'rec_hole':            'HOLE',
        'rec_info':            'info',
        'rec_ok':              'ok',
        'rec_coll_roles':      'roles',
        'rec_coll_triggers':   'triggers',
        'rec_coll_interfaces': 'screens',
        'rec_counts':          '{label}: spec {s}, document {d}',
        'rec_dangling':        'label points to `{x}`, but the spec has no such record',
        'rec_not_screen':      '`{x}` ({kind}) is not a screen, no description in UX-UI.md needed',
        'rec_spec_only':       '`{x}` is in the spec, not in the document',
        'rec_tasks':           'tasks: spec {s} (human {h}), document {d}',
        'rec_human_missing':   '`{x}` is a human task, not in the document',
        'rec_doc_only':        '`{x}` is in the document, not in the spec',
        'rec_cases':           "cases: {n}, of which nobody's by definition ({reserved}) — {r}",
        'rec_orphans':         '{n} cases are not covered by any roles[].cases: {ids}',
        'rec_needs_closed':    'needs_from_client is a showcase of live items, but holds closed ones: {ids}',
        'rec_needs_ok':        'needs_from_client: {n} records, all live',
        'rec_lbl_goals':       'goals',
        'rec_lbl_results':     'results',
        'rec_lbl_processes':   'processes',
        'rec_lbl_integrations': 'integrations',
        'rec_lbl_workflows':   'workflows',
        'rec_lbl_entities_data': 'data entities',
        'rec_lbl_software':    'software',
        'rec_lbl_entities':    'entities',
        'rec_lbl_interfaces':  'interfaces',
        'rec_none_mentioned':  '{label}: NONE of the {n} records is mentioned in any client document',
        'rec_some_mentioned':  '{label}: {a} of {b} mentioned · missing: {ids}',
        'rec_all_mentioned':   '{label}: all {n} mentioned{tech}',
        'rec_tech':            ' (+{n} technical, no place for them there)',
        'rec_arch':            'ARCHITECTURE.md: {label} {a} of {b}',
        'rec_no_testcases':    'TEST-CASES.md: file missing, coverage unknown',
        'rec_no_cases':        'no cases found — nothing to check coverage against',
        'rec_scenario_cov':    'covered by a scenario test: {a} of {b} cases',
        'rec_holes':           'holes: {n}',
        # ---- task_status.py
        'ts_summary':          'tasks: {tasks} · cases with a verdict: {verdicts}',
        'ts_agree':            'statuses agree with the verdicts — nothing to move',
        'ts_close':            'CLOSE ',
        'ts_reopen':           'REOPEN',
        'ts_held':             'not moved ({n}):',
        'ts_applied':          'applied: {n}, each as a line in the journal',
        'ts_apply_hint':       '--apply will write them to TASKS.md and the journal',
        # ---- plane.py
        'pl_project':          'project: {id} · {url}',
        'pl_no_binding':       'no .plane.json',
        'pl_tasks':            'tasks in the file: {n}',
        'pl_create':           '  create   : {n}  {ids}',
        'pl_update':           '  update   : {n}  {ids}',
        'pl_orphan':           '  in the tracker, but not in the file: {n}  {ids}',
        'pl_conflict':         '  CONFLICT {task}: {why}',
        'pl_tracker_unread1':  'tracker not read — this is only what the file proposes to send.',
        'pl_tracker_unread2':  'Pass a `workitem list` export via --tracker to see the differences.',
        'pl_description':      'Closes case {closes}. {first}\n\nFull description — macstack/history/TASKS.md, task {id}.',
        # ---- uncovered.py / sync-spec.py
        'unc_spec_line':       '        spec: client/USER-CASES.md {id} — {n} acceptance item(s)',
        'ss_script_only':      '  · {n} more — project-language names against Latin ones in the spec, by design ({kinds}). Show: --script',
        # ---- package.py
        'pkg_unknown_section': 'unknown section: {bad}\nknown: {known}',
        'pkg_empty_selection': 'the selection left no sections — package not built',
        'pkg_bad_json':        'not parseable as JSON: {err}',
        'pkg_no_answers':      'the file has no list of answers',
        'pkg_no_file':         'no {path}',
        'pkg_handoff_lines':   'handoff lines named {name}: {n} — exactly one expected',
        'pkg_unknown_flag':    'unknown flag: {flags}',
        'pkg_known_flags':     'known: {flags}',
        'pkg_record_needs_handoff': '--record-url requires --handoff <file name in history/handoffs/>',
        'pkg_url_recorded':    'URL recorded in the handoff line: {h}',
        'pkg_answers':         'answers: {n}  {by}',
        'pkg_dry':             'dry run — nothing written to the journal',
        'pkg_recorded':        'recorded in history/ledger.jsonl — the next package will pre-fill these answers',
        'pkg_ledger_now':      'package for approval: {n} items, version {v}',
        'pkg_ledger_fail':     'ledger not written: {err}',
        # ---- render.py
        'render_usage':        "Usage: render.py [DIR] [--check] [--date YYYY-MM-DD] [--only NAME]\n\n  DIR       the macstack folder (default: macstack)\n  --check   do not write, only say whether the files drifted from the spec (exit 1 on drift)\n  --date    date for the journal lines instead of today's\n  --only    build one document: architecture | index | requirements | test-cases | readme",
        'render_unknown_flag': 'render.py: unknown flag {flag}',
    },
    'ru': {
        'dry_run':        'сухой прогон — ничего не записано',
        'applied':        'применено',
        'wrote':          'записан {path}',
        'unchanged':      '{path} без изменений',
        'would_write':    'был бы записан {path}',
        'refuse_exists':  'отказ перезаписать {path} — передайте --force, чтобы заменить',
        'no_spec':        'нет macstack.json в {dir}',
        'no_folder':      'нет папки macstack/ по пути {dir}',
        'drift':          'РАСХОЖДЕНИЕ с источником: {path}',
        'drift_hint':     'либо файл правили руками, либо источник изменился и никто не пересобрал',
        'in_sync':        'совпадает с источником: {path}',
        'cases_total':    '=== КЕЙСОВ: {n} ===',
        'cases_planned':  'уже запланировано: {n}',
        'cases_audited':  'подтверждено аудитом: {n}',
        'cases_partial':  'аудит нашёл частично или заблокировано: {n}',
        'cases_open':     'НЕ запланировано и НЕ проверено: {n}',
        'cases_await':    'ждёт ответа клиента, в задачи НЕ идёт: {n}',
        'emit_hint':      'запустите ещё раз с --emit, чтобы получить скелеты задач',
        'sections':       'разделов',
        'entities':       'сущностей',
        'table_over':     'таблица вне бюджета: {where} — колонок {cols}, длиннейшая ячейка {chars} символов',
        'lang_off':       'язык: {ratio:.0%} прозы не на {lang}',
        'summary_ok':     'ОК',
        'summary_warn':   'предупреждений: {n}',
        'summary_err':    'ошибок: {n}',
        'usage':          'использование: {usage}',
        # ---- ledger.py
        'ledger_head':         'записей: {n} · предметов: {items}',
        'ledger_by_kind':      'по виду : {v}',
        'ledger_by_doc':       'по файлу: {v}',
        'ledger_last_pkg':     'последний пакет клиенту: {v}',
        'ledger_none_yet':     'не было',
        'ledger_was':          'было: {v}',
        'ledger_nothing':      'ничего не найдено',
        # ---- migrate_ids.py
        'mig_not_project':     'в {root} нет ни USER-CASES.md, ни OPEN-QUESTIONS.md — это не проект macstack',
        'mig_already':         'старой формы id в заголовках нет — проект уже переведён, делать нечего',
        'mig_declared':        'объявлено кейсов: {cases}, вопросов: {opens}',
        'mig_scope':           'кейсы правятся везде; вопросы — только внутри {dir}/ (вне её A4 это размер страницы)',
        'mig_totals':          'файлов: {files}, замен: {n}',
        'mig_nothing_left':    'старой формы не осталось — проект уже переведён, делать нечего',
        'mig_preview':         'это показ. чтобы переписать — добавьте --apply',
        'mig_done':            'переписано. дальше: пересобрать generated/ и прогнать линт',
        # ---- inventory.py
        'inv_no_spec':         'нет {path} — перечислять не по чему: конвенции берутся из software[].category, а не угадываются по дереву файлов',
        'inv_no_software':     'macstack.json не объявляет ни одного software[] — какие конвенции применять, сказать нечем',
        'inv_nothing_found':   'ничего не найдено: {kind} (стек объявляет {sid}) — искали в {pats}',
        'inv_no_convention':   'ни одна конвенция не подошла к объявленному стеку: {stack}. Добавьте пробу в PROBES или назовите категорию точнее.',
        'inv_no_dir':          'нет папки {path}',
        'inv_header':          '{root}  ·  стек: {software}',
        'inv_more':            '… ещё {n}',
        'inv_total':           'всего кандидатов: {n}',
        'inv_hint1':           'Это кандидаты, не выводы. Сопоставьте их с документами:',
        'inv_hint2':           '  нет в документах · нет в коде · противоречит',
        # ---- reconcile.py
        'rec_hole':            'ДЫРА',
        'rec_info':            'инфо',
        'rec_ok':              'ок',
        'rec_coll_roles':      'роли',
        'rec_coll_triggers':   'триггеры',
        'rec_coll_interfaces': 'экраны',
        'rec_counts':          '{label}: в спеке {s}, в документе {d}',
        'rec_dangling':        'метка ведёт на `{x}`, а такой записи в спеке нет',
        'rec_not_screen':      '`{x}` ({kind}) — не экран, описания в UX-UI.md не нужно',
        'rec_spec_only':       '`{x}` есть в спеке, в документе нет',
        'rec_tasks':           'задачи: в спеке {s} (человеческих {h}), в документе {d}',
        'rec_human_missing':   '`{x}` — человеческая задача, в документе нет',
        'rec_doc_only':        '`{x}` есть в документе, в спеке нет',
        'rec_cases':           'кейсы: {n}, из них ничьих по определению ({reserved}) — {r}',
        'rec_orphans':         '{n} кейсов не покрыты ни одним roles[].cases: {ids}',
        'rec_needs_closed':    'needs_from_client — витрина живых пунктов, а держит закрытые: {ids}',
        'rec_needs_ok':        'needs_from_client: {n} записей, все живые',
        'rec_lbl_goals':       'цели',
        'rec_lbl_results':     'результаты',
        'rec_lbl_processes':   'процессы',
        'rec_lbl_integrations': 'интеграции',
        'rec_lbl_workflows':   'workflow',
        'rec_lbl_entities_data': 'сущности данных',
        'rec_lbl_software':    'софт',
        'rec_lbl_entities':    'сущности',
        'rec_lbl_interfaces':  'интерфейсы',
        'rec_none_mentioned':  '{label}: НИ ОДНА из {n} записей не упомянута ни в одном клиентском документе',
        'rec_some_mentioned':  '{label}: упомянуто {a} из {b} · нет: {ids}',
        'rec_all_mentioned':   '{label}: все {n} упомянуты{tech}',
        'rec_tech':            ' (+{n} технических, им там места нет)',
        'rec_arch':            'ARCHITECTURE.md: {label} {a} из {b}',
        'rec_no_testcases':    'TEST-CASES.md: файла нет, покрытие неизвестно',
        'rec_no_cases':        'кейсов не найдено — сверять покрытие не с чем',
        'rec_scenario_cov':    'сценарным тестом покрыто {a} из {b} кейсов',
        'rec_holes':           'дыр: {n}',
        # ---- task_status.py
        'ts_summary':          'задач: {tasks} · кейсов с вердиктом: {verdicts}',
        'ts_agree':            'статусы согласны с вердиктами — двигать нечего',
        'ts_close':            'ЗАКРЫТЬ ',
        'ts_reopen':           'ПЕРЕОТКРЫТЬ',
        'ts_held':             'не двигали ({n}):',
        'ts_applied':          'применено: {n}, каждое — строкой в журнале',
        'ts_apply_hint':       '--apply запишет их в TASKS.md и в журнал',
        # ---- plane.py
        'pl_project':          'проект: {id} · {url}',
        'pl_no_binding':       'нет .plane.json',
        'pl_tasks':            'задач в файле: {n}',
        'pl_create':           '  завести  : {n}  {ids}',
        'pl_update':           '  обновить : {n}  {ids}',
        'pl_orphan':           '  в трекере, но не в файле: {n}  {ids}',
        'pl_conflict':         '  РАСХОЖДЕНИЕ {task}: {why}',
        'pl_tracker_unread1':  'трекер не прочитан — это только то, что файл предлагает отправить.',
        'pl_tracker_unread2':  'Передайте выгрузку `workitem list` через --tracker, чтобы увидеть расхождения.',
        'pl_description':      'Закрывает кейс {closes}. {first}\n\nПолное описание — macstack/history/TASKS.md, задача {id}.',
        # ---- uncovered.py / sync-spec.py
        'unc_spec_line':       '        spec: client/USER-CASES.md {id} — {n} пункт(ов) приёмки',
        'ss_script_only':      '  · ещё {n} — имя на языке проекта против латиницы в спеке, так и задумано ({kinds}). Показать: --script',
        # ---- package.py
        'pkg_unknown_section': 'неизвестный раздел: {bad}\nизвестные: {known}',
        'pkg_empty_selection': 'выбор не оставил ни одного раздела — пакет не собран',
        'pkg_bad_json':        'не разбирается как JSON: {err}',
        'pkg_no_answers':      'в файле нет списка ответов',
        'pkg_no_file':         'нет {path}',
        'pkg_handoff_lines':   'строк handoff с именем {name}: {n} — ожидалась ровно одна',
        'pkg_unknown_flag':    'неизвестный ключ: {flags}',
        'pkg_known_flags':     'известные: {flags}',
        'pkg_record_needs_handoff': '--record-url требует --handoff <имя файла в history/handoffs/>',
        'pkg_url_recorded':    'URL записан в строку handoff: {h}',
        'pkg_answers':         'ответов: {n}  {by}',
        'pkg_dry':             'сухой прогон — в журнал не записано',
        'pkg_recorded':        'записано в history/ledger.jsonl — следующий пакет подставит эти ответы',
        'pkg_ledger_now':      'пакет на согласование: {n} пунктов, версия {v}',
        'pkg_ledger_fail':     'ledger не записан: {err}',
        # ---- render.py
        'render_usage':        'Использование: render.py [КАТАЛОГ] [--check] [--date ГГГГ-ММ-ДД] [--only ИМЯ]\n\n  КАТАЛОГ   папка macstack (по умолчанию: macstack)\n  --check   не писать, а сказать, разошлись ли файлы со спекой (код 1 при расхождении)\n  --date    дата для строк журнала вместо сегодняшней\n  --only    собрать один документ: architecture | index | requirements | test-cases | readme',
        'render_unknown_flag': 'render.py: неизвестный флаг {flag}',
    },
    'de': {
        'dry_run':        'Probelauf — nichts geschrieben',
        'applied':        'angewendet',
        'wrote':          '{path} geschrieben',
        'unchanged':      '{path} unverändert',
        'would_write':    'würde {path} schreiben',
        'refuse_exists':  '{path} wird nicht überschrieben — mit --force ersetzen',
        'no_spec':        'keine macstack.json unter {dir}',
        'no_folder':      'kein macstack/-Ordner unter {dir}',
        'drift':          'WEICHT von der Quelle ab: {path}',
        'drift_hint':     'entweder von Hand bearbeitet, oder die Quelle hat sich geändert',
        'in_sync':        'stimmt mit der Quelle überein: {path}',
        'cases_total':    '=== FÄLLE: {n} ===',
        'cases_planned':  'bereits geplant: {n}',
        'cases_audited':  'durch Audit bestätigt: {n}',
        'cases_partial':  'Audit: teilweise oder blockiert: {n}',
        'cases_open':     'NICHT geplant und NICHT geprüft: {n}',
        'cases_await':    'wartet auf den Kunden, KEINE Aufgabe: {n}',
        'emit_hint':      'erneut mit --emit ausführen für Aufgabenskelette',
    },
    'uk': {
        'dry_run':        'сухий прогін — нічого не записано',
        'applied':        'застосовано',
        'wrote':          'записано {path}',
        'unchanged':      '{path} без змін',
        'would_write':    'було б записано {path}',
        'refuse_exists':  'відмова перезаписати {path} — передайте --force',
        'no_spec':        'немає macstack.json у {dir}',
        'no_folder':      'немає теки macstack/ за шляхом {dir}',
        'drift':          'РОЗБІЖНІСТЬ із джерелом: {path}',
        'drift_hint':     'або файл правили руками, або джерело змінилося і ніхто не перезібрав',
        'in_sync':        'збігається з джерелом: {path}',
        'cases_total':    '=== КЕЙСІВ: {n} ===',
        'cases_planned':  'уже заплановано: {n}',
        'cases_audited':  'підтверджено аудитом: {n}',
        'cases_partial':  'аудит знайшов частково або заблоковано: {n}',
        'cases_open':     'НЕ заплановано і НЕ перевірено: {n}',
        'cases_await':    'чекає на відповідь клієнта, у задачі НЕ йде: {n}',
        'emit_hint':      'запустіть ще раз із --emit, щоб отримати скелети задач',
    },
}


def msg(lang, key, **kw):
    """One tool-output string. Falls back to English per key, never raises on a
    missing translation — a untranslated diagnostic is worth more than a crash."""
    table = CAT.get(lang) or {}
    s = table.get(key) or CAT[DEFAULT].get(key) or key
    try:
        return s.format(**kw)
    except (KeyError, IndexError, ValueError):
        return s


def out(lang, key, **kw):
    print(msg(lang, key, **kw))
