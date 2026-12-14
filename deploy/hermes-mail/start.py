"""Run a private readiness endpoint until the owner selects and enables a provider."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path

home = Path(os.environ["HERMES_HOME"])
if (home / ".mail-provider-enabled").exists():
    from ruamel.yaml import YAML
    from tools.toolsets import _get_platform_tools

    config = YAML(typ="safe").load((home / "config.yaml").read_text())
    if (config.get("platform_toolsets", {}).get("api_server") != []
            or _get_platform_tools(config, "api_server") or config.get("mcp_servers")
            or any(config.get("memory", {}).get(key) is not False
                   for key in ("memory_enabled", "user_profile_enabled"))):
        raise SystemExit("Mail tool or memory settings changed; inspect profile before enabling the gateway.")
    os.execvp("hermes", ["hermes", "gateway", "run"])


class Waiting(BaseHTTPRequestHandler):
    def reply(self, status, value):
        body = json.dumps(value).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self.reply(200, {"status": "waiting_for_owner"})
        else:
            self.reply(503, {"error": {"code": "provider_not_configured"}})

    def do_POST(self):
        self.reply(503, {"error": {"code": "provider_not_configured"}})

    def log_message(self, *_):
        pass


HTTPServer(("0.0.0.0", 8642), Waiting).serve_forever()
