"""One merchant per database. Nonempty process settings take precedence."""
import base64
import os
import re
from dataclasses import dataclass, field
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

DEFAULTS = {
    "enabled": "false",
    "environment": "SANDBOX",
    "client_id": "",
    "channel": "",
    "api_key": "",
    "webhook_public_key": "",
    "max_retries": "2",
    "fallback_decision": "APPROVE",
}
HOSTS = {
    "SANDBOX": ("login-uat.equifax.com", "api-sandbox.kount.com", "TEST"),
    "PRODUCTION": ("login.equifax.com", "api.kount.com", "PROD"),
}
ROUTE = "/payment/kount/webhook"


def public_key(value):
    data = value.replace("\\n", "\n").strip().encode()
    try:
        key = (
            serialization.load_pem_public_key(data)
            if data.startswith(b"-----BEGIN")
            else serialization.load_der_public_key(
                base64.b64decode(b"".join(data.split()), validate=True)
            )
        )
        if isinstance(key, rsa.RSAPublicKey) and key.key_size >= 2048:
            return key
    except Exception:
        pass
    raise ValueError("KOUNT_WEBHOOK_PUBLIC_KEY must be an RSA public key of at least 2048 bits.")


def overrides():
    return {
        k: os.environ["KOUNT_" + k.upper()] for k in DEFAULTS if os.getenv("KOUNT_" + k.upper())
    }


@dataclass(frozen=True)
class Config:
    enabled: bool
    environment: str
    client_id: str
    channel: str
    api_key: str = field(repr=False)
    webhook_public_key: str = field(repr=False)
    max_retries: int
    fallback_decision: str

    @property
    def token_url(self):
        return (
            "https://"
            + HOSTS[self.environment][0]
            + "/as/token?grant_type=client_credentials&scope=k1_integration_api"
        )

    @property
    def orders_url(self):
        return "https://" + HOSTS[self.environment][1] + "/commerce/v2/orders"

    @property
    def ddc(self):
        return HOSTS[self.environment][2]

    @classmethod
    def parse(cls, values):
        v = DEFAULTS | values
        if v["environment"] not in HOSTS:
            raise ValueError("KOUNT_ENVIRONMENT must be SANDBOX or PRODUCTION.")
        if v["fallback_decision"] not in ("APPROVE", "DECLINE"):
            raise ValueError("KOUNT_FALLBACK_DECISION must be APPROVE or DECLINE.")
        if str(v["max_retries"]) not in ("0", "1", "2", "3"):
            raise ValueError("KOUNT_MAX_RETRIES must be 0–3.")
        if str(v["enabled"]).lower() not in ("true", "false", "1", "0"):
            raise ValueError("KOUNT_ENABLED must be true or false.")
        v["enabled"] = str(v["enabled"]).lower() in ("true", "1")
        v["max_retries"] = int(v["max_retries"])
        if v["enabled"] and not (v["client_id"] and v["api_key"]):
            raise ValueError("Set KOUNT_CLIENT_ID and KOUNT_API_KEY before enabling screening.")
        if v["client_id"] and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", v["client_id"]):
            raise ValueError("Invalid KOUNT_CLIENT_ID.")
        if v["api_key"] and (
            not v["api_key"].isascii()
            or not v["api_key"].isprintable()
            or re.search(r"""[\s"']""", v["api_key"])
        ):
            raise ValueError(
                "Use the bare KOUNT_API_KEY without quotes, whitespace or Basic prefix."
            )
        if len(v["channel"]) > 256 or re.search(r"""[<>&"']""", v["channel"]):
            raise ValueError("Invalid KOUNT_CHANNEL.")
        if v["webhook_public_key"]:
            public_key(v["webhook_public_key"])
        return cls(**v)
