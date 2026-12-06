"""A local webhook to try VERILAYS_WEBHOOK_URL by hand: it prints every failure the worker POSTs.

    uv run python tests/webhook_receiver.py              # listens on http://127.0.0.1:8765/
    export VERILAYS_WEBHOOK_URL=http://127.0.0.1:8765/
    uv run verilays worker --every 5                     # in another terminal
"""
import http.server
import json
import sys

PORT = 8765


class Receiver(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(length))
        print(f"\n--- {body['status']}: {body['tool_name']} ---")
        print(body["text"])
        print(json.dumps(body, indent=2))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else PORT
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Receiver)
    print(f"listening on http://127.0.0.1:{port}/ (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
