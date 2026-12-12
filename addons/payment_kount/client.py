"""Bounded Commerce operations. No request bodies, credentials or remote errors in logs."""
import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass

import requests
from urllib3.util import Retry, Timeout
from urllib3.exceptions import InvalidHeader, MaxRetryError, HTTPError

_cache = {}
_locks = [threading.Lock() for _ in range(32)]
ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")


class Failure(Exception):
    def __init__(self, reason, *, permanent=False, retry_after=0):
        super().__init__(reason)
        self.reason = reason
        self.permanent = permanent
        self.retry_after = retry_after


def send(method, url, headers, payload, remaining):
    timeout = Timeout(total=min(remaining, 4), connect=min(remaining, 2))
    with requests.Session() as session:
        session.trust_env = False  # no netrc credentials, redirects or implicit proxy
        with session.request(
            method,
            url,
            json=payload,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
            stream=True,
        ) as response:
            raw = response.raw.read(512 * 1024 + 1, decode_content=True)
            try:
                body = json.loads(raw) if len(raw) <= 512 * 1024 else None
            except (ValueError, RecursionError):
                body = None
            return response.status_code, response.headers.get("Retry-After"), body


def identifier(value):
    return value if isinstance(value, str) and ID.fullmatch(value) else ""


@dataclass
class Result:
    order_id: str = ""
    transaction_id: str = ""
    decision: str = ""
    device: bool = False
    reason: str = ""


def parse(body, merchant):
    order = body.get("order") if isinstance(body, dict) else None
    if not isinstance(order, dict):
        return Result(reason="malformed_response")
    if order.get("merchantOrderId", merchant) != merchant:
        return Result(reason="order_mismatch")
    inquiries = order.get("riskInquiry")
    if isinstance(inquiries, list):
        inquiries = inquiries[0] if len(inquiries) == 1 else None
    inquiry = inquiries if isinstance(inquiries, dict) else {}
    txs = order.get("transactions")
    tx = txs[0] if isinstance(txs, list) and len(txs) == 1 and isinstance(txs[0], dict) else {}
    decision = inquiry.get("decision")
    valid = decision in ("APPROVE", "DECLINE", "REVIEW")
    device = inquiry.get("device")
    return Result(
        identifier(order.get("orderId")),
        identifier(tx.get("transactionId")),
        decision if valid else "",
        bool(isinstance(device, dict) and device.get("id")),
        "" if valid else "unknown_decision" if decision else "missing_decision",
    )


class Client:
    """Create one instance per logical operation, including token and any refresh."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.key = hashlib.sha256(
            repr((cfg.token_url, cfg.client_id, cfg.api_key)).encode()
        ).digest()
        self.deadline = time.monotonic() + 12
        self.retry = Retry(
            total=cfg.max_retries,
            allowed_methods=None,
            backoff_factor=0.25,
            backoff_jitter=0.25,
            backoff_max=3,
        )
        self.attempts = 0
        self.uncertain = False
        self.duplicate_risk = False
        self.retry_after = 0
        self.refreshed = False
        self.known_order = ""

    def remaining(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise Failure("deadline")
        return left

    def _token(self):
        lock = _locks[self.key[0] % len(_locks)]
        if not lock.acquire(timeout=self.remaining()):
            raise Failure("token_busy")
        try:
            token, expiry = _cache.get(self.key, (None, 0))
            now = time.monotonic()
            if token and expiry > now:
                return token
            data = self._request("POST", self.cfg.token_url, None, auth=True)
            token, lifetime = data.get("access_token"), data.get("expires_in")
            if (
                not isinstance(token, str)
                or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token)
                or type(lifetime) not in (float, int)
                or not 0 < lifetime <= 86400
            ):
                raise Failure("invalid_token_response")
            _cache[self.key] = token, now + lifetime - min(60, lifetime / 5)
            return token
        finally:
            lock.release()

    def _request(self, method, url, payload, *, auth=False):
        if auth:
            headers = {
                "Authorization": "Basic " + self.cfg.api_key,
                "Content-Type": "application/x-www-form-urlencoded",
            }
        else:
            token = self._token()
            headers = {"Authorization": "Bearer " + token}
        left = self.remaining()
        self.attempts += 1
        try:
            status, wait, data = send(method, url, headers, payload, left)
        except (OSError, requests.RequestException, HTTPError):
            status, wait, data = 0, None, None
        writing = not auth and method != "GET"
        if writing and (status in (0, 408) or status >= 500 or 200 <= status < 300):
            self.uncertain = True
        if method == "POST" and not auth and isinstance(data, dict):
            self.known_order = parse(data, payload["merchantOrderId"]).order_id
        self.remaining()
        if 200 <= status < 300:
            if not isinstance(data, dict):
                raise Failure("malformed_token" if auth else "malformed_response")
            return data
        reason = ("token_" if auth else "commerce_") + (str(status) if status else "transport")
        if status == 401 and not auth:
            lock = _locks[self.key[0] % len(_locks)]
            if not lock.acquire(timeout=self.remaining()):
                raise Failure("token_busy")
            try:
                if _cache.get(self.key, (None,))[0] == token:
                    _cache.pop(self.key, None)
            finally:
                lock.release()
            if self.refreshed:
                raise Failure(reason, permanent=True)
            self.refreshed = True
        elif status not in (0, 408, 429) and status < 500:
            raise Failure(reason, permanent=True)
        try:
            delay = self.retry.parse_retry_after(wait) if wait else 0
            self.retry_after = delay
            self.retry = self.retry.increment(method=method, error=OSError(reason))
        except (InvalidHeader, ValueError, OverflowError):
            raise Failure("invalid_retry_after", permanent=True) from None
        except MaxRetryError:
            raise Failure(reason, retry_after=self.retry_after) from None
        delay = max(delay, self.retry.get_backoff_time())
        if delay > 3 or delay >= self.remaining():
            raise Failure("retry_deferred", retry_after=delay)
        time.sleep(delay)
        if writing and self.uncertain:
            if self.known_order:
                lookup = self.get(self.known_order)
                if lookup["order"].get("merchantOrderId") != payload["merchantOrderId"]:
                    self.known_order = ""
                    raise Failure("order_mismatch")
                return lookup
            if method == "PATCH":
                # GET reconciliation is performed by the next durable job.
                raise Failure("uncertain_patch", retry_after=delay)
            self.duplicate_risk = True
        return self._request(method, url, payload, auth=auth)

    def evaluate(self, payload):
        body = self._request("POST", self.cfg.orders_url + "?riskInquiry=true", payload)
        return parse(body, payload["merchantOrderId"])

    def get(self, oid):
        if not identifier(oid):
            raise Failure("missing_order_id", permanent=True)
        body = self._request("GET", self.cfg.orders_url + "/" + oid, None)
        if not isinstance(body.get("order"), dict) or body["order"].get("orderId") != oid:
            raise Failure("unmatched_lookup")
        return body

    def update(self, oid, payload):
        if not identifier(oid):
            raise Failure("missing_order_id", permanent=True)
        body = self._request("PATCH", self.cfg.orders_url + "/" + oid, payload)
        if (
            body.get("orderId") != oid
            or body.get("merchantOrderId", payload["merchantOrderId"]) != payload["merchantOrderId"]
        ):
            raise Failure("unmatched_ack")
