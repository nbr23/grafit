const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const dashboards = Object.fromEntries(
  ['day-summary', 'overnight-summary'].map((uid) => {
    const file = path.join(__dirname, '..', 'src', 'grafit', 'provisioning', 'dashboards', `${uid}.json`);
    return [uid, JSON.parse(fs.readFileSync(file, 'utf8'))];
  }),
);

function eventTarget() {
  const listeners = new Map();
  return {
    addEventListener(type, listener) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(listener);
    },
    removeEventListener(type, listener) {
      listeners.get(type)?.delete(listener);
    },
    dispatchEvent(event) {
      for (const listener of [...(listeners.get(event.type) || [])]) listener(event);
    },
    listenerCount(type) {
      return listeners.get(type)?.size || 0;
    },
  };
}

function harness(url) {
  const location = { pathname: '', search: '', hash: '' };
  const timers = new Map();
  let timerId = 0;
  const window = Object.assign(eventTarget(), { location });
  const setUrl = (next) => {
    const parsed = new URL(next, `http://grafana.test${location.pathname}${location.search}${location.hash}`);
    location.pathname = parsed.pathname;
    location.search = parsed.search;
    location.hash = parsed.hash;
  };
  setUrl(url);
  const history = {
    state: null,
    pushState(state, unused, next) {
      this.state = state;
      setUrl(next);
    },
    replaceState(state, unused, next) {
      this.state = state;
      setUrl(next);
    },
  };
  const originalPush = history.pushState;
  const originalReplace = history.replaceState;
  const context = vm.createContext({
    window,
    history,
    URLSearchParams,
    PopStateEvent: class {
      constructor(type, options) {
        this.type = type;
        this.state = options.state;
      }
    },
    queueMicrotask,
    setTimeout(callback, delay) {
      const id = ++timerId;
      timers.set(id, { callback, delay });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
  });
  return {
    window,
    history,
    location,
    timers,
    originalPush,
    originalReplace,
    mount(uid) {
      const node = eventTarget();
      context.htmlNode = node;
      vm.runInContext(dashboards[uid].panels[0].options.onInit, context);
      return node;
    },
    runTimers() {
      for (const [id, timer] of [...timers]) {
        timers.delete(id);
        timer.callback();
      }
    },
    params() {
      return new URLSearchParams(location.search);
    },
  };
}

function expectedRange(uid, day) {
  const [year, month, date] = day.split('-').map(Number);
  if (uid === 'day-summary') {
    return [
      new Date(year, month - 1, date, 0, 0, 0, 0).getTime(),
      new Date(year, month - 1, date, 23, 59, 59, 999).getTime(),
    ];
  }
  return [
    new Date(year, month - 1, date - 1, 12, 0, 0, 0).getTime(),
    new Date(year, month - 1, date, 12, 0, 0, 0).getTime() - 1,
  ];
}

function assertRange(app, uid, day) {
  const [from, to] = expectedRange(uid, day);
  assert.equal(app.params().get('from'), String(from));
  assert.equal(app.params().get('to'), String(to));
}

async function flushMicrotasks() {
  await new Promise(setImmediate);
}

test('dashboard links carry the day and let the destination choose its window', () => {
  for (const uid of Object.keys(dashboards)) {
    const dashboard = dashboards[uid];
    assert.equal(dashboard.links[0].includeVars, true);
    assert.equal(dashboard.links[0].keepTime, false);
    assert.equal(typeof dashboard.panels[0].options.onInit, 'string');
    assert.equal(dashboard.panels[0].options.onRender, undefined);
  }
});

for (const [source, destination] of [
  ['day-summary', 'overnight-summary'],
  ['overnight-summary', 'day-summary'],
]) {
  test(`${source} to ${destination} selects the destination window and releases the old hooks`, async () => {
    const day = '2026-04-20';
    const app = harness(`/d/${source}/${source}?var-day=${day}`);
    const sourceNode = app.mount(source);
    assertRange(app, source, day);
    assert.notEqual(app.history.pushState, app.originalPush);
    assert.notEqual(app.history.replaceState, app.originalReplace);
    app.history.pushState(null, '', `/d/${destination}/${destination}?${app.params()}`);
    await flushMicrotasks();
    assert.equal(app.history.pushState, app.originalPush);
    assert.equal(app.history.replaceState, app.originalReplace);
    assert.equal(app.window.__grafitDayTimeSync, undefined);
    assert.equal(app.timers.size, 0);
    assert.equal(sourceNode.listenerCount('panelwillunmount'), 0);
    const destinationNode = app.mount(destination);
    assertRange(app, destination, day);
    sourceNode.dispatchEvent({ type: 'panelwillunmount' });
    assertRange(app, destination, day);
    assert.equal(app.window.__grafitDayTimeSync.uid, destination);
    destinationNode.dispatchEvent({ type: 'panelwillunmount' });
    assert.equal(app.history.pushState, app.originalPush);
    assert.equal(app.history.replaceState, app.originalReplace);
    assert.equal(app.window.listenerCount('popstate'), 0);
    assert.equal(app.timers.size, 0);
    assert.equal(destinationNode.listenerCount('panelwillunmount'), 0);
  });
}

test('a manual range survives until the selected day changes', async () => {
  const app = harness('/d/day-summary?var-day=2026-04-20');
  const node = app.mount('day-summary');
  app.history.replaceState(null, '', '/d/day-summary?var-day=2026-04-20&from=123&to=456');
  await flushMicrotasks();
  assert.equal(app.params().get('from'), '123');
  assert.equal(app.params().get('to'), '456');
  app.history.pushState(null, '', '/d/day-summary?var-day=2026-04-21&from=123&to=456');
  await flushMicrotasks();
  assertRange(app, 'day-summary', '2026-04-21');
  node.dispatchEvent({ type: 'panelwillunmount' });
});

test('a delayed day value is synchronized when the initial timer fires', () => {
  const app = harness('/d/overnight-summary');
  const node = app.mount('overnight-summary');
  app.location.search = '?var-day=2026-04-20';
  app.runTimers();
  assertRange(app, 'overnight-summary', '2026-04-20');
  node.dispatchEvent({ type: 'panelwillunmount' });
});

test('a remount on the same dashboard keeps the manual range and one active owner', async () => {
  const app = harness('/d/day-summary?var-day=2026-04-20');
  const firstNode = app.mount('day-summary');
  app.history.replaceState(null, '', '/d/day-summary?var-day=2026-04-20&from=123&to=456');
  await flushMicrotasks();
  const secondNode = app.mount('day-summary');
  firstNode.dispatchEvent({ type: 'panelwillunmount' });
  assert.equal(app.params().get('from'), '123');
  assert.equal(app.window.listenerCount('popstate'), 1);
  assert.equal(app.timers.size, 2);
  app.history.pushState(null, '', '/d/day-summary?var-day=2026-04-21&from=123&to=456');
  await flushMicrotasks();
  assertRange(app, 'day-summary', '2026-04-21');
  secondNode.dispatchEvent({ type: 'panelwillunmount' });
});

test('the sync script does not start on another route', () => {
  const app = harness('/d/overview?var-day=2026-04-20');
  app.mount('day-summary');
  assert.equal(app.history.pushState, app.originalPush);
  assert.equal(app.history.replaceState, app.originalReplace);
  assert.equal(app.window.__grafitDayTimeSync, undefined);
  assert.equal(app.timers.size, 0);
});
