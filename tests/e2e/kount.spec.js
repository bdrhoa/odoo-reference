// Kount 360 checkout in a real browser, against a local Kount test double.
// No request leaves the machine: the Odoo server talks to a stub on the container's loopback,
// and every browser request to a host other than the local store (including the Kount device
// collection hosts *.kaptcha.com) is aborted and counted.
const {test, expect} = require('@playwright/test');
const {execFileSync} = require('node:child_process');
const {randomUUID} = require('node:crypto');
const fs = require('node:fs');

const STUB_PORT = 18999;
const compose = (args, input) => execFileSync('docker', ['compose', ...args], {input, encoding: 'utf8'});
const shell = (code) => compose(['exec', '-T', 'web', '/entrypoint.sh', 'odoo', 'shell', '-d', 'reference',
  '--no-http', '--log-level=error'], code);

function setKount(values) {
  // Kount is configured per website; the store is the first website. One validated write.
  const vals = JSON.stringify(values);
  shell([
    'import json',
    'from odoo.addons.sale_kount.services.config import website_field',
    'w = env["website"].search([], limit=1, order="id")',
    `raw = json.loads(${JSON.stringify(vals)})`,
    'vals = {}',
    'for k, v in raw.items():',
    '    f = w._fields[website_field(k)]',
    '    vals[f.name] = (v == "true") if f.type == "boolean" else (int(v) if f.type == "integer" else (v or False))',
    'w.sudo().write(vals)',
    'env.cr.commit()',
    'env.registry.signal_changes()',
  ].join('\n') + '\n');
}

const stopStub = () => compose(['exec', '-T', 'web', 'sh', '-c',
  'test -f /tmp/kount_stub.pid && kill "$(cat /tmp/kount_stub.pid)"; rm -f /tmp/kount_stub.pid; true']);

test.describe.configure({mode: 'serial'});

test.beforeAll(() => {
  stopStub();
  compose(['exec', '-T', 'web', 'rm', '-f', '/tmp/kount_stub_requests.jsonl']);
  compose(['exec', '-d', 'web', 'python3', '-c', fs.readFileSync(__dirname + '/kount_stub_server.py', 'utf8')
    .replace('sys.argv[1]', String(STUB_PORT))]);
  setKount({KOUNT_ENABLED: 'true', KOUNT_CLIENT_ID: 'synthetic-client', KOUNT_API_KEY: 'c3ludGhldGljLWUyZQ',
    KOUNT_TEST_DOUBLE_URL: `http://127.0.0.1:${STUB_PORT}`, KOUNT_DDC_WAIT_MS: '1500'});
});

test.afterAll(() => {
  setKount({KOUNT_ENABLED: 'false', KOUNT_CLIENT_ID: '', KOUNT_API_KEY: '', KOUNT_TEST_DOUBLE_URL: '',
    KOUNT_DDC_WAIT_MS: '3000'});
  stopStub();
});

async function guestCheckout(page, email) {
  const blocked = [];
  await page.route('**/*', (route) => {
    const url = new URL(route.request().url());
    if (url.hostname === '127.0.0.1') return route.continue();
    blocked.push(url.hostname);
    return route.abort();
  });
  const body = page.locator('body');
  const sdk = page.waitForResponse((r) => r.url().endsWith('/sale_kount/static/lib/kount-web-client-sdk.js'));
  await page.goto('/shop');
  await expect(body).toHaveAttribute('is-ready', 'true', {timeout: 30000});
  expect((await sdk).status()).toBe(200);
  await page.getByText('Desk Pad', {exact: true}).first().click();
  await page.waitForLoadState('networkidle');
  await page.locator('#add_to_cart').click();
  await expect(page.getByText('View cart', {exact: true}).first()).toBeVisible();
  await page.goto('/shop/cart');
  await page.waitForLoadState('networkidle');
  await page.locator('[name=website_sale_main_button]:visible').click();
  await page.waitForURL('**/shop/address**');
  await page.waitForLoadState('networkidle');
  await page.locator('select[name=country_id]').selectOption({label: 'United States'});
  await page.locator('select[name=state_id]').selectOption({label: 'Idaho'});
  const fields = {name: 'Jamie Synthetic', street: '5 Sample Rd', email, phone: '208-555-0177',
    city: 'Boise', zip: '83702'};
  for (const [key, value] of Object.entries(fields)) {
    const field = page.locator('input[name=' + key + ']:visible');
    if (await field.count() && await field.isEditable()) await field.fill(value);
  }
  await page.locator('[name=website_sale_main_button]:visible').click();
  await page.waitForURL('**/shop/checkout**');
  await page.waitForLoadState('networkidle');
  await page.getByText('Ground', {exact: true}).first().click();
  await page.locator('[name=website_sale_main_button]:visible').click();
  await page.waitForURL('**/shop/payment**');
  await page.waitForLoadState('networkidle');
  const state = await page.evaluate(() => window.kountDeviceCollection && window.kountDeviceCollection.state.status);
  expect(state).toBeTruthy();
  await page.locator('#customer_input').fill('Sample123');
  await page.locator('#simulated_payment_state').selectOption('done');
  return blocked;
}

function verify(email) {
  const out = shell(`
order = env['sale.order'].search([('partner_id.email', '=', ${JSON.stringify(email)})], limit=1, order='id desc')
ev = order.kount_evaluation_ids[:1]
tx = order.transaction_ids[:1]
print('RESULT', order.name, order.state, tx.state, tx.kount_screen_action, ev.state, ev.decision,
      ev.decision_source, ev.ddc_status, ev.capture_state, bool(order._kount_fulfillment_block_reason()))
`);
  const line = out.split('\n').find((l) => l.startsWith('RESULT'));
  expect(line, out).toBeTruthy();
  return line.split(' ');
}

const stubRequests = () => compose(['exec', '-T', 'web', 'cat', '/tmp/kount_stub_requests.jsonl'])
  .trim().split('\n').filter(Boolean).map((l) => JSON.parse(l));

test('kount approve', async ({page}) => {
  const email = 'approve+' + randomUUID() + '@example.test';
  const blocked = await guestCheckout(page, email);
  await page.getByText('Pay now', {exact: true}).first().click();
  await page.waitForURL('**/shop/confirmation', {timeout: 30000});
  const [, name, orderState, txState, action, evState, decision, source, ddc] = verify(email);
  expect([orderState, txState, action, evState, decision, source]).toEqual(
    ['sale', 'authorized', 'allow', 'decided', 'APPROVE', 'kount']);
  expect(['collected', 'not_collected']).toContain(ddc);
  const sent = stubRequests().filter((r) => r.method === 'POST' && r.json && r.json.merchantOrderId === name);
  expect(sent).toHaveLength(1);
  expect(sent[0].json.transactions[0].payment).toEqual({type: 'NONE'});
  expect(blocked).toContain('tst.kaptcha.com');  // TEST device collection host, aborted
  expect(blocked).not.toContain('ssl.kaptcha.com');
  console.log('blocked external hosts:', [...new Set(blocked)].join(', ') || 'none');
});

test('kount decline', async ({page}) => {
  const email = 'decline+' + randomUUID() + '@example.test';
  await guestCheckout(page, email);
  await page.getByText('Pay now', {exact: true}).first().click();
  await expect(page.getByRole('dialog')).toContainText('could not accept this payment', {timeout: 30000});
  const [, , orderState, txState, action, evState, decision] = verify(email);
  expect([orderState, txState, action, evState, decision]).toEqual(['draft', 'error', 'decline', 'decided', 'DECLINE']);
});

test('kount review', async ({page}) => {
  const email = 'review+' + randomUUID() + '@example.test';
  await guestCheckout(page, email);
  await page.getByText('Pay now', {exact: true}).first().click();
  await page.waitForURL('**/shop/confirmation', {timeout: 30000});
  shell("env['kount.evaluation']._cron_recover()\nenv.cr.commit()\n");
  const [, , orderState, txState, action, evState, decision, , , capture, blocked] = verify(email);
  expect([orderState, txState, action, evState, decision, capture, blocked]).toEqual(
    ['sale', 'done', 'allow', 'decided', 'REVIEW', 'captured', 'True']);
});
