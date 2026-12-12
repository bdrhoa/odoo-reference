"""Run only as a separate local test process with tests/ mounted read-only."""
import json
import os
import sys
from pathlib import Path

import odoo.cli
import odoo.addons

odoo.addons.__path__.append("/mnt/extra-addons")
from odoo.addons.payment_kount import client

if os.environ.get("KOUNT_TEST_RUN") != "isolated" or os.environ.get("KOUNT_API_KEY"):
    raise RuntimeError("Use an isolated test database with no API key")
os.environ.update(
    KOUNT_ENABLED="true",
    KOUNT_ENVIRONMENT="SANDBOX",
    KOUNT_CLIENT_ID="987654",
    KOUNT_API_KEY="synthetic",
    KOUNT_CHANNEL="SYNTHETIC",
    KOUNT_WEBHOOK_PUBLIC_KEY="",
)


def synthetic(method, url, headers, payload, remaining):
    if url.startswith("https://login-uat.equifax.com/as/token?"):
        return 200, None, dict(access_token="synthetic", expires_in=300)
    assert url.startswith("https://api-sandbox.kount.com/commerce/v2/orders")
    if method == "PATCH":
        oid = url.rsplit("/", 1)[-1]
        return 200, None, dict(orderId=oid, merchantOrderId=payload["merchantOrderId"])
    assert method == "POST" and url.endswith("?riskInquiry=true")
    merchant = payload["merchantOrderId"]
    assert payload["transactions"][0]["payment"] == {"type": "NONE"}
    with Path("/tmp/synthetic-orders.jsonl").open("a") as f:
        print(json.dumps(payload), file=f)
    return (
        200,
        None,
        {
            "order": dict(
                orderId="test-" + merchant,
                merchantOrderId=merchant,
                riskInquiry={"decision": "APPROVE"},
                transactions=[{"transactionId": "tx-" + merchant}],
            )
        },
    )


client.send = synthetic
sys.argv = [
    "odoo",
    "-d",
    "reference",
    "--db_host=db",
    "--db_user=odoo",
    "--db_password=" + os.environ["PASSWORD"],
    "--log-level=warn",
]
odoo.cli.main()
