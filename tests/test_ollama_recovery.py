"""Ollama down: restart it when local, and name the cause and the fix everywhere.

Connections are real (a closed port, then a local HTTP server); only the platform
and the launched processes are faked.
"""

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import numpy as np
import pytest

import plugin.store as store_module
from plugin import LanceDBMemoryProvider
from plugin.store import LanceDBStore, MemoryEmbeddingError

WRITE = {
    "domain": "Project",
    "subject": "Alpha",
    "facts": ["port=7777"],
    "tier": 2,
    "category": "project",
}


class FakeOllama:
    """An Ollama that is stopped until start() is called."""

    def __init__(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.embed_status = 200
        self.server = None

    def start(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, status, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._reply(200, {"version": "test"})

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self._reply(fake.embed_status, {"embeddings": [np.ones(768).tolist()]})

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


@pytest.fixture
def ollama(monkeypatch):
    fake = FakeOllama()
    monkeypatch.setattr(store_module, "EMBED_URL", f"http://127.0.0.1:{fake.port}/api/embed")
    monkeypatch.setattr(store_module, "_EMBED_CLIENT", None)
    monkeypatch.setattr(store_module, "_ollama_start_failed_at", None)
    monkeypatch.setattr(store_module, "OLLAMA_START_TIMEOUT", 0.5)
    yield fake
    fake.stop()


@pytest.fixture
def provider(tmp_path):
    instance = LanceDBMemoryProvider(config={"db_path": str(tmp_path / "db")})
    instance.initialize("session")
    return instance


def set_platform(monkeypatch, platform):
    monkeypatch.setattr(store_module, "sys", SimpleNamespace(platform=platform))


def fake_launcher(monkeypatch, on_app=None, on_serve=None):
    """Fake the Windows launches: `ollama list` exits 0 only when the app brings Ollama up."""
    calls = []

    def launch(action):
        def record(command, **kwargs):
            calls.append((command, kwargs))
            if action:
                action()
            return SimpleNamespace(returncode=0 if action else 1)
        return record

    monkeypatch.setattr(store_module, "_find_ollama_windows", lambda: "ollama.exe")
    monkeypatch.setattr(store_module.subprocess, "run", launch(on_app))
    monkeypatch.setattr(store_module.subprocess, "Popen", launch(on_serve))
    return calls


def test_windows_write_starts_ollama_and_succeeds(monkeypatch, ollama, provider):
    set_platform(monkeypatch, "win32")
    calls = fake_launcher(monkeypatch, ollama.start)

    payload = json.loads(provider.handle_tool_call("lancedb_add", WRITE))

    assert payload["success"], payload
    assert provider._store.count() == 1
    assert [command for command, _ in calls] == [["ollama.exe", "list"]]
    # A pipe would be inherited by the background app and block until it exits.
    for stream in ("stdin", "stdout", "stderr"):
        assert calls[0][1][stream] == store_module.subprocess.DEVNULL


def test_windows_app_that_never_starts_its_server_falls_back_to_serve(
    monkeypatch, ollama, provider
):
    set_platform(monkeypatch, "win32")
    calls = fake_launcher(monkeypatch, on_serve=ollama.start)

    payload = json.loads(provider.handle_tool_call("lancedb_add", WRITE))

    assert payload["success"], payload
    assert [command for command, _ in calls] == [["ollama.exe", "list"], ["ollama.exe", "serve"]]


def test_windows_failed_start_explains_and_does_not_retry_at_once(monkeypatch, ollama, provider):
    set_platform(monkeypatch, "win32")
    calls = fake_launcher(monkeypatch)

    for _ in range(2):
        payload = json.loads(provider.handle_tool_call("lancedb_add", WRITE))
        assert payload["retryable"] is True
        assert payload["error"]["code"] == "embedding_failed"
        assert "Ollama is not reachable" in payload["error"]["message"]
        assert "Start menu" in payload["error"]["message"]

    assert len(calls) == 2  # one attempt: the app, then the bare server
    assert provider._store.count() == 0


def test_windows_recovers_during_cooldown_when_the_user_opens_ollama(monkeypatch, ollama, provider):
    set_platform(monkeypatch, "win32")
    fake_launcher(monkeypatch)
    json.loads(provider.handle_tool_call("lancedb_add", WRITE))

    ollama.start()

    assert json.loads(provider.handle_tool_call("lancedb_add", WRITE))["success"]


def linux_commands(monkeypatch, installed, results=None, on_start=lambda: None):
    """Fake PATH and processes; `results` maps a joined command to its exit code."""
    commands = []

    def record(command, **_kwargs):
        line = " ".join(command)
        commands.append(line)
        code = (results or {}).get(line, 0)
        if code == 0 and ("start" in command or command[-1] in {"serve", "list"}):
            on_start()
        return SimpleNamespace(returncode=code)

    set_platform(monkeypatch, "linux")
    monkeypatch.setattr(
        store_module.shutil, "which", lambda name: name if name in installed else None
    )
    monkeypatch.setattr(store_module.subprocess, "run", record)
    monkeypatch.setattr(store_module.subprocess, "Popen", record)
    return commands


NO_USER_UNIT = {"systemctl --user cat ollama.service": 1}
NO_UNIT = {**NO_USER_UNIT, "systemctl cat ollama.service": 1}


@pytest.mark.parametrize("installed, results, last_command", [
    ({"systemctl", "ollama"}, {},
     "systemctl --user --no-ask-password start ollama.service"),
    ({"systemctl", "ollama"}, NO_USER_UNIT,
     "systemctl --no-ask-password start ollama.service"),
    ({"systemctl", "ollama"}, NO_UNIT, "ollama serve"),
    ({"ollama", "ollama.exe"}, {}, "ollama serve"),
    ({"ollama.exe"}, {}, "ollama.exe list"),
], ids=["user-service", "system-service", "no-service", "no-systemd", "wsl-windows-app"])
def test_linux_write_starts_ollama_and_succeeds(
    monkeypatch, ollama, provider, installed, results, last_command
):
    commands = linux_commands(monkeypatch, installed, results, ollama.start)

    payload = json.loads(provider.handle_tool_call("lancedb_add", WRITE))

    assert payload["success"], payload
    assert commands[-1] == last_command


def test_linux_refused_service_start_never_falls_back_to_serve(monkeypatch, ollama, provider):
    start = "systemctl --no-ask-password start ollama.service"
    commands = linux_commands(
        monkeypatch, {"systemctl", "ollama"}, {**NO_USER_UNIT, start: 1}
    )

    payload = json.loads(provider.handle_tool_call("lancedb_add", WRITE))

    assert commands[-1] == start
    assert "sudo systemctl enable --now ollama" in payload["error"]["message"]


def test_macos_launches_nothing_and_says_what_to_open(monkeypatch, ollama, provider):
    set_platform(monkeypatch, "darwin")
    calls = fake_launcher(monkeypatch)

    payload = json.loads(provider.handle_tool_call("lancedb_add", WRITE))

    assert calls == []
    assert "Launch the Ollama app" in payload["error"]["message"]


def test_remote_ollama_is_never_started(monkeypatch, ollama):
    set_platform(monkeypatch, "win32")
    calls = fake_launcher(monkeypatch)
    monkeypatch.setattr(store_module, "EMBED_URL", "http://gpu-box:11434/api/embed")

    assert store_module._start_ollama() is False
    assert calls == []


def test_search_reports_the_outage_instead_of_suggesting_other_words(monkeypatch, ollama, provider):
    linux_commands(monkeypatch, set())

    payload = json.loads(provider.handle_tool_call(
        "lancedb_search", {"query": "how does the gateway behave", "mode": "hybrid"}
    ))

    assert payload["degraded"] is True
    assert "Ollama is not reachable" in payload["message"]
    assert "did not run" in payload["hint"]
    assert "Try other words" not in payload["hint"]


def test_missing_model_names_the_pull_command(ollama, tmp_path):
    ollama.embed_status = 404
    ollama.start()
    store = LanceDBStore(tmp_path / "db", embed_model="missing-model")

    with pytest.raises(MemoryEmbeddingError) as caught:
        store._require_embedding("hello")

    assert "ollama pull missing-model" in caught.value.issue.message


def test_ollama_serve_starts_with_a_minimal_environment(monkeypatch):
    for key in ("PATH", "HOME", "OLLAMA_HOST", "OLLAMA_MODELS", "OPENROUTER_API_KEY",
                "ANTHROPIC_API_KEY", "HERMES_API_TOKEN"):
        monkeypatch.setenv(key, f"value-{key}")
    calls = []

    def record(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(store_module.subprocess, "Popen", record)

    assert store_module._spawn_ollama_serve("ollama") is True

    env = calls[0][1]["env"]
    assert env["PATH"] == "value-PATH"
    assert env["HOME"] == "value-HOME"
    assert env["OLLAMA_HOST"] == "value-OLLAMA_HOST"
    assert env["OLLAMA_MODELS"] == "value-OLLAMA_MODELS"
    assert "OPENROUTER_API_KEY" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert "HERMES_API_TOKEN" not in env


def test_windows_ollama_app_launch_gets_the_minimal_environment(monkeypatch):
    set_platform(monkeypatch, "win32")
    monkeypatch.setenv("OPENROUTER_API_KEY", "secret")
    calls = fake_launcher(monkeypatch)

    store_module._launch_ollama_windows("ollama.exe")

    env = calls[0][1]["env"]
    assert "OPENROUTER_API_KEY" not in env
    assert "PATH" in env


def test_ollama_exe_is_found_when_path_predates_the_install(monkeypatch, tmp_path):
    executable = tmp_path / "Programs" / "Ollama" / "ollama.exe"
    executable.parent.mkdir(parents=True)
    executable.touch()
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    assert store_module._find_ollama_windows() == str(executable)


def test_ollama_exe_in_the_current_directory_is_never_used(monkeypatch, tmp_path):
    (tmp_path / "ollama.exe").touch()
    installed = tmp_path / "custom" / "ollama.exe"
    installed.parent.mkdir()
    installed.touch()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setenv("PATH", ".")
    assert store_module._find_ollama_windows() is None

    monkeypatch.setenv("PATH", store_module.os.pathsep.join([".", str(installed.parent)]))
    assert store_module._find_ollama_windows() == str(installed)
