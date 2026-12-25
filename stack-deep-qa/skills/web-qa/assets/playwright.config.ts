// Playwright config of a deep-qa spec project. pw_project.py test sets DEEP_QA_BASE_URL, DEEP_QA_POLICY and
// PLAYWRIGHT_JSON_OUTPUT_FILE, and runs this through the guard.
import { defineConfig } from '@playwright/test';
import { readFileSync } from 'node:fs';

const policyFile = process.env.DEEP_QA_POLICY;
if (!policyFile) throw new Error('DEEP_QA_POLICY is not set: run specs through pw_project.py test');
const policy = JSON.parse(readFileSync(policyFile, 'utf8'));

// A click or a fill on an element that is not there ends after this long, not after the whole test timeout (30 s by default):
// the failure then reads "Timeout 10000ms exceeded ... waiting for locator", which pw_results.py files as a heal item.
// DEEP_QA_ACTION_TIMEOUT_MS overrides it; anything but a positive integer is ignored.
const asked = process.env.DEEP_QA_ACTION_TIMEOUT_MS ?? '';
const actionTimeout = /^[1-9]\d*$/.test(asked) ? Number(asked) : 10000;

export default defineConfig({
  testDir: 'specs',
  workers: 1,
  retries: 0,
  reporter: [['list'], ['json']],
  use: {
    baseURL: process.env.DEEP_QA_BASE_URL,
    actionTimeout,
    // no trace and no video: they hold typed values and request headers, and nothing outside the project folder may keep them
    // (the fixture's HAR is kept: pw_project.py empties its secret header values and cookies after each attempt)
    trace: 'off',
    video: 'off',
    screenshot: 'only-on-failure',
    serviceWorkers: 'block',
    // Chromium answers every host name that the scope does not list with "not found", redirect hops included
    launchOptions: { args: ['--host-resolver-rules=' + policy.host_resolver_rules] },
  },
});
