"""Webhook-only gate between a public tunnel and the store.

Forwards exactly ``POST /kount/webhook`` (no query string, body at most 1 MiB) to Odoo and
answers 404 to everything else, so a tunnel pointed here exposes the Kount webhook and nothing
else: no storefront, login, admin or database manager. Standard library only; runs from the
Odoo image as the ``kount-webhook-gate`` Compose service (profile ``kount-tunnel``).

Environment: GATE_PORT (listen port, default 8080), UPSTREAM (default http://web:8069).
"""
import http.client
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

PATH = '/kount/webhook'
MAX_BODY = 1024 * 1024
TIMEOUT = 20
FORWARDED_HEADERS = ('Content-Type', 'X-Event-Timestamp', 'X-Event-Signature', 'User-Agent')
UPSTREAM = urlsplit(os.environ.get('UPSTREAM', 'http://web:8069'))

logging.basicConfig(level=logging.INFO, format='%(asctime)s kount-gate %(message)s')
log = logging.getLogger()


class Gate(BaseHTTPRequestHandler):
    server_version = 'kount-gate'
    sys_version = ''

    def _deny(self, status=404):
        body = b'{"outcome": "not_found"}' if status == 404 else b'{"outcome": "rejected"}'
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != PATH:
            return self._deny()
        try:
            length = int(self.headers.get('Content-Length', ''))
        except ValueError:
            return self._deny(411)
        if length < 0 or length > MAX_BODY:
            return self._deny(413)
        body = self.rfile.read(length)
        headers = {name: self.headers[name] for name in FORWARDED_HEADERS if self.headers.get(name)}
        # Keep the public hostname so Odoo can match the website configured for it.
        headers['Host'] = self.headers.get('Host', '')
        headers['X-Forwarded-Proto'] = 'https'
        headers['Content-Length'] = str(len(body))
        conn = http.client.HTTPConnection(UPSTREAM.hostname, UPSTREAM.port or 80, timeout=TIMEOUT)
        try:
            conn.request('POST', PATH, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read(MAX_BODY)
            status = resp.status
            ctype = resp.getheader('Content-Type', 'application/json')
        except OSError as exc:
            log.warning('upstream error: %s', type(exc).__name__)
            return self._deny(502)
        finally:
            conn.close()
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._deny()

    do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = do_GET

    def log_message(self, fmt, *args):  # request line only: no headers or bodies
        log.info('%s %s', self.address_string(), fmt % args)


if __name__ == '__main__':
    port = int(os.environ.get('GATE_PORT', '8080'))
    ThreadingHTTPServer(('0.0.0.0', port), Gate).serve_forever()
