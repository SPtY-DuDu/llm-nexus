"""A tiny mock LLM upstream for end-to-end testing.

Serves both OpenAI and Anthropic endpoints so the gateway's translation,
failover and streaming can be verified without real API keys.
"""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FAIL_KEYS = set()


class MockHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _auth(self):
        return (self.headers.get("Authorization", "").replace("Bearer ", "")
                or self.headers.get("x-api-key", ""))

    def _read(self):
        n = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(n) or b"{}")

    def _send_json(self, obj, status=200):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.endswith("/models"):
            return self._send_json({"object": "list", "data": [
                {"id": "mock-gpt", "object": "model", "created": 1, "owned_by": "mock"},
                {"id": "mock-claude", "object": "model", "created": 1, "owned_by": "mock"},
            ]})
        self._send_json({"error": "not found"}, 404)

    def do_POST(self):
        key = self._auth()
        if key in FAIL_KEYS:
            return self._send_json({"error": {"message": "bad key"}}, 401)
        body = self._read()
        want_stream = body.get("stream") and self.path.endswith("/chat/completions")
        if want_stream:
            return self._stream_oa()
        if self.path.endswith("/chat/completions"):
            return self._send_json({
                "id": "chatcmpl-mock", "object": "chat.completion", "created": 0,
                "model": body.get("model", "mock"),
                "choices": [{"index": 0, "message": {
                    "role": "assistant", "content": "HELLO FROM " + key[:6]},
                    "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            })
        if self.path.endswith("/messages"):
            return self._send_json({
                "id": "msg-mock", "type": "message", "role": "assistant",
                "model": body.get("model", "mock"),
                "content": [{"type": "text", "text": "HELLO FROM " + key[:6]}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 5, "output_tokens": 3},
            })
        self._send_json({"error": "not found"}, 404)

    def _stream_oa(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for text in ["Hello", " ", "stream"]:
            d = json.dumps({"id": "c1", "model": "mock", "choices": [
                {"index": 0, "delta": {"content": text}, "finish_reason": None}]})
            chunk = f"data: {d}\n\n".encode()
            self.wfile.write(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
            self.wfile.flush()
        d = json.dumps({"id": "c1", "model": "mock", "choices": [
            {"index": 0, "delta": {}, "finish_reason": "stop"}]})
        chunk = f"data: {d}\n\n".encode()
        self.wfile.write(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
        chunk = b"data: [DONE]\n\n"
        self.wfile.write(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n0\r\n\r\n")
        self.wfile.flush()


def start(port=18081):
    srv = ThreadingHTTPServer(("127.0.0.1", port), MockHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


if __name__ == "__main__":
    p = int(sys.argv[1]) if len(sys.argv) > 1 else 18081
    print(f"mock upstream on {p}", flush=True)
    s = start(p)
    threading.Event().wait()
