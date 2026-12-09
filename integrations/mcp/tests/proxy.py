"""A small reverse proxy for the remote connector's tests (the SDK end to
end here, and the app's gunicorn identity test, which loads this file by
path).

It stands where nginx or Railway's edge would: it listens on its own port
(the "public" address the app is told about in DOCIST_BASE_URL), forwards
every request to the app, adds ``X-Forwarded-For`` and claims
``X-Forwarded-Proto: https``, and rewrites ``Host`` to the app's internal
address. So anything the app built from the request it sees (scheme, host,
port) would differ from the public URL, and the test would notice. Every
other header the client sent is passed on as is, forged ones included, as
an edge would.
"""
import http.client
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOP_BY_HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te',
              'trailers', 'transfer-encoding', 'upgrade'}


def start(upstream_host, upstream_port, port):
    """Serve on 127.0.0.1:``port`` in a daemon thread; returns the server."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def _forward(self):
            length = int(self.headers.get('Content-Length') or 0)
            body = self.rfile.read(length) if length else None
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in HOP_BY_HOP and k.lower() != 'host'}
            headers['Host'] = f'{upstream_host}:{upstream_port}'
            headers['X-Forwarded-For'] = self.client_address[0]
            headers['X-Forwarded-Proto'] = 'https'
            conn = http.client.HTTPConnection(upstream_host, upstream_port, timeout=120)
            try:
                conn.request(self.command, self.path, body=body, headers=headers)
                response = conn.getresponse()
                data = response.read()
                self.send_response(response.status, response.reason)
                for key, value in response.getheaders():
                    if key.lower() not in HOP_BY_HOP and key.lower() != 'content-length':
                        self.send_header(key, value)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            finally:
                conn.close()

        do_GET = do_POST = do_DELETE = do_OPTIONS = do_HEAD = _forward

    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
