import { patch } from "@web/core/utils/patch";
import { rpc } from "@web/core/network/rpc";
import { PaymentForm } from "@payment/interactions/payment_form";
import { ExpressCheckout } from "@payment/interactions/express_checkout";

const timeout = (ms) => new Promise(resolve => setTimeout(() => resolve("timeout"), ms));

async function collect() {
    const config = await rpc("/payment/kount/device", {}, { silent: true });
    if (!config) {
        return;
    }
    const prefix = config.environment + "." + config.clientID + ".";
    scope = prefix;
    const key = "alder.kount." + prefix;
    let id = sessionStorage.getItem(key);
    if (!/^[a-f0-9]{32}$/.test(id || "")) {
        id = Array.from(crypto.getRandomValues(new Uint8Array(16)),
            value => value.toString(16).padStart(2, "0")).join("");
        sessionStorage.setItem(key, id);
    }
    const { default: start } = await import("/payment_kount/static/sdk/kount-web-client-sdk.js");
    return new Promise(resolve => {
        start({
            ...config,
            isSinglePageApp: false,
            callbacks: {
                "collect-end": data => resolve(data.SessionID === id &&
                    String(data.KountClientID) === config.clientID ? id : "failed"),
            },
        }, id);
    });
}

// Start on direct entry as well as normal navigation. Never carry a previous
// page's callback into a failed collection or wait indefinitely for the SDK.
let scope = "";
function publish(value) {
    const secure = location.protocol === "https:" ? "; Secure" : "";
    document.cookie = "kount_ddc=" + scope + value + "; Path=/; SameSite=Lax" + secure;
}
publish("");
const ready = Promise.race([collect().catch(() => "failed"), timeout(3500)]);
async function beforePayment() {
    const result = await ready;
    if (result) {
        publish(result);
    }
}

patch(PaymentForm.prototype, {
    async _initiatePaymentFlow(providerCode, ...args) {
        if (providerCode === "demo") {
            await beforePayment();
        }
        return super._initiatePaymentFlow(providerCode, ...args);
    },
});

patch(ExpressCheckout.prototype, {
    async initiateExpressPayment(ev) {
        await beforePayment();
        return super.initiateExpressPayment(ev);
    },
});
