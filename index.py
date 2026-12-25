"""Vercel Python entrypoint (WSGI).

Vercel's Python runtime loads a top-level ``app`` from ``index.py``.
This adapts its WSGI environ to our stdlib ``Handler`` (which was built
for ``ThreadingHTTPServer``) by capturing its response instead of
writing to a socket.  Local long-running use stays ``python run.py``.
"""
import io
import os
import sys
from email.message import Message
from http.client import responses

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dellivery_app.server import Handler  # noqa: E402


class _Adapter(Handler):
    def __init__(self):
        self._status = 200
        self._headers_out = []
        self.wfile = io.BytesIO()
        self.rfile = io.BytesIO(b"")
        self.headers = Message()
        self.command = "GET"
        self.path = "/"
        self.request_version = "HTTP/1.1"
        self.close_connection = True

    # capture instead of socket I/O
    def send_response(self, code, message=None):
        self._status = int(code)

    def send_error(self, code, message=None, explain=None):
        self._status = int(code)
        self.wfile.write(((message or "Error") + "\n").encode())

    def send_header(self, keyword, value):
        self._headers_out.append((keyword, str(value)))

    def end_headers(self, message_body=None):
        pass

    def log_message(self, format, *args):
        pass

    def log_request(self, code="-", size="-"):
        pass

    def log_error(self, format, *args):
        pass

    def handle_one_request(self):
        pass


def app(environ, start_response):
    handler = _Adapter()
    handler.command = environ.get("REQUEST_METHOD", "GET")
    path = environ.get("PATH_INFO") or "/"
    query = environ.get("QUERY_STRING") or ""
    handler.path = path + (("?" + query) if query else "")
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except (TypeError, ValueError):
        length = 0
    body = environ["wsgi.input"].read(length) if length > 0 else b""
    handler.rfile = io.BytesIO(body)
    headers = Message()
    if length > 0 or environ.get("REQUEST_METHOD") == "POST":
        headers["Content-Length"] = str(length)
    if environ.get("CONTENT_TYPE"):
        headers["Content-Type"] = environ["CONTENT_TYPE"]
    for key, value in environ.items():
        if key.startswith("HTTP_"):
            headers[key[5:].replace("_", "-").title()] = value
    handler.headers = headers
    handler._route()
    out = handler.wfile.getvalue()
    status_line = f"{handler._status} {responses.get(handler._status, '')}".strip()
    out_headers = [(k, v) for k, v in handler._headers_out if k.lower() != "content-length"]
    out_headers.append(("Content-Length", str(len(out))))
    start_response(status_line, out_headers)
    return [out]
