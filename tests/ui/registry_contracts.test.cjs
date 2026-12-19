const test = require('node:test');
const assert = require('node:assert/strict');
const {createEnvironment, flush} = require('./dom_fixture.cjs');

const storageUri = 's3://fixture-bucket/report.txt';
const record = {
  kind: 'object', storage_backend: 's3', name: 'Report', storage_uri: storageUri,
  euid: 'artifact-fixture', version_id: 'version-1', capabilities: {edit: true, download: true},
};
const recordPath = '/api/v1/records/artifact-fixture';

async function registry(section, fetch, {search = '', hash = ''} = {}) {
  const env = createEnvironment({section, fetch});
  Object.assign(env.location, {search, hash});
  env.context.DeweySharing = {init() {}, handle: async () => false};
  env.load('registry.js');
  await flush();
  return env;
}

const payload = call => JSON.parse(call.options.body);

test('library combines paired depths with UTC dates, tags and effective FSx access', async () => {
  const env = await registry('Library', url => url.endsWith('/search')
    ? {items: [{...record, fsx_access: {effective: 'immediate'}}], page_size: 25}
    : {items: [], page: 1}, {search: '?kind=object&fsx_access=immediate&page=3'});
  const fields = env.node('study-form').elements;
  assert.match(env.node('content').innerHTML, /Immediate access required/);
  assert.equal(env.node('search-form').elements.fsx_access.value, 'immediate');
  fields.ilmn_x.value = '5';
  fields.ont_x.value = '0';
  fields.tags.value = 'serial, experiment';
  fields.producer_system.value = 'fixture';
  fields.run_started_from.value = '2026-01-01T00:01';
  await env.submit('study-form');
  const searches = () => env.calls.filter(c => c.url.endsWith('/search')).map(payload);
  const query = searches().at(-1);
  assert.deepEqual(query.scopes, ['artifact']);
  assert.equal(query.page, 1);
  assert.deepEqual(query.property_filters, [
    {path: 'metadata.tags', op: 'eq', value: 'serial'},
    {path: 'metadata.tags', op: 'eq', value: 'experiment'},
    {path: 'producer_system', op: 'eq', value: 'fixture'},
    {path: 'metadata.condition_keys', op: 'eq', value: 'ILMN-5x_ONT-0x'},
    {path: 'metadata.run_started_at', op: 'gte', value: '2026-01-01T00:01:00Z'},
    {path: 'storage_kind', op: 'eq', value: 'object'},
    {path: 'fsx_access.effective', op: 'eq', value: 'immediate'},
  ]);
  assert.equal(env.node('study-form').elements.ont_x.value, '0');
  await env.node('clear-study').onclick();
  assert.deepEqual(searches().at(-1).property_filters, query.property_filters.slice(-2));
});

test('library rejects missing, fractional and reversed range inputs before searching again', async () => {
  const env = await registry('Library', () => ({items: [], page: 1, page_size: 25}));
  const fields = env.node('study-form').elements;
  fields.ont_x.value = '5';
  await env.submit('study-form');
  assert.match(env.node('notice').textContent, /Enter both/);
  fields.ilmn_x.value = '4.1';
  await env.submit('study-form');
  assert.match(env.node('notice').textContent, /whole number/);
  fields.ilmn_x.value = '0';
  fields.run_finished_from.value = '2026-02-20T10:00';
  fields.run_finished_to.value = '2026-02-19T10:00';
  await env.submit('study-form');
  assert.match(env.node('notice').textContent, /on or after/);
  assert.equal(env.calls.filter(c => c.url.endsWith('/search')).length, 1);
});

test('library pages through accessible shares and exposes failures without losing search results', async () => {
  const env = await registry('Library', url => {
    if (url.endsWith('/search')) return {items: [record], page_size: 25};
    const params = new URL(url, 'https://example.test').searchParams;
    if (params.get('include_expired') === 'true') return {status: 403, body: {detail: 'Access denied'}};
    const page = Number(params.get('page'));
    return {items: [{euid: 'share-fixture', name: '<internal>', expires_at: null, status: 'active'}],
      page, has_more: page === 1};
  });
  assert.match(env.node('home-shares-list').innerHTML, /&lt;internal&gt;/);
  await env.node('home-shares-next').onclick();
  assert.match(env.node('home-shares-list').innerHTML, /Page 2/);
  await env.node('home-shares-previous').onclick();
  assert.match(env.node('home-shares-list').innerHTML, /Page 1/);
  const toggle = env.node('home-shares-expired');
  toggle.checked = true;
  await toggle.onchange();
  assert.match(env.node('home-shares-list').textContent, /Access denied/);
  assert.equal(toggle.disabled, false);
  assert.match(env.node('content').innerHTML, /artifact-fixture/);
});

test('object registration requests retention only with a selected version and expiry', async () => {
  const env = await registry('Add', () => ({euid: record.euid, retention: {status: 'partial'}}));
  const fields = env.node('add-form').elements;
  fields.uri.value = storageUri;
  fields.retention_mode.value = 'GOVERNANCE';
  await env.submit('add-form');
  assert.match(env.node('notice').textContent, /exact S3 version/);
  assert.equal(env.calls.length, 0);
  fields.version_id.value = record.version_id;
  fields.retain_until.value = '2099-01-01T10:00';
  await env.submit('add-form');
  const body = payload(env.calls[0]);
  assert.equal(body.version_id, 'version-1');
  assert.deepEqual(body.retention, {mode: 'GOVERNANCE', retain_until: new Date(fields.retain_until.value).toISOString()});
  assert.ok(!Object.hasOwn(body, 'retention_mode') && !Object.hasOwn(body, 'retain_until'));
  assert.match(env.node('editor-body').innerHTML, /Registered. Retention needs attention/);
  assert.deepEqual(env.assigned, []);
});

test('registration without a retention request leaves the file unlocked', async () => {
  const env = await registry('Add', () => ({euid: record.euid}));
  env.node('add-form').elements.uri.value = storageUri;
  await env.submit('add-form');
  const body = payload(env.calls[0]);
  assert.ok(!Object.hasOwn(body, 'retention') && !Object.hasOwn(body, 'version_id'));
  assert.deepEqual(env.assigned, ['/records/artifact-fixture']);
});

for (const mode of ['follow', 'warn', 'locked']) test('read mode ' + mode + ' uses the issued reference', async () => {
  const url = 'https://example.test/report';
  const env = await registry('Record', path => {
    if (path.endsWith('/read-references')) return {read_reference_euid: 'reference-fixture'};
    if (path.endsWith('/access')) return {url, change_status: '<changed>'};
    return record;
  });
  env.node('read-mode').value = mode;
  await env.click('access-euid', record.euid);
  assert.deepEqual(env.calls.slice(1).map(c => [c.url, payload(c)]), [
    [recordPath + '/read-references', {read_mode: mode}], ['/api/v1/read-references/reference-fixture/access', {}],
  ]);
  if (mode === 'warn') {
    assert.match(env.node('editor-body').innerHTML, /&lt;changed&gt;/);
    assert.match(env.node('editor-body').innerHTML, /Download current version/);
    assert.deepEqual(env.assigned, []);
  } else assert.deepEqual(env.assigned, [url]);
});

const versions = [1, 2, 3].map(n => ({euid: 'version-fixture-' + n, version_id: 's3-version-' + n, storage_uri: storageUri}));

test('version history requests retention only for chosen versions and retries partial outcomes with the same key', async () => {
  let requests = 0;
  const env = await registry('Record', url => {
    if (url.endsWith('/versions')) return {versions};
    if (url.endsWith('/retention')) return {status: ++requests === 1 ? 'partial' : 'protected'};
    return record;
  });
  await env.click('version-history', record.euid);
  const form = env.node('protection-form');
  form.elements.mode.value = 'GOVERNANCE';
  form.elements.until.value = '2099-01-01T10:00';
  await env.submit(form.id);
  assert.match(env.node('notice').textContent, /Choose file versions/);
  assert.equal(requests, 0);
  const boxes = form.querySelectorAll('input[name=file]');
  boxes[0].checked = boxes[2].checked = true;
  await env.submit(form.id);
  const call = env.calls.at(-1);
  assert.equal(call.url, recordPath + '/retention');
  assert.deepEqual(payload(call), {mode: 'GOVERNANCE', retain_until: new Date(form.elements.until.value).toISOString(),
    file_euids: [versions[0].euid, versions[2].euid]});
  const submit = form.querySelector('button');
  assert.equal(submit.disabled, false);
  assert.equal(submit.textContent, 'Retry failed requests');
  await env.submit(form.id);
  assert.equal(requests, 2);
  assert.ok(call.options.headers['Idempotency-Key']);
  assert.equal(env.calls.at(-1).options.headers['Idempotency-Key'], call.options.headers['Idempotency-Key']);
  assert.equal(submit.disabled, true);
});

test('read-only history never offers mutation controls', async () => {
  const env = await registry('Record', url => url.endsWith('/versions') ? {versions} : {...record, capabilities: {edit: false}});
  await env.click('version-history', record.euid);
  assert.match(env.node('editor-body').innerHTML, /s3-version-2/);
  assert.doesNotMatch(env.node('editor-body').innerHTML, /Apply retention|checkbox/);
  assert.equal(env.calls.filter(c => c.options.method !== 'GET').length, 0);
});

test('inherited FSx decision can be replaced on the displayed registration only', async () => {
  const env = await registry('Record', url => url.endsWith('/fsx-access')
    ? {fsx_access: {source: 'record', effective: 'immediate', explicit: 'immediate'}}
    : {...record, fsx_access: {effective: 'restore_allowed', source: 'prefix', source_euid: 'prefix-fixture',
      source_uri: 's3://fixture-bucket/'}});
  assert.match(env.node('fsx-access-panel').innerHTML, /Inherited from.*prefix-fixture/);
  env.node('fsx-access-form').elements.requirement.value = 'immediate';
  await env.submit('fsx-access-form');
  const call = env.calls.at(-1);
  assert.equal(call.options.method, 'PATCH');
  assert.equal(call.url, recordPath + '/fsx-access');
  assert.deepEqual(payload(call), {requirement: 'immediate'});
  assert.match(env.node('fsx-access-panel').innerHTML, /Immediate access required/);
});

test('OCR access rejection stays in the evidence panel and the grant stays out of the URL', async () => {
  const env = await registry('Record', url => url.endsWith('/ocr-highlight')
    ? {status: 403, body: {detail: 'Grant rejected'}} : record,
    {hash: '#ocr-grant=fixture&ocr-page=1&ocr-word=0&ocr-receipt=receipt-fixture'});
  const call = env.calls.at(-1);
  assert.equal(call.url, recordPath + '/ocr-highlight');
  assert.deepEqual(payload(call), {grant: 'fixture', page: 1, word: 0, receipt_euid: 'receipt-fixture'});
  assert.match(env.node('contents').textContent, /Grant rejected/);
});
