"""Offline test double for the model only. Never log prompts or credentials."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import time


class Fixture(BaseHTTPRequestHandler):
    def send(self, body, stream=False):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.send(b'{"object":"list","data":[{"id":"fixture-model","object":"model"}]}')

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.path.endswith("/chat/completions")
        assert "MAIL-DEMO-742" in json.dumps(request["messages"])
        content = {"role": "assistant", "content": "DEMO-ACK-742"}
        data = dict(id="chatcmpl-fixture", model="fixture-model", created=int(time.time()))
        if request.get("stream"):
            data["object"] = "chat.completion.chunk"
            chunks = [dict(data, choices=[dict(index=0, delta=delta, finish_reason=finish)])
                      for delta, finish in [(content, None), ({}, "stop")]]
            self.send(("".join("data: "+json.dumps(c)+"\n\n" for c in chunks)+"data: [DONE]\n\n").encode(), True)
        else:
            data.update(object="chat.completion", choices=[dict(index=0, message=content, finish_reason="stop")],
                        usage=dict(prompt_tokens=10, completion_tokens=5, total_tokens=15))
            self.send(json.dumps(data).encode())

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8888), Fixture).serve_forever()
