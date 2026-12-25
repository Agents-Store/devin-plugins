// deep-qa launch environment for a Mini App that is built with @tma.js/sdk 3.3.0.
//
// A generated spec injects, in this order, before any script of the page: the launch data (`window.__tgLaunch`), the pinned SDK's browser build
// (`dist/index.iife.js`, which defines `window.tmajs.sdk`) and this file. This file calls `mockTelegramEnv({ launchParams, onEvent, resetPostMessage })`
// exactly once. `resetPostMessage` is true because `mockTelegramEnv` wraps `postMessage` on every call. `onEvent` records each Mini Apps method the SDK
// asks for in `window.__tgCalls` (as `sdk.<method>`, bounded like the stub's record) and never calls `next`, so nothing is posted to a parent window.
(function () {
  'use strict';
  var root = window;
  if (root.__tgLaunchEnvDone) { return; }
  var launch = root.__tgLaunch;
  if (!launch || typeof launch.launchParams !== 'string') { root.__tgLaunchError = 'no-launch'; return; }
  var sdk = root.tmajs && root.tmajs.sdk;
  if (!sdk || typeof sdk.mockTelegramEnv !== 'function') { root.__tgLaunchError = 'no-sdk'; return; }
  root.__tgLaunchEnvDone = true;

  var MAX_CALLS = 500;
  var calls = root.__tgCalls || (root.__tgCalls = []);
  if (typeof root.__tgDropped !== 'number') { root.__tgDropped = 0; }

  function text(value) {
    return typeof value === 'string' ? (value.length > 200 ? value.slice(0, 200) + '...' : value) : null;
  }

  try {
    sdk.mockTelegramEnv({
      launchParams: launch.launchParams,
      onEvent: function (event) {
        if (calls.length >= MAX_CALLS) { root.__tgDropped += 1; return; }
        var params = event && event.params;
        var shown = null;
        try { shown = params === undefined ? null : text(JSON.stringify(params)); } catch (error) { shown = '[unreadable]'; }
        calls.push({ n: calls.length + root.__tgDropped, m: 'sdk.' + (text(event && event.name) || 'unknown').slice(0, 64), a: [shown] });
      },
      resetPostMessage: true
    });
  } catch (error) {
    root.__tgLaunchError = 'mock-failed: ' + (text(error && error.message) || 'error');
  }
})();
