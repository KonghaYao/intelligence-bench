import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .router import Router


class GatewayRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send_json(self, status_code, payload):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/health":
            self._send_json(200, {"status": "ok"})
        elif path == "/v1/route":
            self._send_json(
                405,
                {"status": "method_not_allowed", "reason": "method_not_allowed"},
            )
        else:
            self._send_json(404, {"status": "not_found", "reason": "not_found"})

    def do_POST(self):
        path = urlsplit(self.path).path
        if path != "/v1/route":
            if path == "/health":
                self._send_json(
                    405,
                    {
                        "status": "method_not_allowed",
                        "reason": "method_not_allowed",
                    },
                )
            else:
                self._send_json(404, {"status": "not_found", "reason": "not_found"})
            return

        content_length_header = self.headers.get("Content-Length")
        try:
            content_length = (
                int(content_length_header)
                if content_length_header is not None
                else 0
            )
            if content_length < 0:
                raise ValueError
        except (TypeError, ValueError):
            self._send_json(
                400,
                {"status": "bad_request", "reason": "invalid_json"},
            )
            return

        raw_body = self.rfile.read(content_length)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._send_json(
                400,
                {"status": "bad_request", "reason": "invalid_json"},
            )
            return

        try:
            with self.server.state_lock:
                result = self.server.router.route(payload)
        except ValueError:
            self._send_json(
                400,
                {"status": "bad_request", "reason": "invalid_request"},
            )
            return
        except Exception:
            self._send_json(
                500,
                {"status": "error", "reason": "internal_error"},
            )
            return

        status_code = self._status_code_for_result(result)
        self._send_json(status_code, result)

    @staticmethod
    def _status_code_for_result(result):
        if result.get("status") == "ok":
            return 200

        reason = result.get("reason")
        if reason in {"quota_exceeded", "tenant_budget_exhausted"}:
            return 429
        if reason in {"no_eligible_model", "all_upstreams_failed"}:
            return 503

        return 500


def create_server(router, host="127.0.0.1", port=0):
    server = ThreadingHTTPServer((host, port), GatewayRequestHandler)
    server.router = router
    server.state_lock = threading.RLock()
    server.daemon_threads = True
    return server


def _read_json(path):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Model gateway HTTP server")
    parser.add_argument("--models", required=True, help="Path to models JSON")
    parser.add_argument("--quotas", required=True, help="Path to quotas JSON")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)

    models_data = _read_json(args.models)
    if isinstance(models_data, dict) and isinstance(models_data.get("models"), list):
        models_data = models_data["models"]

    quotas_data = _read_json(args.quotas)

    router = Router(models_data, quotas_data)
    server = create_server(router, host=args.host, port=args.port)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
