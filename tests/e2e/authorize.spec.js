// Authorize.Net sandbox checks for poc/kount-run-authorize-net.
const {test, expect} = require('@playwright/test');
const {execFileSync} = require('node:child_process');
const {randomUUID} = require('node:crypto');

const sandbox = ['AUTHORIZE_LOGIN_ID', 'AUTHORIZE_TRANSACTION_KEY', 'AUTHORIZE_SIGNATURE_KEY']
  .every(key => process.env[key]);

test.afterEach(async ({page}, info) => {
  if (info.status !== 'passed' && page) {
    require('node:fs').writeFileSync(info.outputPath('page.txt'), await page.locator('body').innerText().catch(() => ''));
  }
});

function shell(code) {
  return execFileSync('docker', ['compose', 'exec', '-T', 'web', '/entrypoint.sh', 'odoo', 'shell',
    '-d', 'reference', '--no-http', '--log-level=error'], {input: code, encoding: 'utf8'});
}

test('authorize.net provider is configured for sandbox', () => {
  const result = shell(`
p = env.ref('payment.payment_provider_authorize')
assert env['ir.module.module'].search([('name', '=', 'payment_authorize')]).state == 'installed'
assert p.code == 'authorize' and p.active and not p.is_live, (p.code, p.active, p.is_live)
assert p.capture_manually and p.sequence == 1
assert p.available_currency_ids.mapped('name') == ['USD'], p.available_currency_ids.mapped('name')
methods = p.with_context(active_test=False).payment_method_ids
assert 'card' in methods.filtered('active').mapped('code')
assert not methods.filtered(lambda m: m.code == 'ach_direct_debit').active
assert p._build_request_url('/x') == 'https://apitest.authorize.net/x'
assert p.is_published == ${sandbox ? 'True' : 'False'}
if p.is_published:
    assert p.authorize_login and p.authorize_transaction_key and p.authorize_client_key
print('PROVIDER OK', p.is_published)
`);
  expect(result).toContain('PROVIDER OK');
});

test.describe('sandbox card', () => {
  // Accept.js only tokenizes cards on https pages, so these go through the Caddy proxy.
  test.use({baseURL: 'https://localhost:' + (process.env.HTTPS_PORT || 8443), ignoreHTTPSErrors: true});
for (const scenario of ['capture', 'void']) {
  test(`authorize.net sandbox card ${scenario}`, async ({page}) => {
    test.skip(!sandbox, 'Set AUTHORIZE_* sandbox credentials in .env and rerun make seed');
    const next = page.locator('[name=website_sale_main_button]:visible');
    const body = page.locator('body');
    await page.goto('/shop');
    await expect(body).toHaveAttribute('is-ready', 'true', {timeout: 30000});
    await page.getByText('Desk Pad', {exact: true}).first().click();
    await expect(body).toHaveAttribute('is-ready', 'true', {timeout: 30000});
    await page.locator('button[name=add_to_cart]:visible').click();
    await expect(page.getByText('View cart', {exact: true}).first()).toBeVisible();
    await page.goto('/shop/cart');
    await page.waitForLoadState('networkidle');
    const line = Number(await page.locator('#cart_products input.js_quantity:visible').getAttribute('data-line-id'));
    await next.click();
    await page.waitForURL('**/shop/address**');
    await page.waitForLoadState('networkidle');
    await page.locator('select[name=country_id]').selectOption({label: 'United States'});
    await page.waitForLoadState('networkidle');
    await page.locator('select[name=state_id]').selectOption({label: 'Idaho'});
    await page.waitForLoadState('networkidle');
    const fields = {name: 'Casey Birch', street: '11 Sample Rd', email: randomUUID() + '@example.test',
                    phone: '208-555-0143', city: 'Boise', zip: '83702'};
    for (const [key, value] of Object.entries(fields)) {
      const field = page.locator('input[name=' + key + ']:visible');
      await field.fill(value);
      await expect(field).toHaveValue(value);
    }
    await next.click();
    await page.waitForURL('**/shop/checkout**');
    await page.waitForLoadState('networkidle');
    await page.getByText('Ground', {exact: true}).first().click();
    await expect(body).toContainText('15.60');
    await next.click();
    await page.waitForURL('**/shop/payment**');
    await page.waitForLoadState('networkidle');
    await page.locator('input[name=o_payment_radio][data-provider-code=authorize][data-payment-method-code=card]')
      .check({force: true});
    // Authorize.Net's published sandbox test card. Accept.js tokenizes it in the browser.
    await page.locator('#o_authorize_card').fill('4111111111111111');
    await page.locator('#o_authorize_month').fill('12');
    await page.locator('#o_authorize_year').fill('30');
    await page.locator('#o_authorize_code').fill('900');
    await page.getByText('Pay now', {exact: true}).first().click();
    await page.waitForURL('**/shop/confirmation', {timeout: 60000});
    await expect(body).toContainText('Your payment has been authorized');
    const result = shell(`import time
line = env['sale.order.line'].browse(${line})
order = line.order_id
tx = order.transaction_ids.ensure_one()
assert tx.provider_code == 'authorize' and tx.state == 'authorized', (tx.provider_code, tx.state)
assert tx.provider_reference and tx.amount == order.amount_total == 15.6
assert order.state == 'sale'
tx.${scenario === 'capture' ? 'action_capture()' : 'action_void()'}
for _ in range(30):
    env.cr.commit(); env['payment.transaction']._run_processing(); env.cr.commit(); env.invalidate_all()
    if not env['payment.data'].search_count([]):
        break
    time.sleep(1)
assert tx.state == '${scenario === 'capture' ? 'done' : 'cancel'}', tx.state
print('VERIFIED', order.name, tx.reference, tx.provider_reference, tx.state)
`);
    console.log(result);
    expect(result).toContain('VERIFIED');
  });
}
});
