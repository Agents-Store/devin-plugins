// The fixed code behind a generated Mini App spec (`specs/tg-miniapp-<mode>.spec.ts`). Part of the plugin: it is copied, never generated, and no value of a run is ever
// written into it. It is imported by a spec through a relative path, so `pw_project.py test` scans it like any helper (no `request`, `browser` or `process`; no Node network).
// Erasable TypeScript only, as the deep-qa fixture. Everything the page records or sends is hostile input: this file bounds it (counts, lengths, depth) and never keeps a value
// of initData: a secret is replaced by `***` before anything is recorded.
// The browser side is two files of the plugin, the stub of `telegram-web-app.js` and (for an SDK app) the launch environment; both are handed in by the spec as text.

export const RUN_SCHEMA = 'deep-qa/tg-miniapp-run@1';
export const ATTACHMENT = 'deep-qa-miniapp';
export const SCRIPT_HOST = 'telegram.org';
export const SCRIPT_PATH = '/js/telegram-web-app.js';
const MAX_CALLS = 500;
const MAX_HITS = 50;
const MAX_LINKS = 300;
const MAX_ORIGINS = 50;
const MAX_TEXT = 200;
const MAX_PENDING = 2000;
const MAX_ATTACHMENT = 900000;
const TELEGRAM_HOSTS = ['t.me', 'telegram.me', 'telegram.org', 'core.telegram.org', 'web.telegram.org'];

// The one URL the route answers: the client script a Mini App page loads, `https://telegram.org/js/telegram-web-app.js` with or without a query (`?65`, `?v=a/b`). It is judged on the parsed host and pathname, never on a
// glob over the whole address: a glob misses a query that holds a `/` and matches `.map` files, other hosts that end in the name and an app's own copy under `/static/`. A copy that an app serves itself is not
// replaced (it is the app's code): use the SDK launch environment for such an app.
export function isTelegramScript(url: URL): boolean {
  return url.protocol === 'https:' && url.hostname === SCRIPT_HOST && url.port === '' && url.pathname === SCRIPT_PATH;
}

function clip(value: unknown, limit = MAX_TEXT): string {
  const text = typeof value === 'string' ? value : String(value ?? '');
  return text.length > limit ? text.slice(0, limit) + '...' : text;
}

function decoded(text: string): string {
  try {
    return decodeURIComponent(text);
  } catch {
    return text;
  }
}

// ---------------------------------------------------------------- secrets

// The strings that stand for a signed initData: the whole string, its `hash` and `signature` values, and the whole string percent-encoded.
export function secretsOf(initData: string): string[] {
  if (typeof initData !== 'string' || initData === '') return [];
  const found = [initData, encodeURIComponent(initData)];
  try {
    const params = new URLSearchParams(initData);
    for (const key of ['hash', 'signature']) {
      const value = params.get(key);
      if (value && value.length >= 16) found.push(value);
    }
  } catch {
    // a string that is not a query string has only its own text as a secret
  }
  return Array.from(new Set(found)).sort((a, b) => b.length - a.length);
}

// initData as evidence: every field as sent, with the values of `hash` and `signature` hidden (they work as credentials until `auth_date` is stale).
export function maskedInitData(initData: string): string {
  if (typeof initData !== 'string' || initData === '') return '';
  try {
    const params = new URLSearchParams(initData);
    for (const key of ['hash', 'signature']) {
      if (params.has(key)) params.set(key, '***');
    }
    return params.toString();
  } catch {
    return '***';
  }
}

export function redact(text: string, secrets: string[]): string {
  let out = String(text);
  for (const secret of secrets) out = out.split(secret).join('***');
  return out;
}

function holds(text: string, secrets: string[]): boolean {
  return secrets.some((secret) => text.includes(secret) || decoded(text).includes(secret));
}

// ---------------------------------------------------------------- where does initData travel

// `req` is `{method, url, headers (lower-case names), postData}`; the answer lists every place the request carries a secret: a `path`, a `query` value, a `header`, or the body as `json`, `form` or `body`.
// It records names only, never a value, and the first 16 characters of what stands before the secret in a header (`tma `, `Bearer `).
export function classifyRequest(req: any, secrets: string[]): any[] {
  const hits: any[] = [];
  if (secrets.length === 0) return hits;
  let url: URL;
  try {
    url = new URL(String(req.url));
  } catch {
    return hits;
  }
  if (holds(url.pathname, secrets)) hits.push({ where: 'path', name: '', prefix: '' });
  let inQuery = false;
  url.searchParams.forEach((value, key) => {
    if (holds(value, secrets) || holds(key, secrets)) {
      inQuery = true;
      hits.push({ where: 'query', name: clip(redact(key, secrets), 64), prefix: '' });
    }
  });
  if (!inQuery && holds(url.search, secrets)) hits.push({ where: 'query', name: '', prefix: '' });
  const headers = req.headers && typeof req.headers === 'object' ? req.headers : {};
  for (const name of Object.keys(headers)) {
    const value = String(headers[name]);
    if (holds(value, secrets)) {
      const at = secrets.map((secret) => value.indexOf(secret)).filter((n) => n >= 0).sort((a, b) => a - b)[0];
      hits.push({ where: 'header', name: clip(name.toLowerCase(), 64), prefix: at === undefined ? '' : clip(redact(value.slice(0, at), secrets), 16) });
    }
  }
  const body = typeof req.postData === 'string' ? req.postData : '';
  if (body !== '' && holds(body, secrets)) {
    const place = inJson(body, secrets);
    if (place !== null) {
      hits.push({ where: 'json', name: clip(redact(place, secrets), 64), prefix: '' });
    } else {
      const field = inForm(body, secrets);
      hits.push(field !== null ? { where: 'form', name: clip(redact(field, secrets), 64), prefix: '' } : { where: 'body', name: '', prefix: '' });
    }
  }
  return hits;
}

function inJson(body: string, secrets: string[]): string | null {
  let parsed: any;
  try {
    parsed = JSON.parse(body);
  } catch {
    return null;
  }
  let budget = 500;
  const walk = (node: any, path: string, depth: number): string | null => {
    if (--budget < 0 || depth > 6) return null;
    if (typeof node === 'string') return holds(node, secrets) ? path : null;
    if (node && typeof node === 'object') {
      for (const key of Object.keys(node)) {
        const inner = walk(node[key], path === '' ? key : path + '.' + key, depth + 1);
        if (inner !== null) return inner;
      }
    }
    return null;
  };
  return walk(parsed, '', 0);
}

function inForm(body: string, secrets: string[]): string | null {
  try {
    for (const [key, value] of new URLSearchParams(body)) {
      if (holds(value, secrets)) return key;
    }
  } catch {
    return null;
  }
  return null;
}

// ---------------------------------------------------------------- links to other origins

// `items` is `[{via, url}]`: where a page links to (`a`, `iframe`, `form`) or a Mini App method opened (`openLink`, `openTelegramLink`). The answer is one row per http(s) origin that is not the app's own.
export function foreignOrigins(appUrl: string, items: any[]): any[] {
  let own = '';
  try {
    own = new URL(appUrl).origin;
  } catch {
    return [];
  }
  const rows = new Map<string, any>();
  for (const item of (items || []).slice(0, MAX_LINKS)) {
    let url: URL;
    try {
      url = new URL(String(item && item.url));
    } catch {
      continue;
    }
    if ((url.protocol !== 'http:' && url.protocol !== 'https:') || url.origin === own) continue;
    const row = rows.get(url.origin) || { origin: url.origin, via: [], count: 0, telegram_own: TELEGRAM_HOSTS.includes(url.hostname) };
    const via = clip(item.via, 16);
    if (!row.via.includes(via)) row.via.push(via);
    row.count += 1;
    if (rows.size < MAX_ORIGINS || rows.has(url.origin)) rows.set(url.origin, row);
  }
  return Array.from(rows.values()).sort((a, b) => (a.origin < b.origin ? -1 : 1));
}

// ---------------------------------------------------------------- the browser: routes, init scripts, watching

// Answers the Telegram client script with the stub, so no request reaches telegram.org; sets the launch data and, for an SDK app, the pinned SDK and the launch environment, before any script of the page runs; and
// starts watching the requests for initData. `assets` is `{stub, env, sdk}` (text).
export async function begin(page: any, cfg: any, assets: any): Promise<any> {
  await page.route((url: URL) => isTelegramScript(url), (route: any) => route.fulfill({ status: 200, contentType: 'application/javascript; charset=utf-8', body: assets.stub }));
  await page.addInitScript((launch: any) => {
    (window as any).__tgLaunch = launch;
  }, cfg.launch);
  if (cfg.sdk) {
    await page.addInitScript({ content: assets.sdk });
    await page.addInitScript({ content: assets.env });
  }
  const secrets = secretsOf(cfg.launch.initData);
  const watch: any = { seen: 0, hits: [], dropped: 0, pending: [], secrets, own: new URL(cfg.url).origin };
  page.on('request', (req: any) => {
    watch.seen += 1;
    if (secrets.length === 0 || watch.pending.length >= MAX_PENDING) return;
    watch.pending.push(
      (async () => {
        let headers: any = {};
        try {
          headers = await req.allHeaders();
        } catch {
          headers = req.headers();
        }
        const found = classifyRequest({ method: req.method(), url: req.url(), headers, postData: req.postData() }, secrets);
        if (found.length === 0) return;
        let origin = '';
        let path = '';
        try {
          const url = new URL(req.url());
          origin = url.origin;
          path = redact(url.pathname, secrets);
        } catch {
          // an address that cannot be read has no origin or path to keep
        }
        for (const hit of found) {
          if (watch.hits.length >= MAX_HITS) {
            watch.dropped += 1;
          } else {
            watch.hits.push({ method: clip(req.method(), 8), same_origin: origin === watch.own, path: clip(path, 300), ...hit });
          }
        }
      })(),
    );
  });
  return watch;
}

// The steps of a spec: data, never code. `step.op` is one of a fixed set; every other field is a value for a Playwright call.
export async function runSteps(page: any, expect: any, steps: any[]): Promise<void> {
  for (const step of steps) {
    switch (step.op) {
      case 'click':
        await page.locator(step.selector).click();
        break;
      case 'fill':
        await page.locator(step.selector).fill(step.text);
        break;
      case 'press':
        await page.keyboard.press(step.key);
        break;
      case 'expect-text':
        await expect(page.locator('body')).toContainText(step.text);
        break;
      case 'expect-visible':
        await expect(page.locator(step.selector)).toBeVisible();
        break;
      case 'expect-call':
        await expect.poll(async () => countCalls(await readCalls(page), step.name)).toBeGreaterThanOrEqual(step.min ?? 1);
        break;
      case 'fire':
        await page.evaluate(([event, payload]: any[]) => {
          const fire = (window as any).__tgFire;
          if (typeof fire === 'function') fire(event, payload);
        }, [step.event, step.payload ?? null]);
        break;
      default:
        throw new Error('deep-qa: a step that is not part of the schema');
    }
  }
}

async function readCalls(page: any): Promise<any> {
  try {
    return await page.evaluate(() => {
      const w = window as any;
      return { calls: Array.isArray(w.__tgCalls) ? w.__tgCalls.slice(0, 500) : [], dropped: Number(w.__tgDropped) || 0, error: typeof w.__tgLaunchError === 'string' ? w.__tgLaunchError.slice(0, 120) : null };
    });
  } catch {
    return { calls: [], dropped: 0, error: 'unreadable' };
  }
}

export function countCalls(read: any, name: string): number {
  return (read.calls || []).filter((call: any) => call && call.m === name).length;
}

async function readLinks(page: any): Promise<any[]> {
  try {
    return await page.evaluate(() => {
      const out: any[] = [];
      const add = (via: string, value: unknown) => {
        if (typeof value === 'string' && out.length < 300) out.push({ via, url: value.slice(0, 500) });
      };
      document.querySelectorAll('a[href]').forEach((el: any) => add('a', el.href));
      document.querySelectorAll('iframe[src]').forEach((el: any) => add('iframe', el.src));
      document.querySelectorAll('form[action]').forEach((el: any) => add('form', el.action));
      return out;
    });
  } catch {
    return [];
  }
}

// The result of one run, bounded and free of any initData value, attached to the test as `deep-qa-miniapp`. Call it in a `finally`: a spec that failed halfway still reports what it saw.
export async function finish(page: any, testInfo: any, cfg: any, watch: any): Promise<any> {
  await Promise.allSettled(watch.pending);
  const read = await readCalls(page);
  const calls = (read.calls || []).slice(0, MAX_CALLS);
  const links = (await readLinks(page)).concat(
    calls.filter((call: any) => call && (call.m === 'openLink' || call.m === 'openTelegramLink') && call.a && typeof call.a[0] === 'string').map((call: any) => ({ via: call.m, url: call.a[0] })),
  );
  const result: any = {
    schema: RUN_SCHEMA,
    mode: cfg.mode,
    sdk: !!cfg.sdk,
    app_origin: watch.own,
    launch: { platform: cfg.launch.platform, version: cfg.launch.version, has_init_data: cfg.launch.initData !== '', init_data: maskedInitData(cfg.launch.initData), launch_error: read.error },
    calls,
    calls_dropped: read.dropped,
    requests_seen: watch.seen,
    init_data_requests: watch.hits,
    init_data_requests_dropped: watch.dropped,
    foreign_links: foreignOrigins(cfg.url, links),
  };
  // a report keeps an attachment of at most a mebibyte: a record that is larger loses calls from its end (and says how many) instead of the whole result
  let text = JSON.stringify(result);
  while (text.length > MAX_ATTACHMENT && result.calls.length > 0) {
    const keep = Math.floor(result.calls.length / 2);
    result.calls_dropped += result.calls.length - keep;
    result.calls = result.calls.slice(0, keep);
    text = JSON.stringify(result);
  }
  await testInfo.attach(ATTACHMENT, { body: text, contentType: 'application/json' });
  return result;
}
