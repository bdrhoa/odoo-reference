/**
 * Kount device data collection (DDC) loader.
 *
 * Loaded as a native ES module on frontend pages only when Kount screening is enabled and
 * configured. It asks the server for this browser session's collection settings, loads the
 * locally hosted Kount Web Client SDK and runs it once per session ID. The payment form waits
 * on `window.kountDeviceCollection.ready` for at most `waitMs` before creating a transaction.
 * Collection failures never block checkout; the server records whether collection completed.
 */
const state = { status: 'starting', sessionId: null, waitMs: 0 };
let resolveReady;
const ready = new Promise((resolve) => { resolveReady = resolve; });
const finish = (status) => {
    if (state.status === 'collected' || state.status === 'failed' || state.status === 'disabled') {
        return;
    }
    state.status = status;
    resolveReady(status);
};
window.kountDeviceCollection = { ready, state };

async function jsonRpc(url, params) {
    const response = await fetch(url, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ jsonrpc: '2.0', method: 'call', id: Date.now(), params }),
    });
    if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
    }
    const body = await response.json();
    if (body.error) {
        throw new Error('rpc error');
    }
    return body.result;
}

async function run() {
    let config;
    try {
        config = await jsonRpc('/kount/ddc/config', {});
    } catch {
        finish('failed');
        return;
    }
    if (!config || !config.enabled) {
        finish('disabled');
        return;
    }
    state.sessionId = config.sessionId;
    state.waitMs = config.waitMs;
    if (config.collected) {
        finish('collected');
        return;
    }
    let kountSDK;
    try {
        ({ default: kountSDK } = await import(config.sdkUrl));
    } catch {
        finish('failed');
        return;
    }
    const report = async () => {
        try {
            await jsonRpc('/kount/ddc/collected', { session_id: config.sessionId, status: 'collected' });
            finish('collected');
        } catch {
            finish('failed');
        }
    };
    try {
        kountSDK({
            clientID: config.clientId,
            environment: config.environment,
            isSinglePageApp: false,
            callbacks: {
                'collect-begin': () => { state.status = 'collecting'; },
                'collect-end': report,
            },
        }, config.sessionId);
    } catch {
        finish('failed');
    }
}

run();
