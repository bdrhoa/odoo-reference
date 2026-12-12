"""Kount 360 Commerce API client.

Retries use ``urllib3.util.Retry`` (shipped with ``requests`` in the pinned Odoo image) through a
``requests`` HTTPAdapter: exponential backoff with jitter, Retry-After support and per-operation
rules. A shared ``Budget`` bounds the whole operation, including token requests, attempts and
sleeps. Writes (Evaluate Order POST, Update Order PATCH) are only retried when the request was
definitely not sent (connection could not be established). Every other ambiguous write outcome is
returned as ``unknown`` so callers can hold and reconcile instead of replaying.
"""
import email.utils
import json
import logging
import threading
import time
import uuid

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

_logger = logging.getLogger(__name__)

TRANSIENT_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
DECISIONS = ('APPROVE', 'DECLINE', 'REVIEW')


class DeadlineExceeded(Exception):
    """The operation budget cannot cover the next attempt or the required wait."""


class TokenError(Exception):
    """Token acquisition failed. ``kind``: 'rejected' (credentials) or 'unavailable'."""

    def __init__(self, kind, detail):
        self.kind = kind
        self.detail = detail
        super().__init__(f'{kind}: {detail}')


class Budget:
    """Shared deadline and counters for one logical operation."""

    def __init__(self, deadline_seconds, clock=time.monotonic):
        self.clock = clock
        self.expires = clock() + deadline_seconds
        self.token_requests = 0
        self.api_requests = 0
        self.current_timeout = 0

    def remaining(self):
        return self.expires - self.clock()

    def attempt_timeout(self, per_attempt):
        remaining = self.remaining()
        if remaining <= 0.05:
            raise DeadlineExceeded('operation deadline reached')
        self.current_timeout = min(per_attempt, remaining)
        return self.current_timeout


class BudgetRetry(Retry):
    """urllib3 Retry that refuses to sleep past the shared budget and never shortens Retry-After."""

    def __init__(self, *args, budget=None, counter=None, **kwargs):
        self.budget = budget
        self.counter = counter
        super().__init__(*args, **kwargs)

    def new(self, **kw):
        retry = super().new(**kw)
        retry.budget = self.budget
        retry.counter = self.counter
        return retry

    def sleep(self, response=None):
        wait = None
        if response is not None and self.respect_retry_after_header:
            wait = self.get_retry_after(response)
        if wait is None:
            wait = self.get_backoff_time()
        # Start another attempt only if the wait plus a full attempt fits in the shared budget.
        if self.budget is not None and wait + self.budget.current_timeout > self.budget.remaining():
            raise DeadlineExceeded(f'required wait {wait:.1f}s does not fit the remaining budget')
        if self.counter is not None:
            self.counter()
        super().sleep(response)


def _session(retry):
    session = requests.Session()
    session.trust_env = False  # never pick up proxies/credentials from the process environment
    adapter = HTTPAdapter(max_retries=retry, pool_maxsize=1)
    session.mount('https://', adapter)
    session.mount('http://', adapter)
    return session


def _safe_retry(cfg, budget, counter, methods):
    """Retry policy for token requests and reads: transient failures and statuses."""
    return BudgetRetry(
        total=cfg.max_retries, connect=cfg.max_retries, read=cfg.max_retries,
        status=cfg.max_retries, other=0, allowed_methods=frozenset(methods),
        status_forcelist=TRANSIENT_STATUSES, backoff_factor=0.5, backoff_jitter=0.5,
        backoff_max=8, respect_retry_after_header=True, raise_on_status=False,
        budget=budget, counter=counter)


def _write_retry(cfg, budget, counter):
    """Retry policy for writes: only connection establishment failures (definitely unsent)."""
    return BudgetRetry(
        total=cfg.max_retries, connect=cfg.max_retries, read=0, status=0, other=0,
        allowed_methods=frozenset(), status_forcelist=frozenset(), backoff_factor=0.5,
        backoff_jitter=0.5, backoff_max=8, respect_retry_after_header=True,
        raise_on_status=False, budget=budget, counter=counter)


def _is_unsent(exc):
    """True when the request certainly never reached the server."""
    if isinstance(exc, DeadlineExceeded):
        return True
    reason = exc
    while reason is not None:
        if isinstance(reason, requests.exceptions.ConnectTimeout):
            return True
        # A ConnectionError wrapping NewConnectionError/NameResolution means no connection existed.
        name = type(reason).__name__
        if name in ('NewConnectionError', 'NameResolutionError', 'ConnectTimeoutError'):
            return True
        reason = getattr(reason, 'reason', None) or (reason.args[0] if getattr(reason, 'args', None)
                                                      and isinstance(reason.args[0], Exception) else None)
    return False


def _retry_after_seconds(response):
    value = response.headers.get('Retry-After') if response is not None else None
    if not value:
        return None
    if value.strip().isdigit():
        return int(value.strip())
    try:
        return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError):
        return None


class TokenCache:
    """Process-wide bearer token cache keyed by environment, endpoint and credential version."""

    _lock = threading.Lock()
    _tokens = {}

    @classmethod
    def get(cls, key):
        entry = cls._tokens.get(key)
        if entry and entry[1] - 60 > time.time():
            return entry[0]
        return None

    @classmethod
    def put(cls, key, token, expires_in):
        cls._tokens[key] = (token, time.time() + max(int(expires_in or 0), 0))

    @classmethod
    def invalidate(cls, key):
        cls._tokens.pop(key, None)

    @classmethod
    def clear(cls):
        cls._tokens.clear()


class KountClient:
    def __init__(self, cfg):
        self.cfg = cfg

    # --- authentication -------------------------------------------------------------------

    def token(self, budget, force=False):
        key = self.cfg.credential_key
        if not force:
            cached = TokenCache.get(key)
            if cached:
                return cached
        with TokenCache._lock:  # one refresh at a time per process
            if not force:
                cached = TokenCache.get(key)
                if cached:
                    return cached
            elif force:
                TokenCache.invalidate(key)

            def count():
                budget.token_requests += 1

            budget.token_requests += 1
            try:
                with _session(_safe_retry(self.cfg, budget, count, ['POST'])) as session:
                    response = session.post(
                        self.cfg.token_url,
                        headers={'Authorization': 'Basic ' + self.cfg.api_key,
                                 'Content-Type': 'application/x-www-form-urlencoded'},
                        data={'grant_type': 'client_credentials', 'scope': 'k1_integration_api'},
                        timeout=budget.attempt_timeout(self.cfg.timeout))
            except (requests.RequestException, DeadlineExceeded) as exc:
                raise TokenError('unavailable', type(exc).__name__) from None
            if response.status_code in (400, 401, 403):
                raise TokenError('rejected', f'HTTP {response.status_code}')
            if response.status_code != 200:
                raise TokenError('unavailable', f'HTTP {response.status_code}')
            try:
                body = response.json()
                token = body['access_token']
            except (ValueError, KeyError, TypeError):
                raise TokenError('unavailable', 'malformed token response') from None
            TokenCache.put(key, token, body.get('expires_in', 300))
            return token

    # --- generic request ------------------------------------------------------------------

    def _request(self, method, url, budget, *, json_body=None, params=None, write=False):
        """Send one authenticated request with a single 401 refresh.

        Returns a dict: phase ('unsent' | 'response' | 'ambiguous'), status, body (parsed JSON or
        None), json_ok, correlation_id, error, retry_after.
        """
        refreshed = False
        while True:
            token = self.token(budget, force=refreshed)

            def count():
                budget.api_requests += 1

            budget.api_requests += 1
            retry = _write_retry(self.cfg, budget, count) if write else \
                _safe_retry(self.cfg, budget, count, [method])
            try:
                with _session(retry) as session:
                    response = session.request(
                        method, url, params=params,
                        data=json.dumps(json_body) if json_body is not None else None,
                        headers={'Authorization': 'Bearer ' + token,
                                 'Content-Type': 'application/json',
                                 'Accept': 'application/json'},
                        timeout=budget.attempt_timeout(self.cfg.timeout))
            except (requests.RequestException, DeadlineExceeded) as exc:
                if _is_unsent(exc):
                    return {'phase': 'unsent', 'status': None, 'body': None, 'json_ok': False,
                            'error': type(exc).__name__, 'correlation_id': None}
                return {'phase': 'ambiguous', 'status': None, 'body': None, 'json_ok': False,
                        'error': type(exc).__name__, 'correlation_id': None}
            if response.status_code == 401 and not refreshed:
                # Definitive rejection of the bearer token: refresh once within the same budget.
                TokenCache.invalidate(self.cfg.credential_key)
                refreshed = True
                continue
            try:
                body = response.json() if response.content else None
                json_ok = body is not None
            except ValueError:
                body, json_ok = None, False
            return {
                'phase': 'response', 'status': response.status_code, 'body': body,
                'json_ok': json_ok, 'error': None,
                'correlation_id': response.headers.get('X-Correlation-Id'),
                'retry_after': _retry_after_seconds(response),
            }

    # --- operations -----------------------------------------------------------------------

    def evaluate_order(self, payload, budget, risk_inquiry=True):
        """POST /commerce/v2/orders. Returns a classified outcome dict (see classify_evaluation)."""
        try:
            result = self._request('POST', self.cfg.orders_url, budget, json_body=payload,
                                   params={'riskInquiry': 'true' if risk_inquiry else 'false'},
                                   write=True)
        except TokenError as exc:
            return {'outcome': 'token_failed', 'reason': str(exc), 'sent': False}
        return classify_evaluation(result, risk_inquiry)

    def update_order(self, kount_order_id, payload, budget):
        """PATCH /commerce/v2/orders/{orderId}. Returns outcome: confirmed/rejected/unknown/unsent."""
        try:
            result = self._request('PATCH', f'{self.cfg.orders_url}/{kount_order_id}', budget,
                                   json_body=payload, write=True)
        except TokenError as exc:
            return {'outcome': 'unsent', 'reason': str(exc)}
        if result['phase'] == 'unsent':
            return {'outcome': 'unsent', 'reason': result['error']}
        if result['phase'] == 'ambiguous':
            return {'outcome': 'unknown', 'reason': result['error']}
        status = result['status']
        if 200 <= status < 300:
            body = result['body'] if isinstance(result['body'], dict) else {}
            order = body.get('order') if isinstance(body.get('order'), dict) else body
            if order.get('orderId') in (None, kount_order_id):
                return {'outcome': 'confirmed', 'correlation_id': result['correlation_id']}
            return {'outcome': 'unknown', 'reason': 'acknowledgment for a different order'}
        if status in TRANSIENT_STATUSES:
            return {'outcome': 'unknown', 'reason': f'HTTP {status}',
                    'retry_after': result.get('retry_after')}
        return {'outcome': 'rejected', 'reason': f'HTTP {status}',
                'correlation_id': result['correlation_id']}

    def get_order(self, kount_order_id, budget):
        """GET /commerce/v2/orders/{orderId} (safe read, retried on transient failures)."""
        try:
            result = self._request('GET', f'{self.cfg.orders_url}/{kount_order_id}', budget)
        except TokenError as exc:
            return {'outcome': 'failed', 'reason': str(exc)}
        if result['phase'] != 'response':
            return {'outcome': 'failed', 'reason': result['error']}
        if result['status'] == 200 and result['json_ok']:
            return {'outcome': 'ok', 'body': result['body']}
        if result['status'] == 404:
            return {'outcome': 'not_found', 'reason': 'HTTP 404'}
        return {'outcome': 'failed', 'reason': f'HTTP {result["status"]}'}


def extract_decision(order):
    """Return (decision, problem) from order.riskInquiry, accepting object or array shapes."""
    inquiry = order.get('riskInquiry') if isinstance(order, dict) else None
    if isinstance(inquiry, list):
        decisions = {i.get('decision') for i in inquiry if isinstance(i, dict)}
        if len(decisions) != 1:
            return None, 'ambiguous riskInquiry array'
        decision = decisions.pop()
    elif isinstance(inquiry, dict):
        decision = inquiry.get('decision')
    else:
        return None, 'missing riskInquiry'
    if decision is None:
        return None, 'missing decision'
    if decision not in DECISIONS:
        return None, 'unrecognized decision'
    return decision, None


def extract_device_id(order):
    inquiry = order.get('riskInquiry') if isinstance(order, dict) else None
    items = inquiry if isinstance(inquiry, list) else [inquiry]
    for item in items:
        device = item.get('device') if isinstance(item, dict) else None
        if isinstance(device, dict) and device.get('id'):
            return str(device['id'])
    return None


def classify_evaluation(result, risk_inquiry=True):
    """Classify an Evaluate Order result.

    outcome values:
      decided            usable decision (risk inquiry) or acknowledgment (data only)
      unsent             request definitely not sent (connection never established / no budget)
      rejected           definitive rejection (permanent 4xx); nothing was accepted
      unknown            the provider may have accepted the order; hold and reconcile
    """
    if result['phase'] == 'unsent':
        return {'outcome': 'unsent', 'reason': result['error'], 'sent': False}
    if result['phase'] == 'ambiguous':
        return {'outcome': 'unknown', 'reason': f'no response ({result["error"]})', 'sent': True}
    status = result['status']
    base = {'correlation_id': result.get('correlation_id'), 'status': status, 'sent': True}
    if 200 <= status < 300:
        body = result['body']
        order = body.get('order') if isinstance(body, dict) else None
        if not isinstance(order, dict):
            return {**base, 'outcome': 'unknown', 'reason': 'malformed success response'}
        kount_order_id = order.get('orderId') if isinstance(order.get('orderId'), str) else None
        transactions = order.get('transactions') if isinstance(order.get('transactions'), list) else []
        kount_tx_id = next((t.get('transactionId') for t in transactions
                            if isinstance(t, dict) and t.get('transactionId')), None)
        info = {**base, 'kount_order_id': kount_order_id, 'kount_transaction_id': kount_tx_id,
                'device_id': extract_device_id(order),
                'merchant_order_id': order.get('merchantOrderId')}
        if not kount_order_id:
            return {**info, 'outcome': 'unknown', 'reason': 'success response without orderId'}
        if not risk_inquiry:
            return {**info, 'outcome': 'decided', 'decision': None}
        decision, problem = extract_decision(order)
        if problem:
            return {**info, 'outcome': 'unknown', 'reason': problem}
        return {**info, 'outcome': 'decided', 'decision': decision}
    if status in TRANSIENT_STATUSES:
        return {**base, 'outcome': 'unknown', 'reason': f'HTTP {status}'}
    return {**base, 'outcome': 'rejected', 'reason': f'HTTP {status}'}


def new_attempt_id():
    return uuid.uuid4().hex
