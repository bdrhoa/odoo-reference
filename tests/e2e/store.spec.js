const {test, expect} = require('@playwright/test');
const {execFileSync} = require('node:child_process');
const {randomUUID} = require('node:crypto');
const fs = require('node:fs');

function compose(args, input) {
  return execFileSync('docker', ['compose', ...args], {input, encoding:'utf8'});
}
test.afterEach(async ({page}, info) => {
  if (info.status !== 'passed') {
    fs.writeFileSync(info.outputPath('odoo.log'), compose(['logs','--tail','150','web']));
    fs.writeFileSync(info.outputPath('page.txt'), await page.locator('body').innerText());
  }
});

async function address(page, street, email) {
  await page.waitForLoadState('networkidle');
  await page.locator('select[name=country_id]').selectOption({label:'United States'});
  // Odoo 20 re-renders the address fields after a country change; wait before typing.
  await page.waitForLoadState('networkidle');
  await page.locator('select[name=state_id]').selectOption({label:'Idaho'});
  await page.waitForLoadState('networkidle');
  const fields = {name:'Casey Birch', street, email, phone:'208-555-0143', city:'Boise', zip:'83702'};
  for (const [key,value] of Object.entries(fields)) {
    const field = page.locator('input[name='+key+']:visible');
    if (await field.count() && await field.isEditable()) {
      await field.fill(value);
      await expect(field).toHaveValue(value);
    }
  }
  await page.locator('[name=website_sale_main_button]:visible').click();
  await page.waitForURL('**/shop/checkout**');
}

for (const [scenario, outcome] of Object.entries({
  capture:'done', registered:'done', error:'error', cancelled:'cancel', pending:'pending', partial:'done',
})) {
  test(scenario, async ({page}) => {
    const member = scenario === 'registered';
    const email = member ? 'alex@example.test' : randomUUID()+'@example.test';
    const next = page.locator('[name=website_sale_main_button]:visible');
    const body = page.locator('body');
    if (member) {
      await page.goto('/web/login');
      await page.locator('#login').fill(email);
      await page.locator('#password').fill(process.env.SHOPPER_PASSWORD);
      await page.locator('.oe_login_form button[type=submit]').first().click();
      await page.waitForURL(url=>!url.pathname.includes('/web/login'));
    }
    await page.goto('/');
    // On a fresh filestore Odoo compiles the lazy frontend bundle on first use.
    await expect(body).toHaveAttribute('is-ready', 'true', {timeout: 30000});
    await expect(body).toContainText('Executive Desk');
    await page.getByText('Desk Pad',{exact:true}).first().click();
    await page.waitForLoadState('networkidle');
    await expect(page.locator('h1').first()).toContainText('Desk Pad');
    await expect(body).toHaveAttribute('is-ready', 'true', {timeout: 30000});
    await page.locator('button[name=add_to_cart]:visible').click();
    await expect(page.getByText('View cart',{exact:true}).first()).toBeVisible();
    await page.goto('/shop/cart');
    await page.waitForLoadState('networkidle');
    const qty = page.locator('#cart_products input.js_quantity:visible');
    await expect(qty).toHaveValue('1');
    const line = Number(await qty.getAttribute('data-line-id'));
    expect(line).toBeGreaterThan(0);
    await page.locator('#cart_products [aria-label="Add one"]:visible').click();
    await expect(qty).toHaveValue('2');
    await expect(body).toContainText('21.20');
    await next.click();
    if (!member) {
      await page.waitForURL('**/shop/address**');
      await address(page,'11 Sample Rd',email);
      await page.waitForLoadState('networkidle');
      await page.locator('#use_delivery_as_billing').click();
      await page.locator('#billing_address_list a[href="/shop/address?address_type=billing"]:visible').click();
      await page.waitForURL('**/shop/address**');
      await address(page,'22 Sample Rd',email);
    }
    await page.waitForLoadState('networkidle');
    const total = member ? '26.20' : '36.20';
    await page.getByText(member?'Ground':'Priority',{exact:true}).first().click();
    await expect(body).toContainText(total);
    await next.click();
    await page.waitForURL('**/shop/payment**');
    await page.waitForLoadState('networkidle');
    await expect(body).toContainText(total);
    // Pick Demo explicitly when another provider (Authorize.Net) is also offered.
    const demo = page.locator('input[name=o_payment_radio][data-provider-code=demo]');
    if (await demo.count() && !(await demo.isChecked())) await demo.check({force:true});
    await page.locator('#customer_input').fill('Sample123');
    await page.locator('#simulated_payment_state').selectOption(outcome);
    await Promise.all([
      page.waitForResponse(r => r.url().endsWith('/payment/process') && r.ok()),
      page.getByText('Pay now',{exact:true}).first().click(),
    ]);
    await page.waitForURL(/\/shop\/(confirmation|payment\/validate)|\/payment\/status/);
    if (outcome==='done') {
      await page.waitForURL('**/shop/confirmation');
      await expect(body).toContainText('Your payment has been authorized');
    } else if (outcome==='pending') {
      await expect(body).toContainText('waiting for approval');
    } else {
      // Odoo 20 returns failed payments to the payment step with the reason in a transient toast.
      await page.waitForURL(/\/shop\/payment\?.*payment_msg=/);
      const message = new URL(page.url()).searchParams.get('payment_msg');
      expect(message).toMatch({cancel:/Payment was not successful/, error:/demo payment status: error/}[outcome]);
    }
    const input = JSON.stringify({scenario, outcome, line, email});
    const result = compose(['exec','-T','web','/entrypoint.sh','odoo','shell','-d','reference',
      '--no-http','--log-level=error'], 'case = '+input+'\n'+fs.readFileSync('tests/check.py','utf8'));
    console.log(result);
    expect(result).toContain('VERIFIED');
    const order = result.match(/VERIFIED (S\d+)/)[1];
    if (outcome==='done') await expect(body).toContainText(order);
    if (member) {
      await page.goto('/my/orders');
      await expect(body).toContainText(order);
    }
  });
}

test('portal signup', async ({page}) => {
  await page.goto('/web/signup');
  await page.locator('#name').fill('Robin Maple');
  await page.locator('#login').fill(randomUUID()+'@example.test');
  const password = randomUUID();
  await page.locator('#password').fill(password);
  await page.locator('#confirm_password').fill(password);
  await page.locator('.oe_signup_form button[type=submit]').click();
  await page.waitForURL(url=>!url.pathname.includes('/web/signup'));
  await page.goto('/my/home');
  await expect(page.locator('body')).toContainText('Robin Maple');
});

test('administrator can open sales', async ({page}) => {
  await page.goto('/web/login');
  await page.locator('#login').fill('admin@example.test');
  await page.locator('#password').fill(process.env.ADMIN_PASSWORD);
  await page.locator('.oe_login_form button[type=submit]').first().click();
  await page.waitForURL('**/odoo**',{timeout:45000});
  await page.goto('/odoo/sales');
  await expect(page.locator('.o_web_client')).toContainText('Quotations',{timeout:45000});
});
