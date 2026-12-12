"""Run in the disposable test project's Odoo shell. Exercises real cursor boundaries."""
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from psycopg2.errors import SerializationFailure
from odoo import api, SUPERUSER_ID
from odoo.addons.payment_kount import client, transaction, webhook
from odoo.addons.payment_kount.config import Config

assert os.environ.get("KOUNT_TEST_RUN") == "isolated" and not os.environ.get("KOUNT_API_KEY")
registry = env.registry
cfg = Config.parse(
    dict(enabled=True, client_id="987654", api_key="synthetic", fallback_decision="DECLINE")
)
posts = []
early = []


def create_payment():
    tx = env["payment.transaction"].create(
        dict(
            provider_id=env.ref("payment.payment_provider_demo").id,
            payment_method_id=env.ref("payment_demo.payment_method_demo").id,
            operation="online_direct",
            partner_id=env.ref("reference_store.sam").partner_id.id,
            currency_id=env.company.currency_id.id,
            amount=5,
        )
    )
    env.cr.commit()
    return tx.id


def event(merchant, result):
    return dict(
        eventType="OrderUpdate",
        clientId=cfg.client_id,
        merchantOrderId=merchant,
        orderId="synthetic-order",
        fields=[dict(name="order.decision", newValue=result)],
    )


def transport(method, url, headers, payload, remaining):
    if payload is None:
        return 200, None, dict(access_token="synthetic", expires_in=3600)
    assert method == "POST" and url.endswith("?riskInquiry=true")
    merchant = payload["merchantOrderId"]
    posts.append(merchant)
    if len(posts) == 1:
        raise RuntimeError("simulated loss after remote acceptance")
    with registry.cursor() as cr:
        early.append(
            webhook.process(
                api.Environment(cr, SUPERUSER_ID, {}), cfg, event(merchant, "DECLINE"), "first"
            )
        )
    return (
        200,
        None,
        dict(
            order=dict(
                orderId="synthetic-order",
                riskInquiry=dict(decision="REVIEW"),
                transactions=[dict(transactionId="synthetic-tx")],
            )
        ),
    )


def run(payment, barrier=None, outcome=None):
    for retry in range(4):
        try:
            with registry.cursor() as cr:
                local = api.Environment(cr, SUPERUSER_ID, {})
                tx = local["payment.transaction"].browse(payment)
                if barrier and not retry:
                    assert not tx.kount_reviewer
                    if not outcome:
                        assert not tx.kount_decision
                    barrier.wait(timeout=10)
                if outcome:
                    return webhook.process(local, cfg, event(tx.kount_merchant, outcome), outcome)
                tx.action_demo_set_done()
                return tx.state, tx.kount_reason, tx.kount_duplicate_risk
        except SerializationFailure:
            continue
    raise AssertionError("serialization did not converge")


with patch.object(transaction, "settings", return_value=cfg), patch.object(
    client, "send", transport
):
    lost = create_payment()
    try:
        run(lost)
    except RuntimeError as exc:
        assert str(exc) == "simulated loss after remote acceptance"
    else:
        raise AssertionError("fault did not fire")
    assert run(lost) == ("error", "interrupted_evaluation", True)
    assert len(posts) == 1
    delayed = create_payment()
    assert run(delayed)[0] == "done"
    assert early == [503]
    assert run(delayed, outcome="DECLINE") == 200
    assert run(delayed, outcome="DECLINE") == 200
    with registry.cursor() as cr:
        tx = api.Environment(cr, SUPERUSER_ID, {})["payment.transaction"].browse(delayed)
        assert tx.kount_hold and tx._kount_balances() == (5, 5, False)
        assert len(tx.child_transaction_ids) == 2
    payment = create_payment()
    with ThreadPoolExecutor(2) as pool:
        barrier = Barrier(2)
        calls = [pool.submit(run, payment, barrier) for _ in range(2)]
        assert [f.result()[0] for f in calls] == ["done", "done"]
        assert len(posts) == 3 and early == [503, 503]
        barrier = Barrier(2)
        calls = [
            pool.submit(run, payment, barrier, decision) for decision in ("DECLINE", "APPROVE")
        ]
        assert sorted(f.result() for f in calls) == [200, 409]
    with registry.cursor() as cr:
        tx = api.Environment(cr, SUPERUSER_ID, {})["payment.transaction"].browse(payment)
        assert tx.kount_conflict and tx.kount_event
        declined = tx.kount_reviewer == "DECLINE"
        assert tx.kount_hold == declined
        assert tx._kount_balances() == (5, 5 if declined else 0, False)
        assert len(tx.child_transaction_ids) == 1 + int(declined)
        assert len(tx.kount_reports) == 2 + int(declined)
        assert run(payment, outcome=tx.kount_reviewer) == 200
    assert len(posts) == 3
    print(
        "Verified interrupted evaluation, concurrent checkout, early callback and conflicting reviews"
    )
