# Kount 360 test double for browser tests. Runs on the web container's loopback only.
# Decision is chosen from the synthetic buyer email: decline+... -> DECLINE, review+... -> REVIEW.
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(sys.argv[1])
LOG = '/tmp/kount_stub_requests.jsonl'


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self):
        raw = self.rfile.read(int(self.headers.get('Content-Length') or 0))
        try:
            body = json.loads(raw) if raw and self.path.startswith('/commerce') else None
        except ValueError:
            body = None
        with open(LOG, 'a') as log:
            log.write(json.dumps({'method': self.command, 'path': self.path, 'json': body}) + '\n')
        if self.path == '/as/token':
            return self.reply(200, {'access_token': 'synthetic-e2e-token', 'expires_in': 3600})
        if self.command == 'POST' and self.path.startswith('/commerce/v2/orders'):
            tx = (body or {}).get('transactions', [{}])[0]
            email = tx.get('billedPerson', {}).get('emailAddress', '')
            decision = 'DECLINE' if email.startswith('decline') else (
                'REVIEW' if email.startswith('review') else 'APPROVE')
            number = sum(1 for _ in open(LOG))
            return self.reply(201, {'order': {
                'orderId': f'E2E{number:06d}', 'merchantOrderId': body.get('merchantOrderId'),
                'transactions': [{'transactionId': f'E2ETX{number:06d}',
                                  'merchantTransactionId': tx.get('merchantTransactionId')}],
                'riskInquiry': {'decision': decision}}})
        if self.command == 'PATCH':
            return self.reply(200, {'order': {'orderId': self.path.rsplit('/', 1)[1]}})
        return self.reply(404, {})

    do_GET = do_POST = do_PATCH = handle_any


import os
with open('/tmp/kount_stub.pid', 'w') as pid:
    pid.write(str(os.getpid()))
ThreadingHTTPServer(('127.0.0.1', PORT), Handler).serve_forever()
