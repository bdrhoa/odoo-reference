import { patch } from '@web/core/utils/patch';
import { PaymentForm } from '@payment/interactions/payment_form';

/**
 * Give Kount device data collection a bounded head start before the transaction is created.
 * The server screens the payment while creating the transaction; it only includes the device
 * session when collection finished. Checkout never waits longer than the configured limit, and
 * when collection is not active on the page it does not wait at all.
 */
patch(PaymentForm.prototype, {
    async _initiatePaymentFlow(...args) {
        const collection = window.kountDeviceCollection;
        if (collection && collection.ready) {
            const limit = Math.max(0, Math.min(Number(collection.state.waitMs) || 3000, 10000));
            await Promise.race([
                collection.ready,
                new Promise((resolve) => setTimeout(resolve, limit)),
            ]);
        }
        return super._initiatePaymentFlow(...args);
    },
});
