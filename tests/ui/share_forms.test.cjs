const test = require('node:test');
const assert = require('node:assert/strict');
const {createEnvironment, Element} = require('./dom_fixture.cjs');

const email = 'operator@example.test';
const receipt = id => ({
  share_euid: id, web_path: '/shares/' + id, fetch_path: '/fetch/' + id
});

function shareForm(action, fields, fetch) {
  const env = createEnvironment({fetch});
  const form = new Element(env.document, 'form', {
    'data-share-form': action, 'data-email': email, 'data-target': 'artifact-fixture'
  });
  const result = new Element(env.document, 'div', {'data-share-result': ''});
  form.nextElementSibling = result;
  // The multi-select form sends repeated names, including duplicate selections.
  env.context.FormData = class extends URLSearchParams {
    constructor(target) {
      assert.equal(target, form);
      super(fields);
    }
  };
  env.load('share-forms.js');
  async function submit(submitter) {
    const event = {target: form, submitter, preventDefault() { this.defaultPrevented = true; }};
    for (const handle of env.document.listeners.submit) await handle(event);
    assert.equal(event.defaultPrevented, true);
    assert.equal(form.dataset.submitting, undefined);
  }
  return {...env, form, result, submit};
}

test('a download retries gateway access without issuing a second personal share', async () => {
  let attempts = 0;
  const env = shareForm('download', {share_duration_days: '1'}, url => {
    if (url === '/api/v1/shares') return receipt('share-fixture');
    return ++attempts === 1
      ? {status: 503, body: {detail: 'Access temporarily unavailable'}}
      : {browser_path: '/fetch/share-fixture/browse'};
  });
  const start = Date.now();
  await env.submit();
  assert.deepEqual(env.assigned, []);
  assert.equal(env.result.children[1].textContent, 'Access temporarily unavailable');
  const {expires_at, ...request} = JSON.parse(env.calls[0].options.body);
  assert.deepEqual(request, {
    target_euid: 'artifact-fixture', target_kind: 'artifact_object',
    name: 'Download artifact-fixture', purpose: 'download',
    allowed_users: [email], delivery_modes: ['gateway']
  });
  const issued = Date.parse(expires_at) - 24 * 3600000;
  assert.ok(start <= issued && issued <= Date.now());
  assert.ok(env.calls[0].options.headers['Idempotency-Key']);
  await env.submit();
  assert.deepEqual(env.calls.map(call => call.url), [
    '/api/v1/shares', '/api/v1/shares/share-fixture/access-package',
    '/api/v1/shares/share-fixture/access-package'
  ]);
  for (const {options} of env.calls) {
    assert.equal(options.method, 'POST');
    assert.equal(options.credentials, 'same-origin');
    assert.equal(options.redirect, 'error');
  }
  assert.deepEqual(JSON.parse(env.calls[2].options.body), {delivery_mode: 'gateway'});
  assert.deepEqual(env.assigned, ['/fetch/share-fixture/browse']);
  assert.equal(env.result.children.length, 1);
});

test('partial batch failure preserves earlier links and retries only the failed selection', async () => {
  let fail = true;
  const env = shareForm('', [
    ['artifact_euids', 'first'], ['artifact_euids', 'first'], ['artifact_euids', 'second'],
    ['share_ttl_hours', '2']
  ], (url, options) => {
    const id = JSON.parse(options.body).target_euid;
    if (id === 'second' && fail) return {status: 503, body: {detail: 'Try again'}};
    return receipt('link-' + id);
  });
  const button = new Element(env.document, 'button', {'data-create-links': '', 'data-email': email});
  await env.submit(button);
  assert.equal(env.result.children[0].children[2].href, '/fetch/link-first');
  assert.equal(env.result.children[1].textContent, 'Try again');
  fail = false;
  await env.submit(button);
  assert.deepEqual(env.calls.map(call => JSON.parse(call.options.body).target_euid),
    ['first', 'second', 'second']);
  const [first, failed, retry] = env.calls.map(call => call.options);
  assert.notEqual(first.headers['Idempotency-Key'], failed.headers['Idempotency-Key']);
  assert.equal(retry.headers['Idempotency-Key'], failed.headers['Idempotency-Key']);
  assert.equal(retry.body, failed.body);
  assert.deepEqual(env.result.children.map(row => row.children[0].href),
    ['/shares/link-first', '/shares/link-second']);
  assert.deepEqual(env.assigned, []);
});

test('personal sets require a selected target, verified email and duration before any request', async () => {
  const fields = [];
  const env = shareForm('personal-set', fields, () => receipt('set-share'));
  await env.submit();
  assert.match(env.result.textContent, /Select at least one/);
  fields.push(['selected_artifact_set_euid', 'registered-set']);
  await env.submit();
  assert.match(env.result.textContent, /duration/);
  fields.push(['share_duration_days', '1']);
  env.form.dataset.email = '';
  await env.submit();
  assert.match(env.result.textContent, /verified email/);
  assert.deepEqual(env.calls, []);
  env.form.dataset.email = email;
  await env.submit();
  assert.equal(JSON.parse(env.calls[0].options.body).target_kind, 'artifact_set');
  assert.equal(env.result.children[0].children[2].href, '/fetch/set-share');
});

test('a mixed share is submitted to its selected root with explicit gateway recipients', async () => {
  const targets = [{target_kind: 'artifact_object', target_euid: 'fixture'}];
  const env = shareForm('create', {
    name: 'Subset', purpose: 'delivery', root: 'root/one', target_kind: 'mixed_set',
    targets: JSON.stringify(targets), allowed_users: ' ' + email + ', ',
    allowed_domains: ' example.test,', read_mode: 'snapshot'
  }, () => receipt('subset'));
  await env.submit();
  assert.equal(env.calls[0].url, '/api/v1/share-roots/root%2Fone/subsets');
  assert.deepEqual(JSON.parse(env.calls[0].options.body), {
    name: 'Subset', purpose: 'delivery', target_kind: 'mixed_set', targets,
    allowed_users: [email], allowed_domains: ['example.test'],
    delivery_modes: ['gateway'], read_mode: 'snapshot'
  });
  assert.equal(env.result.children[0].children[0].href, '/shares/subset');
});
