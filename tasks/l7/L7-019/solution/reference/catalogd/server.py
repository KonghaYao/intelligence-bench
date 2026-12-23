from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


def make_handler(service):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, fmt, *args):
            return

        def _send_raw(self, status, body):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status, payload):
            body = json.dumps(
                payload, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            self._send_raw(status, body)

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/health":
                self._send_json(200, {"status": "ok"})
                return
            if parsed.path == "/stats":
                self._send_json(200, service.stats())
                return
            if parsed.path in ("/price", "/stock"):
                query = parse_qs(parsed.query)
                sku = (query.get("sku") or [""])[0]
                if not sku:
                    self._send_json(400, {"error": "missing_sku"})
                    return
                if parsed.path == "/price":
                    body = service.get_price_body(sku)
                else:
                    body = service.get_stock_body(sku)
                if body is None:
                    self._send_json(404, {"error": "not_found", "sku": sku})
                    return
                self._send_raw(200, body)
                return
            self._send_json(404, {"error": "unknown_path"})

    return Handler


def create_server(service, host="127.0.0.1", port=0):
    handler = make_handler(service)
    return ThreadingHTTPServer((host, int(port)), handler)
