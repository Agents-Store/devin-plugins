// The deep-qa Playwright fixture. Specs import { test, expect, checkA11y } from here, never from '@playwright/test'.
//
// It holds the browser to the scope (the route allowlist, closed WebSockets, no service workers; the Chromium
// host-resolver rule in playwright.config.ts catches what routes cannot see, such as redirect hops) and records
// oracles: page errors, 5xx responses and failed requests. Everything is attached to the test as
// `deep-qa-oracles`; axe results are attached as `deep-qa-axe`. Erasable TypeScript only.
//
// Use the `context` and `page` fixtures only. A context made by hand (browser.newContext(), a manual launch) is not
// routed, and API requests (the `request` fixture, page.request, context.request, route.fetch) never pass through
// the routes: with a policy they are refused here at run time, and pw_project.py test refuses a spec that reaches
// for them before it runs anything.
import { test as base, expect } from '@playwright/test';
import type { Page, Route, WebSocketRoute } from '@playwright/test';
import { AxeBuilder } from '@axe-core/playwright';
import { readFileSync } from 'node:fs';
import { allowed } from './policy.ts';
import type { Policy } from './policy.ts';

// `codify.py write` copies this file into a project's own tests with REQUIRE_POLICY set to false.
export const REQUIRE_POLICY = true;

const MAX_ENTRIES = 1000;
const MAX_TEXT = 400;
const BLOCKED_BY_US = /blocked_?by_?client/i;
const API_METHODS = ['get', 'post', 'put', 'patch', 'delete', 'head', 'fetch', '_innerFetch', 'storageState'];
const API_DENIED =
  'deep-qa: API requests (the request fixture, page.request, context.request, route.fetch) are not allowed: ' +
  'they bypass the browser origin policy. Drive the app through the page.';
const AXE_TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'];

type Entry = Record<string, unknown>;
type State = { policy: Policy | null; oracles: Entry[]; blocked: Entry[] };

function clip(value: unknown): string {
  return String(value ?? '').slice(0, MAX_TEXT);
}

function push(list: Entry[], entry: Entry): void {
  if (list.length < MAX_ENTRIES) list.push(entry);
}

function originOf(url: string): string {
  try {
    return new URL(url).origin;
  } catch {
    return 'invalid';
  }
}

function pathOf(url: string): string {
  try {
    return new URL(url).pathname;
  } catch {
    return 'invalid';
  }
}

// Replaces owner.request (a page's or a context's APIRequestContext) with a proxy whose request methods throw;
// what Playwright itself reads from it (tracing, dispose) passes through.
function denyApiRequests(owner: any): void {
  const original = owner.request;
  if (!original) return;
  const guard = new Proxy(original, {
    get(target, prop) {
      if (typeof prop === 'string' && API_METHODS.includes(prop)) {
        return () => {
          throw new Error(API_DENIED);
        };
      }
      const value = Reflect.get(target, prop, target);
      return typeof value === 'function' ? value.bind(target) : value;
    },
  });
  Object.defineProperty(owner, 'request', { value: guard, configurable: true, writable: true });
}

function loadPolicy(): Policy | null {
  const file = process.env.DEEP_QA_POLICY;
  if (!file) {
    if (REQUIRE_POLICY) throw new Error('DEEP_QA_POLICY is not set: run specs through pw_project.py test');
    return null;
  }
  const policy = JSON.parse(readFileSync(file, 'utf8')) as Policy;
  if (!Array.isArray(policy.targets) || !Array.isArray(policy.third_party)) {
    throw new Error('DEEP_QA_POLICY is not a browser policy');
  }
  return policy;
}

export const test = base.extend<{ _deepQa: State }>({
  _deepQa: [
    async ({}, use, testInfo) => {
      const state: State = { policy: loadPolicy(), oracles: [], blocked: [] };
      await use(state);
      await testInfo.attach('deep-qa-oracles', {
        body: JSON.stringify({ oracles: state.oracles, blocked: state.blocked }),
        contentType: 'application/json',
      });
    },
    { auto: true },
  ],

  // The HAR keeps method, URL, status and headers, no bodies. It records secrets too, so after each attempt, before anything reads
  // the file, pw_project.py removes the values of Authorization, Proxy-Authorization, Cookie and Set-Cookie headers (and a few
  // other credential headers) and of every cookie.
  contextOptions: async ({ contextOptions }, use, testInfo) => {
    await use({
      ...contextOptions,
      serviceWorkers: 'block',
      recordHar: { path: testInfo.outputPath('network.har'), content: 'omit' },
    });
  },

  request: async ({ request, _deepQa }, use) => {
    if (_deepQa.policy) throw new Error(API_DENIED);
    await use(request);
  },

  context: async ({ context, _deepQa }, use) => {
    const { policy, blocked } = _deepQa;
    if (policy) {
      denyApiRequests(context);
      await context.route(/.*/, async (route: Route) => {
        const request = route.request();
        if (allowed(policy, request.url(), request.method())) {
          await route.continue();
          return;
        }
        push(blocked, { origin: originOf(request.url()), method: request.method() });
        await route.abort('blockedbyclient');
      });
      await context.routeWebSocket(/.*/, (ws: WebSocketRoute) => {
        if (allowed(policy, ws.url())) {
          ws.connectToServer();
          return;
        }
        push(blocked, { origin: originOf(ws.url()), method: 'WEBSOCKET' });
        ws.close({ code: 1008, reason: 'deep-qa policy' });
      });
    }
    await use(context);
  },

  page: async ({ page, context, _deepQa, baseURL }, use) => {
    const { policy, oracles } = _deepQa;
    // a response from the scope's own origins; without a policy, from the base URL's origin. A production target that the scope
    // allows only to observe sits in `third_party` (reads only) and is listed again in `read_only_targets`: it is the app's own.
    const readOnly = policy ? { ...policy, targets: policy.read_only_targets ?? [], third_party: [] } : null;
    const firstParty = (url: string): boolean =>
      policy
        ? /^https?:/i.test(url) && (allowed(policy, url, 'POST') || allowed(readOnly!, url))
        : !!baseURL && originOf(url) === originOf(baseURL);
    const hooked = new WeakSet<object>();
    const hook = (target: Page): void => {
      if (hooked.has(target)) return;
      hooked.add(target);
      if (policy) denyApiRequests(target);
      target.on('pageerror', (error: unknown) => {
        push(oracles, { oracle: 'pageerror', message: clip((error as Error)?.message ?? error) });
      });
      target.on('response', (response) => {
        const status = response.status();
        if (status >= 500 && firstParty(response.url())) {
          push(oracles, { oracle: 'http-5xx', method: response.request().method(), path: pathOf(response.url()), status });
        }
      });
      target.on('requestfailed', (request) => {
        const error = request.failure()?.errorText ?? '';
        if (BLOCKED_BY_US.test(error)) return;
        push(oracles, {
          oracle: 'request-failed',
          method: request.method(),
          origin: originOf(request.url()),
          path: pathOf(request.url()),
          error: clip(error),
          navigation: request.isNavigationRequest(),   // a navigation the spec left behind ends in ERR_ABORTED: the importer does not count it
        });
      });
    };
    hook(page);
    context.on('page', hook);
    await use(page);
  },
});

export { expect };

// Runs axe against the page and attaches the page's path and the violations as `deep-qa-axe`; the page HTML is never attached.
// A test that calls it several times attaches several; the importer reads every one.
// A scan that cannot run, or that evaluated no rule at all, throws 'axe canary failed': silence is not a pass.
export async function checkA11y(page: Page): Promise<Entry[]> {
  let results: any;
  try {
    results = await new AxeBuilder({ page }).withTags(AXE_TAGS).analyze();
  } catch (error) {
    throw new Error('axe canary failed: ' + clip((error as Error)?.message ?? error));
  }
  if (!results || !Array.isArray(results.passes) || !Array.isArray(results.violations)) {
    throw new Error('axe canary failed: the scan returned no passes');
  }
  if (results.passes.length + results.violations.length === 0) {
    throw new Error('axe canary failed: the scan evaluated no rule');
  }
  const violations: Entry[] = results.violations.map((violation: any) => ({
    id: violation.id,
    impact: violation.impact ?? null,
    help: clip(violation.help),
    helpUrl: violation.helpUrl,
    nodes: (violation.nodes ?? []).slice(0, 50).map((node: any) => ({
      target: node.target,
      failureSummary: clip(node.failureSummary),
    })),
  }));
  // `url` is the page's path only (no query, no host): the importer files the same rule on two pages as two candidates
  await base.info().attach('deep-qa-axe', {
    body: JSON.stringify({ url: pathOf(page.url()), violations }),
    contentType: 'application/json',
  });
  return violations;
}
