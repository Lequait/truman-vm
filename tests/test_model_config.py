from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from fastapi.testclient import TestClient

from truman_vm.llm.config import load_models_config
from truman_vm.server.app import create_app

REPO_ROOT = Path(__file__).resolve().parents[1]
SCENARIO_PATH = REPO_ROOT / "scenarios" / "silent-earth-2027" / "scenario.yaml"


def test_load_models_config_with_dotenv_and_shared_defaults(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("TEST_GW_KEY", raising=False)
    monkeypatch.delenv("TEST_GW_URL", raising=False)

    (tmp_path / ".env").write_text(
        'TEST_GW_KEY="sk-secret-unit-test-123"\nTEST_GW_URL=http://127.0.0.1:4999/v1\n',
        encoding="utf-8",
    )
    cfg_file = tmp_path / ".truman.models.yaml"
    cfg_file.write_text(
        """
defaults:
  provider: openai
  base_url: "${TEST_GW_URL}"
  api_key: "${TEST_GW_KEY}"

subject:
  model: "deepseek/deepseek-r1"
director:
  model: "anthropic/claude-sonnet-4"
webgen:
  model: "google/gemini-2.5-flash"
""",
        encoding="utf-8",
    )

    roles = load_models_config(root=tmp_path)
    assert roles.subject.provider == "openai"
    assert roles.subject.base_url == "http://127.0.0.1:4999/v1"
    assert roles.subject.api_key == "sk-secret-unit-test-123"
    assert roles.subject.model == "deepseek/deepseek-r1"
    assert roles.director.model == "anthropic/claude-sonnet-4"
    assert roles.webgen.model == "google/gemini-2.5-flash"


def test_api_models_discover_and_per_role_reset_never_leaks_api_key(tmp_path: Path):
    class _MockOpenAIModels(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                body = json.dumps(
                    {"data": [{"id": "deepseek-v3"}, {"id": "gemini-2.5-flash"}, {"id": "claude-sonnet-4"}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), _MockOpenAIModels)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    try:
        app = create_app(
            repo_root=REPO_ROOT,
            scenario_path=SCENARIO_PATH,
            backend="local",
            models_config_path=tmp_path / "no_local_models.yaml",
        )
        with TestClient(app) as client:
            r_disc = client.post(
                "/api/models/discover",
                json={"provider": "openai", "base_url": f"http://127.0.0.1:{port}/v1", "api_key": "sk-top-secret"},
            )
            assert r_disc.status_code == 200
            models = r_disc.json()["models"]
            assert models == ["claude-sonnet-4", "deepseek-v3", "gemini-2.5-flash"]

            r_reset = client.post(
                "/api/sim/reset",
                json={
                    "backend": "local",
                    "subject_provider": "openai",
                    "subject_model": "deepseek-v3",
                    "subject_base_url": f"http://127.0.0.1:{port}/v1",
                    "subject_api_key": "sk-top-secret-key-do-not-leak",
                    "director_provider": "openai",
                    "director_model": "claude-sonnet-4",
                    "director_base_url": f"http://127.0.0.1:{port}/v1",
                    "director_api_key": "sk-top-secret-key-do-not-leak",
                    "webgen_provider": "openai",
                    "webgen_model": "gemini-2.5-flash",
                    "webgen_base_url": f"http://127.0.0.1:{port}/v1",
                    "webgen_api_key": "sk-top-secret-key-do-not-leak",
                },
            )
            assert r_reset.status_code == 200
            st_text = r_reset.text
            assert "sk-top-secret-key-do-not-leak" not in st_text
            st = r_reset.json()
            assert st["subject_model"] == "openai/deepseek-v3"
            assert st["director_model"] == "openai/claude-sonnet-4"
            assert st["webgen_model"] == "openai/gemini-2.5-flash"
    finally:
        srv.shutdown()
