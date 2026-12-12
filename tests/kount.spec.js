const { test, expect } = require("@playwright/test");
const { execFileSync } = require("node:child_process");

if (process.env.KOUNT_TEST_RUN !== "isolated") {
    throw new Error("Requires the isolated Kount test override");
}
const sessions = new Set();
test.beforeEach(async ({ page }, info) => {
    const ids = new Set();
    const headers = { "access-control-allow-origin": "*", "access-control-allow-headers": "*" };
    await page.route("**/*", async route => {
        const url = new URL(route.request().url());
        if (url.hostname === "127.0.0.1") {
            if (url.pathname.endsWith("/kount-web-client-sdk.js") && info.title === "error") {
                return route.abort();
            }
            return route.continue();
        }
        if (url.hostname === "tst.kaptcha.com") {
            if (url.pathname === "/cs/config") {
                ids.add(url.searchParams.get("s"));
                return route.fulfill({ headers, json: { collection: {collect:false, feature_flags:{}} } });
            }
            return route.fulfill({ headers, body:"" });
        }
        return route.abort();
    });
    page.collected = ids;
});

test.afterEach(async ({ page }, info) => {
    if (!["capture","registered","partial","error","cancelled","pending"].includes(info.title)) return;
    const raw = execFileSync("docker", ["compose","exec","-T","web","tail","-1","/tmp/synthetic-orders.jsonl"]);
    const order = JSON.parse(raw);
    if (info.title === "error") {
        expect(order.deviceSessionId).toBeUndefined();
        return;
    }
    expect(page.collected.size).toBe(1);
    expect(page.collected.has(order.deviceSessionId)).toBeTruthy();
    expect(sessions.has(order.deviceSessionId)).toBeFalsy();
    sessions.add(order.deviceSessionId);
    const member = info.title === "registered";
    expect(order.transactions[0].orderTotal).toBe(member ? "2620" : "3620");
    expect(order.transactions[0].subtotal).toBe("2000");
    expect(order.transactions[0].tax.taxAmount).toBe("120");
    expect(order.fulfillment[0].shipping.method).toBe(member ? "STANDARD" : "EXPRESS");
    if (!member) {
        expect(order.transactions[0].billedPerson.address.line1).toBe("22 Sample Rd");
        expect(order.fulfillment[0].recipientPerson.address.line1).toBe("11 Sample Rd");
    }
});

require("./e2e/store.spec");

test("direct payment link", async ({page}) => {
    const script = `
from odoo.addons.payment import utils
from urllib.parse import urlencode
partner = env.ref("reference_store.sam").partner_id
currency = env.company.currency_id
token = utils.generate_access_token(partner.id, 12.5, currency.id, env=env)
print("/payment/pay?" + urlencode(dict(partner_id=partner.id, amount=12.5, currency_id=currency.id, access_token=token)))
`;
    const link = execFileSync("docker", ["compose","exec","-T","web","/entrypoint.sh","odoo",
        "shell","-d","reference","--no-http","--log-level=error"], {input:script, encoding:"utf8"}).trim();
    await page.goto(link);
    await page.locator("#customer_input").fill("Sample123");
    await page.locator("#simulated_payment_state").selectOption("done");
    await Promise.all([
        page.waitForResponse(r => r.url().endsWith("/payment/status/poll") && r.ok()),
        page.locator('[name=o_payment_submit_button]:visible').first().click(),
    ]);
    const order = JSON.parse(execFileSync("docker", ["compose","exec","-T","web","tail","-1","/tmp/synthetic-orders.jsonl"]));
    expect(order.transactions[0].orderTotal).toBe("1250");
    expect(page.collected.has(order.deviceSessionId)).toBeTruthy();
    expect(sessions.has(order.deviceSessionId)).toBeFalsy();
});

test("administrator sees effective configuration without an API key", async ({page}) => {
    const id = execFileSync("docker", ["compose", "exec", "-T", "db", "psql", "-U", "odoo",
        "-d", "reference", "-Atc", "SELECT id FROM payment_provider WHERE code='demo' LIMIT 1"],
        {encoding:"utf8"}).trim();
    await page.goto("/web/login");
    await page.locator("#login").fill("admin@example.test");
    await page.locator("#password").fill(process.env.ADMIN_PASSWORD);
    await page.locator(".oe_login_form button[type=submit]").first().click();
    await page.waitForURL("**/odoo**", {timeout:45000});
    await page.goto("/odoo/action-payment.action_payment_provider/" + id);
    await page.getByText("Kount 360", { exact:true }).first().click();
    await expect(page.locator('[name="kount_status"]')).toContainText("API key set");
    await expect(page.locator('[name="kount_api_key"] input')).toHaveValue("");
    await expect(page.locator('[name="kount_url"]')).toContainText("/payment/kount/webhook");
    await expect(page.locator('[name="kount_url"] input')).toHaveCount(0);
    await expect(page.locator('[name="kount_client_id"] input')).toHaveValue("987654");
});
