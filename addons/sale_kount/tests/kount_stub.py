"""Local Kount 360 test double: a threaded HTTP server on 127.0.0.1 with scripted responses.

No request ever leaves the machine. Each request is recorded. Responses are taken from a per-route
queue; when the queue is empty a default handler answers (token issued, order approved, update
acknowledged).
"""
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

ORDERS = '/commerce/v2/orders'


def order_body(request_json, decision='APPROVE', order_id='KORD000001', tx_id='KTX000001',
               device_id='DEV1', inquiry_shape='object'):
    request_json = request_json or {}
    transactions = request_json.get('transactions') or [{}]
    inquiry = {'decision': decision, 'device': {'id': device_id}} if decision else {}
    return {'order': {
        'orderId': order_id,
        'merchantOrderId': request_json.get('merchantOrderId'),
        'transactions': [{'transactionId': tx_id,
                          'merchantTransactionId': transactions[0].get('merchantTransactionId')}],
        'riskInquiry': [inquiry] if inquiry_shape == 'array' else inquiry,
    }}


class Response:
    def __init__(self, status=200, body=None, headers=None, delay=0.0, drop=False):
        self.status, self.body, self.headers = status, body, headers or {}
        self.delay, self.drop = delay, drop


class KountStub:
    def __init__(self):
        self.requests = []
        self.queues = {}
        self.lock = threading.Lock()
        self.token_counter = 0
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def _handle(self):
                length = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(length) if length else b''
                parts = urlsplit(self.path)
                try:
                    parsed = json.loads(raw) if raw and self.headers.get(
                        'Content-Type', '').startswith('application/json') else None
                except ValueError:
                    parsed = None
                record = {'method': self.command, 'path': parts.path,
                          'query': parse_qs(parts.query), 'headers': dict(self.headers),
                          'raw': raw, 'json': parsed}
                with stub.lock:
                    stub.requests.append(record)
                response = stub._next(record)
                if response.delay:
                    time.sleep(response.delay)
                if response.drop:
                    self.close_connection = True
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return
                body = response.body
                if callable(body):
                    body = body(record)
                data = body if isinstance(body, bytes) else (
                    json.dumps(body).encode() if body is not None else b'')
                self.send_response(response.status)
                headers = {'Content-Type': 'application/json', 'X-Correlation-Id': 'corr-test',
                           **response.headers}
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PATCH = _handle

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    # --- control -------------------------------------------------------------------------------

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def reset(self):
        with self.lock:
            self.requests.clear()
            self.queues.clear()

    def script(self, route, *responses):
        """route: 'token', 'evaluate', 'update', 'get'."""
        with self.lock:
            self.queues.setdefault(route, []).extend(responses)

    def calls(self, route):
        return [r for r in self.requests if self._route(r) == route]

    # --- routing -------------------------------------------------------------------------------

    @staticmethod
    def _route(record):
        if record['path'] == '/as/token':
            return 'token'
        if record['path'] == ORDERS and record['method'] == 'POST':
            return 'evaluate'
        if record['path'].startswith(ORDERS + '/'):
            return 'update' if record['method'] == 'PATCH' else 'get'
        return 'other'

    def _next(self, record):
        route = self._route(record)
        with self.lock:
            queue = self.queues.get(route)
            if queue:
                return queue.pop(0)
            if route == 'token':
                self.token_counter += 1
                token = f'synthetic-token-{self.token_counter}'
        if route == 'token':
            return Response(200, {'access_token': token, 'token_type': 'Bearer', 'expires_in': 3600})
        if route == 'evaluate':
            return Response(201, lambda rec: order_body(rec['json']))
        if route == 'update':
            return Response(200, lambda rec: {'order': {'orderId': rec['path'].rsplit('/', 1)[1]}})
        return Response(404, {'error': 'not found'})


def unused_port_url():
    """A loopback URL where nothing listens: connections are refused (definitely unsent)."""
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()
    return f'http://127.0.0.1:{port}'
