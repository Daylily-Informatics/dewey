// Exercise the shipped modules via their native DOM and message contracts.
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {createEnvironment, Element, flush, plain} = require('./dom_fixture.cjs');

function typography({dataset = {}, fetch = () => ({preferences: {font_size_offset_px: 3}})} = {}) {
  const env = createEnvironment({fetch});
  const {document: doc, context: win} = env;
  const attributes = new Set(), styles = new Map(), events = [], print = {matches: false};
  doc.documentElement = {
    dataset,
    style: {setProperty: (key, value) => styles.set(key, value), removeProperty: key => styles.delete(key)},
    toggleAttribute: (name, add) => add ? attributes.add(name) : attributes.delete(name),
  };
  doc.visibilityState = 'visible';
  doc.dispatchEvent = event => {
    events.push(event.detail.font_size_offset_px);
    for (const fn of doc.listeners[event.type] || []) fn(event);
  };
  doc.removeEventListener = (name, fn) => {
    doc.listeners[name] = doc.listeners[name].filter(item => item !== fn);
  };
  win.CustomEvent = class { constructor(type, {detail}) { this.type = type; this.detail = detail; } };
  print.addEventListener = (_, fn) => {print.change = fn;};
  win.matchMedia = type => {assert.equal(type, 'print'); return print;};
  win.console = {error: (...parts) => env.errors.push(parts)};
  env.load('dayhoff_typography.js');
  return {...env, attributes, styles, events, print, type: win.DayhoffTypography};
}

test('signed-in sizing loads once per refresh and restores account text after printing', async () => {
  const e = typography({dataset: {dayhoffFontOffset: '2'}});
  e.load('dayhoff_typography.js');
  assert.equal(e.context.DayhoffTypography, e.type);
  assert.equal(e.type.pixels(12), 14);
  e.load('account-typography.js');
  await e.type.refresh();
  assert.equal(e.calls.length, 1);
  assert.equal(e.calls[0].url, '/api/v1/me/preferences');
  assert.equal(e.calls[0].options.cache, 'no-store');
  assert.equal(e.styles.get('--dayhoff-font-offset'), '3px');
  e.windows.beforeprint[0]();
  assert.equal(e.type.pixels(12), 12);
  e.print.matches = true;
  e.windows.afterprint[0]();
  assert.equal(e.styles.size, 0);
  e.print.matches = false;
  e.print.change();
  assert.deepEqual(e.events, [2, 3, 0, 3]);
  e.document.visibilityState = 'hidden';
  e.document.listeners.visibilitychange[0]();
  e.windows.pageshow[0]({persisted: false});
  assert.equal(e.calls.length, 1);
  e.document.visibilityState = 'visible';
  e.windows.pageshow[0]({persisted: true});
  await flush();
  assert.equal(e.calls.length, 2);
  e.type.applyPreferences({});
  assert.equal(e.styles.size, 0);
  e.type.applyPreferences({font_size_offset_px: -4});
  assert.equal(e.type.pixels(2), 0);
  assert.throws(() => e.type.pixels('2'), /numeric/);
});

test('older preference replies never undo a later account write', async () => {
  let resolve;
  const e = typography({dataset: {dayhoffPreferencesPath: '/api/v3/me/preferences'},
    fetch: () => new Promise(done => {resolve = done;})});
  const pending = e.type.refresh();
  assert.equal(pending, e.type.refresh());
  assert.equal(e.calls[0].url, '/api/v3/me/preferences');
  e.type.applyPreferences({font_size_offset_px: 6});
  resolve({preferences: {font_size_offset_px: 1}});
  assert.equal(await pending, 6);
  const later = e.type.refresh();
  e.type.applyPreferences({font_size_offset_px: 7});
  resolve({status: 403});
  await assert.rejects(later, /403/);
  assert.equal(e.type.pixels(10), 17);
});

test('account handoff rejects invalid routes, malformed settings and expired sessions', async () => {
  assert.throws(() => typography({dataset: {dayhoffFontOffset: '1px'}}), /integer/);
  const e = typography({dataset: {dayhoffPreferencesPath: 'https://other.invalid/'}});
  await assert.rejects(e.type.refresh(), /same-origin/);
  assert.equal(e.calls.length, 0);
  for (const bad of [null, 'large', [], {font_size_offset_px: 1.5}]) {
    e.type.applyPreferences({font_size_offset_px: 4});
    assert.throws(() => e.type.applyPreferences(bad), /integer|preferences/);
    assert.equal(e.type.pixels(8), 8);
  }
  const denied = typography({dataset: {dayhoffFontOffset: '2'}, fetch: () => ({status: 401})});
  denied.load('account-typography.js');
  await flush();
  assert.equal(denied.type.pixels(9), 9);
  denied.document.listeners.visibilitychange[0]();
  await flush();
  assert.equal(denied.errors.length, 2);
});

test('Dewey theme control applies the broker font setting from the same account response', async () => {
  const e = typography({fetch: () => ({preferences: {font_size_offset_px: 4, theme: 'light'}})});
  const values = new Map();
  e.context.localStorage = {getItem: k => values.get(k), setItem: (k,v) => values.set(k,v)};
  e.context.Option = class {constructor(text, value) {this.text = text; this.value = value;}};
  e.document.createTextNode = text => ({textContent: text});
  new Element(e.document, 'pre');
  e.load('daylily_ui.js');
  e.document.listeners.DOMContentLoaded[0]();
  await flush();
  assert.equal(e.document.documentElement.dataset.theme, 'light');
  assert.equal(e.type.pixels(12), 16);
  assert.equal(e.calls.length, 1);
});

function graph(e, mount) {
  const handlers = {}, styles = {}, frames = new Map();
  let zoom = 1, selector, updates = 0;
  const stylesheet = {
    selector(name) {selector = name; return this;},
    style(name, fn) {styles[selector] = fn; return this;},
    update() {updates++;},
  };
  const cy = {
    container: () => mount, destroyed: () => false, style: () => stylesheet, zoom: () => zoom,
    on(event, fn) {handlers[event] = fn;}, one(event, fn) {handlers[event] = fn;},
  };
  e.context.requestAnimationFrame = fn => {frames.set(1, fn); return 1;};
  e.context.cancelAnimationFrame = id => frames.delete(id);
  return {cy, handlers, styles, frames, updates: () => updates, zoom(value) {zoom = value; handlers.zoom();}};
}

test('TapDB binds only live replacement graphs and applies CSS pixel offsets at zoom', async () => {
  const e = typography();
  let bind;
  e.context.MutationObserver = class {constructor(fn) {bind = fn;} observe() {}};
  const mount = new Element(e.document, 'div', {id: 'tapdb-graph'});
  e.load('graph_typography.js');
  e.load('tapdb_typography.js');
  await flush();
  assert.ok(e.attributes.has('data-dayhoff-font-adjusted'));
  const wrong = graph(e, {});
  e.context.cy = wrong.cy;
  bind();
  assert.equal(wrong.updates(), 0);
  const first = graph(e, mount);
  e.context.cy = first.cy;
  bind(); bind();
  assert.equal(first.updates(), 1);
  first.zoom(2); first.zoom(2);
  assert.equal(first.frames.size, 1);
  first.frames.get(1)();
  assert.equal(first.styles.node({cy: () => first.cy}), 12.5);
  assert.equal(first.styles.edge({cy: () => first.cy}), 17.5);
  first.zoom(3);
  first.handlers.destroy();
  assert.equal(first.frames.size, 0);
  const next = graph(e, mount);
  const scales = [];
  e.context.DayhoffCytoscapeTypography.observe(next.cy, value => scales.push(value));
  e.type.applyPreferences({});
  assert.equal(e.attributes.size, 0);
  next.zoom(1.5);
  assert.equal(next.frames.size, 0);
  assert.deepEqual(scales, [1, 1]);
  next.cy.destroyed = () => true;
  e.type.applyPreferences({font_size_offset_px: 1});
  assert.equal(next.updates(), 2);
  assert.equal(first.updates(), 2);
});

test('TapDB pages without a graph handle missing account preferences', async () => {
  const e = typography({fetch: () => ({status: 403})});
  e.load('tapdb_typography.js');
  await flush();
  assert.equal(e.errors.length, 1);
  assert.equal(e.attributes.size, 0);
});

function recipient(responses) {
  const e = createEnvironment({fetch: () => responses.shift()});
  const rows = new Element(e.document, 'tbody', {id: 'recipient-shares'});
  const toggle = new Element(e.document, 'input', {id: 'show-expired'});
  const more = new Element(e.document, 'button', {id: 'more'});
  e.load('recipient-home.js');
  return {...e, rows, toggle, more, message: e.node('message')};
}

test('recipient shares paginate, show no-expiry and remove links from expired rows', async () => {
  const active = {euid: 'own-share', name: '<b>report</b>', status: 'active', shared_at: '2026-10-01T00:00:00Z',
    expires_at: null, web_path: '/recipient/own-share'};
  const expired = {...active, status: 'expired', expires_at: '2026-11-01T00:00:00Z'};
  const e = recipient([{items: [active], page: 1, has_more: true}, {items: [active], page: 2},
    {items: [expired], page: 1}, {items: [], page: 1}, {items: [], page: 1}]);
  assert.ok(e.toggle.disabled && e.more.disabled);
  await flush();
  assert.match(e.message.textContent, /1 share shown · more available/);
  const first = e.rows.children[0];
  assert.equal(first.children[1].children[0].href, active.web_path);
  assert.equal(first.children[1].textContent, active.name);
  assert.equal(first.children[3].textContent, 'No expiration');
  await e.more.listeners.click[0]();
  assert.match(e.message.textContent, /2 shares shown/);
  assert.match(e.calls[1].url, /page=2/);
  e.toggle.checked = true;
  await e.toggle.listeners.change[0]();
  assert.match(e.calls[2].url, /include_expired=true/);
  assert.equal(e.rows.children.length, 1);
  assert.equal(e.rows.children[0].className, 'expired');
  assert.equal(e.rows.children[0].children[1].children.length, 0);
  await e.toggle.listeners.change[0]();
  assert.match(e.message.textContent, /No shares match/);
  e.toggle.checked = false;
  await e.toggle.listeners.change[0]();
  assert.match(e.message.textContent, /No active shares/);
});

test('recipient list denial and unexpected errors leave controls available', async () => {
  const e = recipient([{status: 403, body: {detail: 'No access'}}, {status: 503, body: {}}]);
  await flush();
  assert.match(e.message.textContent, /No access/);
  await e.toggle.listeners.change[0]();
  assert.match(e.message.textContent, /Unable to list shares \(503\)/);
  assert.ok(!e.toggle.disabled && !e.more.disabled);
});


const reportOrigin = 'https://report.example.test';
const application = 'https://dewey.example.test';
const root = reportOrigin + '/__dewey_preview/assets/';
const index = root + 'index.html', detail = root + 'details.htm';

function bridge(fetch, {bundle = true, nav = true} = {}) {
  const e = createEnvironment({fetch});
  const messages = [], events = [];
  e.context.__DEWEY_SECTION_CONFIG__ = {applicationOrigin: application, etag: 'report-tag'};
  e.context.parent = {postMessage(data, origin) {
    assert.equal(origin, application);
    messages.push(plain(data));
  }};
  e.context.MQCBundle = bundle;
  Object.assign(e.location, {origin: reportOrigin, pathname: '/__dewey_preview/assets/index.html', href: index});
  const link = new Element(e.document, 'a', nav ? {'data-bundle-nav': ''} : {});
  link.href = detail;
  e.context.Event = class {constructor(type) {this.type = type;}};
  e.context.dispatchEvent = event => events.push(event.type);
  e.load('report-section-bridge.js');
  e.windows.load[0]();
  const message = (data, origin = application, source = e.context.parent) =>
    Promise.all(e.windows.message.map(fn => fn({data, origin, source})));
  return {...e, link, events, messages, message};
}

test('isolated bridge preserves native navigation except ordinary clicks to another report page', () => {
  assert.deepEqual(bridge(undefined, {bundle:false}).messages, []);
  assert.deepEqual(bridge(undefined, {nav:false}).messages, []);
  const e = bridge();
  assert.deepEqual(e.messages, [{type:'dewey-section-ready', href:index}]);
  let consumed = 0;
  const click = changes => e.document.listeners.click[0]({
    target:e.link, button:0, preventDefault(){consumed++;}, stopImmediatePropagation(){consumed++;}, ...changes,
  });
  for (const change of [{target:e.document.body}, {button:1}, {ctrlKey:true}, {metaKey:true}, {shiftKey:true}, {altKey:true}])
    click(change);
  e.link.download = 'file'; click(); e.link.download = '';
  e.link.target = '_blank'; click(); e.link.target = '_self';
  for (const href of [index+'#section', root+'image.png', application+'/index.html', reportOrigin+'/home.html']) {
    e.link.href = href; click();
  }
  assert.equal(consumed, 0);
  e.link.href = detail;
  click();
  assert.equal(consumed, 2);
  assert.deepEqual(e.messages[1], {type:'dewey-section-navigate', href:detail, currentHref:index});
});

test('cached reports need a live same-origin authorization before reuse', async () => {
  const statuses = [304, 200, 403];
  const e = bridge(() => ({status: statuses.shift()}));
  const activate = {type:'dewey-section-activate', sequence:1};
  await e.message(activate, reportOrigin);
  await e.message(activate, application, {});
  assert.equal(e.calls.length, 0);
  for (let sequence=1; sequence<=3; sequence++) await e.message({...activate, sequence});
  assert.deepEqual(e.messages.slice(1).map(m=>m.type),
    ['dewey-section-authorized', 'dewey-section-changed', 'dewey-section-error']);
  assert.match(e.messages.at(-1).message, /403/);
  for (const {url, options} of e.calls) {
    assert.equal(url, index);
    assert.equal(options.method, 'HEAD');
    assert.equal(options.credentials, 'same-origin');
    assert.equal(options.headers['If-None-Match'], 'report-tag');
  }
  await e.message({type:'dewey-section-visible', hash:'#coverage'});
  await e.message({type:'dewey-section-visible'});
  assert.equal(e.location.hash, '#coverage');
  assert.deepEqual(e.events, ['resize','resize']);
});

function host() {
  const e = createEnvironment();
  const sent = [];
  function frame() {
    const node = new Element(e.document, 'iframe');
    node.contentWindow.postMessage = (data, origin) => {
      assert.equal(origin, reportOrigin);
      sent.push({frame: node, data: plain(data)});
    };
    return node;
  }
  const first = frame();
  const status = new Element(e.document);
  const notice = new Element(e.document, 'div', {id: 'report-notice'});
  const create = e.document.createElement;
  e.document.createElement = tag => tag === 'iframe' ? frame() : create(tag);
  e.load('report-section-host.js');
  e.context.retainReportSections(reportOrigin, first, error => e.errors.push(error.message),
    () => {notice.hidden = true;}, status);
  const send = (from, data, origin=reportOrigin) =>
    e.windows.message[0]({source:from.contentWindow, data, origin});
  const ready = (from, href) => send(from, {type:'dewey-section-ready', href});
  const navigate = (from, currentHref, href) => send(from, {type:'dewey-section-navigate', currentHref, href});
  return {...e, first, status, notice, sent, send, ready, navigate};
}

test('section host reuses authorized report state but isolates different MultiQC filter states', () => {
  const e = host();
  e.send(e.first, {type:'dewey-section-ready', href:'invalid'}, application);
  e.send({contentWindow:{}}, {type:'dewey-section-ready', href:'invalid'});
  e.ready(e.first, index);
  e.navigate(e.first, index, detail);
  const second = e.document.body.children[0];
  assert.equal(second.src, detail);
  assert.equal(second.referrerPolicy, 'no-referrer');
  assert.ok(e.first.hidden && !e.notice.hidden);
  e.ready(second, detail);
  assert.ok(e.notice.hidden && !second.hidden);
  e.navigate(second, detail, index + '#target');
  const {sequence} = e.sent.at(-1).data;
  assert.equal(e.sent.at(-1).frame, e.first);
  e.send(e.first, {type:'dewey-section-authorized', sequence:sequence-1});
  assert.ok(e.first.hidden);
  e.navigate(second, detail, index + '#ignored');
  e.send(e.first, {type:'dewey-section-authorized', sequence});
  assert.deepEqual(e.sent.at(-1).data, {type:'dewey-section-visible', hash:'#target'});
  assert.ok(!e.first.hidden && second.hidden);
  e.navigate(e.first, index, detail+'#mqc-state=sample');
  assert.equal(e.document.body.children.length, 2);
  assert.equal(e.document.body.children[1].src, detail+'#mqc-state=sample');
  e.document.body.children[1].listeners.load[0]();
  assert.deepEqual(e.errors, []);
});

test('changed sections are recreated and authorization failure removes all report frames', () => {
  const e = host();
  e.ready(e.first, index);
  e.navigate(e.first, index, detail);
  const second = e.document.body.children[0];
  e.ready(second, detail);
  e.navigate(second, detail, index);
  e.send(e.first, {type:'dewey-section-changed', sequence:e.sent.at(-1).data.sequence});
  assert.ok(e.first.removed);
  const updated = e.document.body.children.at(-1);
  assert.equal(updated.src, index);
  e.ready(updated, index);
  e.navigate(updated, index, detail);
  e.send(second, {type:'dewey-section-error', sequence:e.sent.at(-1).data.sequence, message:'access revoked'});
  assert.deepEqual(e.errors, ['access revoked']);
  assert.ok(updated.removed && second.removed);
});

test('section host refuses source credentials, foreign origins and non-report links', () => {
  for (const href of [application + '/other', index.replace('https://','https://user@'),
      index.replace('https://','https://:password@'), reportOrigin + '/other.html', root + 'assets.css']) {
    const e = host();
    e.ready(e.first, index);
    e.navigate(e.first, index, href);
    assert.deepEqual(e.errors, ['Invalid report section location']);
    assert.ok(e.first.removed);
  }
});

