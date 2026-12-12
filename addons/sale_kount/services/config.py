"""Central Kount configuration: one definition table shared by ENV and the website settings.

Kount is configured per website (Website > Configuration > Settings, with the website selector).
Precedence: a non-empty environment variable always wins, for every website. When the variable is
unset or empty, the value saved on the website is used, then the documented default. The Kount
channel is the website name. Every value is validated here; an invalid effective configuration
raises ``KountConfigError`` instead of silently changing policy.
"""
import base64
import binascii
import hashlib
import ipaddress
import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit


# Maintainer-confirmed client environment mapping (Kount Developer MCP, 2026-11-23).
ENVIRONMENTS = {
    'SANDBOX': {
        'token_url': 'https://login-uat.equifax.com/as/token',
        'api_base_url': 'https://api-sandbox.kount.com',
        'ddc_environment': 'TEST',
    },
    'PRODUCTION': {
        'token_url': 'https://login.equifax.com/as/token',
        'api_base_url': 'https://api.kount.com',
        'ddc_environment': 'PROD',
    },
}
ORDERS_PATH = '/commerce/v2/orders'
TOKEN_SCOPE = 'k1_integration_api'


class KountConfigError(ValueError):
    """The effective configuration is invalid. ``problems`` lists every issue found."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__('; '.join(self.problems))


def _bool(value):
    text = str(value).strip().lower()
    if text in ('1', 'true', 'yes', 'on'):
        return True
    if text in ('0', 'false', 'no', 'off'):
        return False
    raise ValueError('expected true or false')


def _int_range(low, high):
    def parse(value):
        number = int(str(value).strip())
        if not low <= number <= high:
            raise ValueError(f'expected an integer from {low} to {high}')
        return number
    return parse


def _choice(*allowed):
    def parse(value):
        text = str(value).strip().upper()
        if text not in allowed:
            raise ValueError('expected one of ' + ', '.join(allowed))
        return text
    return parse


def _text(max_length):
    def parse(value):
        text = str(value).strip()
        if len(text) > max_length:
            raise ValueError(f'longer than {max_length} characters')
        return text
    return parse


def _secret(value):
    text = str(value).strip()
    if not text:
        return ''
    if text.lower().startswith('basic '):
        raise ValueError('enter the API key alone, without a "Basic" prefix')
    if any(ch.isspace() for ch in text) or text[:1] in '"\'' or text[-1:] in '"\'':
        raise ValueError('contains whitespace or quotes')
    return text


def _double_url(value):
    text = str(value).strip()
    if not text:
        return ''
    parts = urlsplit(text)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        raise ValueError('expected an http(s) URL')
    host = parts.hostname
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = (host == 'localhost' or host.endswith('.localhost') or host.endswith('.test')
                 or '.' not in host)
    if not local:
        raise ValueError('test doubles must use a loopback, .localhost, .test or single-label host')
    return text.rstrip('/')


def _public_origin(value):
    """Public HTTPS origin Kount posts webhooks to, e.g. https://abc.trycloudflare.com."""
    text = str(value).strip().rstrip('/')
    if not text:
        return ''
    parts = urlsplit(text)
    if parts.scheme != 'https' or not parts.hostname:
        raise ValueError('expected an https:// URL')
    if parts.path or parts.query or parts.fragment or parts.username or parts.password:
        raise ValueError('expected only scheme and host, e.g. https://store.example.com')
    return f'https://{parts.netloc.lower()}'


@dataclass(frozen=True)
class Setting:
    name: str
    parse: object
    default: str
    secret: bool = False
    label: str = ''
    help: str = ''


SETTINGS = [
    Setting('KOUNT_ENABLED', _bool, 'false', label='Enable Kount screening',
            help='Screen customer payments for sales orders before authorization.'),
    Setting('KOUNT_ENVIRONMENT', _choice('SANDBOX', 'PRODUCTION'), 'SANDBOX', label='Environment',
            help='Selects the token URL, API host and device collection mode together.'),
    Setting('KOUNT_CLIENT_ID', _text(64), '', label='Client ID',
            help='Kount 360 client ID, used for authentication and device collection.'),
    Setting('KOUNT_API_KEY', _secret, '', secret=True, label='API key',
            help='Kount 360 portal API key for this environment. Stored server side and never displayed.'),
    Setting('KOUNT_MAX_RETRIES', _int_range(0, 3), '2', label='Maximum retries',
            help='Additional attempts after the first request (0-3) for requests that are safe to retry.'),
    Setting('KOUNT_FALLBACK_DECISION', _choice('APPROVE', 'DECLINE'), 'APPROVE', label='Fallback decision',
            help='Local decision used only after a definitive Evaluate Order failure with no unresolved write.'),
    Setting('KOUNT_WEBHOOK_PUBLIC_KEY', _text(8192), '', label='Webhook public key',
            help='RSA public key from the Kount portal (PEM or bare base64 SPKI).'),
    Setting('KOUNT_TIMEOUT_SECONDS', _int_range(1, 30), '5', label='Attempt timeout (s)',
            help='Timeout for each HTTP attempt.'),
    Setting('KOUNT_DEADLINE_SECONDS', _int_range(2, 60), '15', label='Operation deadline (s)',
            help='Total budget per operation, including authentication, attempts and backoff.'),
    Setting('KOUNT_WEBHOOK_MAX_AGE_SECONDS', _int_range(60, 86400), '2700', label='Webhook max age (s)',
            help='Oldest accepted X-Event-Timestamp (45 minutes by default, as the Kount guide suggests).'),
    Setting('KOUNT_WEBHOOK_MAX_FUTURE_SKEW_SECONDS', _int_range(0, 3600), '300', label='Webhook future skew (s)',
            help='How far in the future an X-Event-Timestamp may be.'),
    Setting('KOUNT_DDC_WAIT_MS', _int_range(0, 15000), '3000', label='Device collection wait (ms)',
            help='Longest time checkout waits for device data collection to finish.'),
    Setting('KOUNT_WEBHOOK_BASE_URL', _public_origin, '', label='Public webhook base URL',
            help='Public HTTPS origin that reaches this store\'s /kount/webhook (for example a '
                 'Cloudflare tunnel). Empty: the website URL is used.'),
    Setting('KOUNT_TEST_DOUBLE_URL', _double_url, '', label='Test double URL',
            help='SANDBOX only. Sends token and order requests to a local test double instead of Kount.'),
]
SETTINGS_BY_NAME = {s.name: s for s in SETTINGS}


def normalize_public_key(text):
    """Return SPKI DER bytes for a PEM or bare base64 SubjectPublicKeyInfo RSA key.

    Accepts literal ``\\n`` escapes and surrounding whitespace. Raises ValueError otherwise.
    """
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    if not text or not text.strip():
        raise ValueError('empty key')
    cleaned = text.strip().replace('\\r', '').replace('\\n', '\n').strip()
    if cleaned.startswith('-----BEGIN'):
        match = re.fullmatch(
            r'-----BEGIN PUBLIC KEY-----\s*([A-Za-z0-9+/=\s]+?)\s*-----END PUBLIC KEY-----', cleaned)
        if not match:
            raise ValueError('only "PUBLIC KEY" (SPKI) PEM armor is supported')
        body = match.group(1)
    else:
        body = cleaned
    try:
        der = base64.b64decode(re.sub(r'\s+', '', body), validate=True)
        key = serialization.load_der_public_key(der)
    except (binascii.Error, ValueError, TypeError) as exc:
        raise ValueError('key could not be decoded as SPKI') from exc
    if not isinstance(key, rsa.RSAPublicKey):
        raise ValueError('key is not an RSA public key')
    return key.public_bytes(serialization.Encoding.DER,
                            serialization.PublicFormat.SubjectPublicKeyInfo)


def key_fingerprint(der):
    return hashlib.sha256(der).hexdigest()


@dataclass(frozen=True)
class KountConfig:
    enabled: bool
    environment: str
    client_id: str
    api_key: str = field(repr=False)
    channel: str
    max_retries: int
    fallback_decision: str
    webhook_public_key_der: bytes = field(repr=False)
    timeout: int
    deadline: int
    webhook_max_age: int
    webhook_future_skew: int
    ddc_wait_ms: int
    test_double_url: str
    webhook_base_url: str
    sources: dict

    @property
    def token_url(self):
        if self.test_double_url:
            return self.test_double_url + '/as/token'
        return ENVIRONMENTS[self.environment]['token_url']

    @property
    def api_base_url(self):
        return self.test_double_url or ENVIRONMENTS[self.environment]['api_base_url']

    @property
    def orders_url(self):
        return self.api_base_url + ORDERS_PATH

    @property
    def ddc_environment(self):
        return ENVIRONMENTS[self.environment]['ddc_environment']

    @property
    def credential_key(self):
        """Token cache scope: environment, endpoint and credential identity/version (no secret)."""
        digest = hashlib.sha256(self.api_key.encode()).hexdigest()[:16]
        return (self.environment, self.token_url, self.client_id, digest)

    @property
    def webhook_key_fingerprint(self):
        return key_fingerprint(self.webhook_public_key_der) if self.webhook_public_key_der else ''

    @property
    def screening_ready(self):
        return self.enabled and bool(self.client_id and self.api_key)


def raw_values(stored=None, environ=None):
    """Return {name: (raw_value, source)} applying ENV > website > default precedence."""
    environ = os.environ if environ is None else environ
    stored = stored or {}
    values = {}
    for setting in SETTINGS:
        env_value = environ.get(setting.name)
        if env_value is not None and str(env_value).strip() != '':
            values[setting.name] = (env_value, 'env')
        elif stored.get(setting.name) not in (None, False, ''):
            values[setting.name] = (stored[setting.name], 'website')
        else:
            values[setting.name] = (setting.default, 'default')
    return values


def env_locked(environ=None):
    """Names of settings fixed by environment variables (read-only on every website)."""
    return [name for name, (_v, source) in raw_values({}, environ).items() if source == 'env']


def parse_value(name, raw):
    return SETTINGS_BY_NAME[name].parse(raw)


def build_config(stored=None, environ=None, channel=''):
    """Validate and return the effective KountConfig, or raise KountConfigError."""
    raw = raw_values(stored, environ)
    parsed, problems = {}, []
    for setting in SETTINGS:
        value, source = raw[setting.name]
        try:
            parsed[setting.name] = setting.parse(value)
        except (ValueError, TypeError) as exc:
            problems.append(f'{setting.label} [{setting.name}, {source}]: {exc}')
    key_der = b''
    if not problems and parsed['KOUNT_WEBHOOK_PUBLIC_KEY']:
        try:
            key_der = normalize_public_key(parsed['KOUNT_WEBHOOK_PUBLIC_KEY'])
        except ValueError as exc:
            problems.append(f'Webhook public key: {exc}')
    if not problems:
        if parsed['KOUNT_TEST_DOUBLE_URL'] and parsed['KOUNT_ENVIRONMENT'] != 'SANDBOX':
            problems.append('The test double URL is only allowed with the Sandbox environment')
        if parsed['KOUNT_DEADLINE_SECONDS'] < parsed['KOUNT_TIMEOUT_SECONDS']:
            problems.append('The operation deadline must be at least the attempt timeout')
        if parsed['KOUNT_ENABLED']:
            missing = [label for name, label in (('KOUNT_CLIENT_ID', 'client ID'),
                                                  ('KOUNT_API_KEY', 'API key'))
                       if not parsed[name]]
            if missing:
                problems.append('Screening is enabled but the Kount %s %s missing. The API key is '
                                'never shown after saving: if a save failed, enter it again.'
                                % (' and '.join(missing), 'is' if len(missing) == 1 else 'are'))
    if problems:
        raise KountConfigError(problems)
    return KountConfig(
        enabled=parsed['KOUNT_ENABLED'],
        environment=parsed['KOUNT_ENVIRONMENT'],
        client_id=parsed['KOUNT_CLIENT_ID'],
        api_key=parsed['KOUNT_API_KEY'],
        channel=(channel or '').strip()[:64],
        max_retries=parsed['KOUNT_MAX_RETRIES'],
        fallback_decision=parsed['KOUNT_FALLBACK_DECISION'],
        webhook_public_key_der=key_der,
        timeout=parsed['KOUNT_TIMEOUT_SECONDS'],
        deadline=parsed['KOUNT_DEADLINE_SECONDS'],
        webhook_max_age=parsed['KOUNT_WEBHOOK_MAX_AGE_SECONDS'],
        webhook_future_skew=parsed['KOUNT_WEBHOOK_MAX_FUTURE_SKEW_SECONDS'],
        ddc_wait_ms=parsed['KOUNT_DDC_WAIT_MS'],
        test_double_url=parsed['KOUNT_TEST_DOUBLE_URL'],
        webhook_base_url=parsed['KOUNT_WEBHOOK_BASE_URL'],
        sources={name: source for name, (_value, source) in raw.items()},
    )


def website_field(setting_name):
    """Field on ``website`` holding a setting, e.g. KOUNT_MAX_RETRIES -> kount_max_retries."""
    return 'kount_' + setting_name[len('KOUNT_'):].lower()


def stored_values(website):
    """Read a website's saved Kount values as raw text (server side, sudo)."""
    if not website:
        return {}
    website = website.sudo()
    values = {}
    for setting in SETTINGS:
        field = website._fields[website_field(setting.name)]
        value = website[field.name]
        if field.type == 'boolean':
            values[setting.name] = 'true' if value else 'false'
        elif field.type == 'integer':
            values[setting.name] = str(value)
        else:
            values[setting.name] = value or ''
    return values


def get_config(env, website=None):
    """Effective configuration for ``website`` (default: the current website)."""
    website = website or env['website'].get_current_website()
    return build_config(stored_values(website), channel=website.name if website else '')
