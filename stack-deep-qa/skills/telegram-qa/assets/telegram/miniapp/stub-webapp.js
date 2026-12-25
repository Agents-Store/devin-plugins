// deep-qa stub of https://telegram.org/js/telegram-web-app.js: `window.Telegram.WebApp` for a Mini App under test.
//
// The Playwright route of a generated Mini App spec answers a request for the official script (https, host telegram.org, path `/js/telegram-web-app.js`, any query) with this file, so no request reaches telegram.org.
// A copy that the app serves itself is the app's own code: it runs for real, and its calls are not recorded.
// It reads the launch data that the spec's init script put in `window.__tgLaunch` (`mode`, `initData`, `version`, `platform`, `themeParams`) and records every
// method call in `window.__tgCalls`: `{n, m, a, x?}` (a sequence number, `Object.Method`, at most four arguments and an optional note). The record is bounded
// (500 calls, 200 characters a text, depth 3, 20 keys or items) and is hostile input to whoever reads it: the page chooses every byte of it.
// This file sends nothing anywhere: it never opens a connection, never posts a message and never starts a request. `window.__tgFire(event, payload)`
// calls the handlers the app registered (`onEvent`, `MainButton.onClick`, `BackButton.onClick`) the way the client would.
(function () {
  'use strict';
  var root = typeof window !== 'undefined' ? window : globalThis;
  if (root.Telegram && root.Telegram.WebApp && root.Telegram.WebApp.__deepQaStub) { return; }

  var MAX_CALLS = 500, MAX_TEXT = 200, MAX_DEPTH = 3, MAX_KEYS = 20, MAX_ITEMS = 20, MAX_HANDLERS = 50, MAX_DATA_BYTES = 4096;
  var launch = root.__tgLaunch && typeof root.__tgLaunch === 'object' ? root.__tgLaunch : {};
  var calls = root.__tgCalls || (root.__tgCalls = []);
  if (typeof root.__tgDropped !== 'number') { root.__tgDropped = 0; }
  if (!root.__tgLaunch) { root.__tgLaunchError = 'no-launch'; }

  function snap(value, depth) {
    try {
      if (value === null || value === undefined) { return null; }
      var kind = typeof value;
      if (kind === 'string') { return value.length > MAX_TEXT ? value.slice(0, MAX_TEXT) + '...' : value; }
      if (kind === 'number') { return isFinite(value) ? value : String(value); }
      if (kind === 'boolean') { return value; }
      if (kind === 'function') { return '[function]'; }
      if (kind !== 'object') { return '[' + kind + ']'; }
      if (depth >= MAX_DEPTH) { return '[object]'; }
      if (Array.isArray(value)) {
        var items = [];
        for (var i = 0; i < value.length && i < MAX_ITEMS; i++) { items.push(snap(value[i], depth + 1)); }
        return items;
      }
      var out = {}, count = 0;
      for (var key in value) {
        if (!Object.prototype.hasOwnProperty.call(value, key) || key === '__proto__') { continue; }
        if (++count > MAX_KEYS) { break; }
        out[String(key).slice(0, 64)] = snap(value[key], depth + 1);
      }
      return out;
    } catch (error) {
      return '[unreadable]';
    }
  }

  function record(name, args, note) {
    if (calls.length >= MAX_CALLS) { root.__tgDropped += 1; return; }
    var entry = { n: calls.length + root.__tgDropped, m: name, a: [] };
    for (var i = 0; i < args.length && i < 4; i++) { entry.a.push(snap(args[i], 0)); }
    if (note) { entry.x = note; }
    calls.push(entry);
  }

  var handlers = {}, handlerCount = 0;
  function addHandler(type, callback) {
    if (typeof callback !== 'function' || handlerCount >= MAX_HANDLERS) { return; }
    var list = handlers[type] || (handlers[type] = []);
    if (list.indexOf(callback) < 0) { list.push(callback); handlerCount += 1; }
  }
  function removeHandler(type, callback) {
    var list = handlers[type] || [];
    var at = list.indexOf(callback);
    if (at >= 0) { list.splice(at, 1); handlerCount -= 1; }
  }
  function fire(type, payload) {
    var list = (handlers[type] || []).slice();
    record('fire', [type, payload]);
    list.forEach(function (callback) {
      try { callback.call(WebApp, payload); } catch (error) { setTimeout(function () { throw error; }, 0); }   // an error of the app's own handler stays an error of the page
    });
  }
  root.__tgFire = fire;

  function parseInitData(text) {
    var out = {};
    if (typeof text !== 'string' || text === '') { return out; }
    try {
      new URLSearchParams(text).forEach(function (value, key) {
        if (key === '__proto__') { return; }
        if (key === 'user' || key === 'receiver' || key === 'chat') {
          try { out[key] = JSON.parse(value); } catch (error) { out[key] = value; }
        } else if (key === 'auth_date') {
          out[key] = Number(value);
        } else {
          out[key] = value;
        }
      });
    } catch (error) { /* a string that is not a query string leaves the object empty */ }
    return out;
  }

  function compareVersions(a, b) {
    var x = String(a).split('.'), y = String(b).split('.');
    for (var i = 0; i < 3; i++) {
      var d = (parseInt(x[i], 10) || 0) - (parseInt(y[i], 10) || 0);
      if (d !== 0) { return d > 0 ? 1 : -1; }
    }
    return 0;
  }

  function bytes(text) {
    try { return new TextEncoder().encode(text).length; } catch (error) { return String(text).length; }
  }

  function method(name, body) {
    return function () {
      record(name, arguments);
      return body ? body.apply(this, arguments) : undefined;
    };
  }

  function button(prefix, event, state) {
    var self = {
      onClick: function (callback) { record(prefix + '.onClick', []); addHandler(event, callback); return self; },
      offClick: function (callback) { record(prefix + '.offClick', []); removeHandler(event, callback); return self; },
      show: function () { record(prefix + '.show', []); self.isVisible = true; return self; },
      hide: function () { record(prefix + '.hide', []); self.isVisible = false; return self; }
    };
    for (var key in state) { self[key] = state[key]; }
    return self;
  }

  var MainButton = button('MainButton', 'mainButtonClicked', { text: 'CONTINUE', color: '#2481cc', textColor: '#ffffff', isVisible: false, isActive: true, isProgressVisible: false, hasShineEffect: false });
  MainButton.setText = function (text) { record('MainButton.setText', [text]); MainButton.text = String(text); return MainButton; };
  MainButton.enable = function () { record('MainButton.enable', []); MainButton.isActive = true; return MainButton; };
  MainButton.disable = function () { record('MainButton.disable', []); MainButton.isActive = false; return MainButton; };
  MainButton.showProgress = function (leaveActive) { record('MainButton.showProgress', [leaveActive]); MainButton.isProgressVisible = true; return MainButton; };
  MainButton.hideProgress = function () { record('MainButton.hideProgress', []); MainButton.isProgressVisible = false; return MainButton; };
  MainButton.setParams = function (params) {
    record('MainButton.setParams', [params]);
    if (params && typeof params === 'object') {
      if (typeof params.text === 'string') { MainButton.text = params.text; }
      if (typeof params.is_visible === 'boolean') { MainButton.isVisible = params.is_visible; }
      if (typeof params.is_active === 'boolean') { MainButton.isActive = params.is_active; }
    }
    return MainButton;
  };
  var SecondaryButton = button('SecondaryButton', 'secondaryButtonClicked', { text: 'Cancel', isVisible: false, isActive: true, isProgressVisible: false, position: 'left' });
  SecondaryButton.setText = function (text) { record('SecondaryButton.setText', [text]); SecondaryButton.text = String(text); return SecondaryButton; };
  SecondaryButton.setParams = function (params) { record('SecondaryButton.setParams', [params]); return SecondaryButton; };
  var BackButton = button('BackButton', 'backButtonClicked', { isVisible: false });
  var SettingsButton = button('SettingsButton', 'settingsButtonClicked', { isVisible: false });

  var launchMode = typeof launch.mode === 'string' ? launch.mode : 'direct-link';
  var initData = typeof launch.initData === 'string' ? launch.initData : '';
  var theme = launch.themeParams && typeof launch.themeParams === 'object' ? launch.themeParams : {};

  var WebApp = {
    __deepQaStub: true,
    initData: initData,
    initDataUnsafe: parseInitData(initData),
    version: String(launch.version || '9.0'),
    platform: String(launch.platform || 'tdesktop'),
    colorScheme: 'light',
    themeParams: theme,
    isExpanded: false,
    isFullscreen: false,
    isActive: true,
    isClosingConfirmationEnabled: false,
    headerColor: '#ffffff',
    backgroundColor: '#ffffff',
    viewportHeight: 600,
    viewportStableHeight: 600,
    MainButton: MainButton,
    SecondaryButton: SecondaryButton,
    BackButton: BackButton,
    SettingsButton: SettingsButton,
    HapticFeedback: {
      impactOccurred: method('HapticFeedback.impactOccurred'),
      notificationOccurred: method('HapticFeedback.notificationOccurred'),
      selectionChanged: method('HapticFeedback.selectionChanged')
    },
    isVersionAtLeast: function (version) { return compareVersions(WebApp.version, version) >= 0; },
    onEvent: function (type, callback) { record('onEvent', [type]); addHandler(String(type), callback); },
    offEvent: function (type, callback) { record('offEvent', [type]); removeHandler(String(type), callback); },
    ready: method('ready'),
    expand: method('expand', function () { WebApp.isExpanded = true; }),
    close: method('close'),
    requestFullscreen: method('requestFullscreen'),
    exitFullscreen: method('exitFullscreen'),
    enableClosingConfirmation: method('enableClosingConfirmation', function () { WebApp.isClosingConfirmationEnabled = true; }),
    disableClosingConfirmation: method('disableClosingConfirmation', function () { WebApp.isClosingConfirmationEnabled = false; }),
    setHeaderColor: method('setHeaderColor', function (color) { WebApp.headerColor = color; }),
    setBackgroundColor: method('setBackgroundColor', function (color) { WebApp.backgroundColor = color; }),
    setBottomBarColor: method('setBottomBarColor'),
    openLink: method('openLink'),
    openTelegramLink: method('openTelegramLink'),
    openInvoice: method('openInvoice'),
    showPopup: method('showPopup'),
    showAlert: method('showAlert'),
    showConfirm: method('showConfirm'),
    showScanQrPopup: method('showScanQrPopup'),
    closeScanQrPopup: method('closeScanQrPopup'),
    readTextFromClipboard: method('readTextFromClipboard'),
    requestWriteAccess: method('requestWriteAccess'),
    requestContact: method('requestContact'),
    switchInlineQuery: method('switchInlineQuery'),
    shareToStory: method('shareToStory'),
    sendData: function (data) {
      // as the client's own script: an empty or a longer-than-4096-byte payload is an error and nothing is sent
      if (typeof data !== 'string' || data.length === 0 || bytes(data) > MAX_DATA_BYTES) {
        record('sendData', [data], 'invalid');
        throw new Error('WebAppDataInvalid');
      }
      // a client closes the Mini App after a keyboard-button `sendData` and ignores the call for any other launch
      record('sendData', [data], launchMode === 'keyboard-button' ? undefined : 'ignored: not a keyboard-button launch');
    }
  };

  root.Telegram = root.Telegram || {};
  root.Telegram.WebApp = WebApp;
  root.Telegram.WebView = {
    initParams: { tgWebAppData: initData, tgWebAppVersion: WebApp.version, tgWebAppPlatform: WebApp.platform, tgWebAppThemeParams: JSON.stringify(theme) },
    isIframe: false,
    postEvent: method('WebView.postEvent'),
    receiveEvent: function () {},
    onEvent: WebApp.onEvent,
    offEvent: WebApp.offEvent
  };
})();
