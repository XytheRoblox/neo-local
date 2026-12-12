from __future__ import annotations

import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from neo.config import Config, ProviderConfig
from neo.memory.database import Store
from neo.providers.base import ProviderError, Request
from neo.providers.codex import isolated_auth
from neo.providers.mock import MockProvider
from neo.providers.openai_provider import OpenAIProvider
from neo.schemas import Plan, Task
from neo.supervisor.planner import planning_call


def test_openai_compatible_transport(monkeypatch):
    received = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received["path"] = self.path
            received["authorized"] = self.headers.get("Authorization") == "Bearer test-only"
            received["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            data = json.dumps(
                {
                    "choices": [{"message": {"content": '{"edits":[]}'}}],
                    "usage": {
                        "prompt_tokens": 23,
                        "completion_tokens": 5,
                        "prompt_tokens_details": {"cached_tokens": 3},
                    },
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            provider = OpenAIProvider(
                ProviderConfig(
                    name="openai",
                    url=f"http://localhost:{server.server_port}/v1",
                    model="fixture",
                    coding_model="coder",
                )
            )
            response = asyncio.run(
                provider.complete(Request("scoped prompt", "coding", "main", 1, 64))
            )
        finally:
            server.shutdown()
            thread.join()
    assert received == {
        "path": "/v1/chat/completions",
        "authorized": True,
        "body": {
            "model": "coder",
            "messages": [{"role": "user", "content": "scoped prompt"}],
            "max_tokens": 64,
            "temperature": 0,
        },
    }
    assert response.text == '{"edits":[]}'
    assert response.usage is not None
    assert response.usage.model_dump() == {
        "input": 23,
        "output": 5,
        "cached": 3,
        "estimated": False,
    }


def test_planner_rejects_scope_broadening(tmp_path):
    store = Store(tmp_path / "state")
    settings = Config()
    task = Task(id="main", objective="Fix app", criteria=["Pass checks"], writes=["app.py"])
    record = store.create(tmp_path, "fixture", Plan(tasks=[task]), settings)
    mock = MockProvider(
        {
            "plan": [
                {
                    "tasks": [
                        {
                            "id": "main",
                            "objective": "Fix app",
                            "criteria": ["Pass checks"],
                            "writes": ["unapproved.py"],
                        }
                    ]
                }
            ]
        }
    )
    with pytest.raises(ValueError, match="unauthorized write scope"):
        asyncio.run(planning_call(mock, store, record, settings, "Fix app", ["app.py"], [], []))
    assert store.one("SELECT phase FROM token_usage") == {"phase": "planning"}


def test_codex_session_excludes_refresh_secret(monkeypatch, tmp_path):
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        json.dumps(
            {
                "tokens": {
                    "access_token": "test-access",
                    "id_token": "test-identity",
                    "account_id": "test-account",
                    "refresh_token": "test-refresh",
                }
            }
        )
    )
    monkeypatch.delenv("NEO_CODEX_API_KEY", raising=False)
    monkeypatch.setenv("NEO_CODEX_AUTH_FILE", str(auth_file))
    auth_file.chmod(0o600)
    result = isolated_auth()
    assert result["auth_mode"] == "chatgpt"
    assert result["tokens"]["access_token"] == "test-access"
    assert result["tokens"]["refresh_token"] == ""
    assert "test-refresh" in auth_file.read_text()
    auth_file.chmod(0o644)
    with pytest.raises(ProviderError, match="private ChatGPT session"):
        isolated_auth()


def test_codex_api_key_works_without_session_file(monkeypatch):
    monkeypatch.setenv("NEO_CODEX_API_KEY", "test-key")
    monkeypatch.setenv("NEO_CODEX_AUTH_FILE", "/path/that/does/not/exist")
    assert isolated_auth() == {"auth_mode": "apikey", "OPENAI_API_KEY": "test-key"}
