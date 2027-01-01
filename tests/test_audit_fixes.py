"""Unit/mocked coverage for audit items #1 and #2.

No Anthropic network calls: messages.create is mocked in-process.
Smell-test URL choice uses a local HTTP server or a recorded requests.get.
"""

import inspect
import io
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import anthropic
import pytest

import main
from core import architect, barker
from core.errors import PugError

PLAN = [{"command": "list-posts", "method": "GET", "path": "/posts", "flags": [], "notes": "List posts"}]
CHEW_REPLY = 'BASE_URL: https://api.real.example\n[{"command": "list-posts", "method": "GET", "path": "/posts", "flags": []}]'


class _RecordingMessages:
    def __init__(self, text="OK", stop_reason="end_turn"):
        self.calls = []
        self.text = text
        self.stop_reason = stop_reason

    def create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(
            content=[SimpleNamespace(text=self.text)],
            stop_reason=self.stop_reason,
        )


class _RecordingAnthropic:
    last = None

    def __init__(self, text="OK", stop_reason="end_turn"):
        self.messages = _RecordingMessages(text=text, stop_reason=stop_reason)
        _RecordingAnthropic.last = self

    def __call__(self, api_key=None, **kw):
        return self


def _install_client(monkeypatch, text="OK", stop_reason="end_turn"):
    fake = _RecordingAnthropic(text=text, stop_reason=stop_reason)
    monkeypatch.setattr(architect.anthropic, "Anthropic", fake)
    return fake


# --- Item 1: model, tokens, effort, truncation, key check ---------------------

def test_default_model_is_current_sonnet():
    assert architect.DEFAULT_MODEL == "claude-sonnet-5-6"


def test_installed_sdk_accepts_output_config_effort():
    """Bind the kwargs Pug sends so a signature mismatch fails here, not as TypeError at runtime."""
    client = anthropic.Anthropic(api_key="sk-test")
    sig = inspect.signature(client.messages.create)
    sig.bind(
        model=architect.DEFAULT_MODEL,
        max_tokens=architect.CHEW_MAX_TOKENS,
        messages=[{"role": "user", "content": "x"}],
        system="s",
        output_config={"effort": architect.CHEW_EFFORT},
    )
    sig.bind(
        model=architect.DEFAULT_MODEL,
        max_tokens=architect.KEY_CHECK_MAX_TOKENS,
        messages=[{"role": "user", "content": "Say OK"}],
        output_config={"effort": architect.KEY_CHECK_EFFORT},
    )
    assert 2048 < architect.CHEW_MAX_TOKENS < 21333
    assert architect.KEY_CHECK_MAX_TOKENS > 10


def test_chew_uses_raised_tokens_and_medium_effort(monkeypatch):
    fake = _install_client(monkeypatch, text=CHEW_REPLY)
    plan, config = architect.chew("# docs", api_key="sk-test")
    assert plan[0]["command"] == "list-posts"
    assert config["base_url"] == "https://api.real.example"
    call = fake.messages.calls[0]
    assert call["model"] == architect.DEFAULT_MODEL
    assert call["max_tokens"] == architect.CHEW_MAX_TOKENS
    assert call["output_config"] == {"effort": "medium"}
    assert "thinking" not in call


def test_chew_merge_uses_raised_tokens_and_effort(monkeypatch):
    fake = _install_client(monkeypatch, text=json.dumps(PLAN))
    merged = architect.chew_merge("# docs", PLAN, api_key="sk-test")
    assert merged[0]["path"] == "/posts"
    call = fake.messages.calls[0]
    assert call["max_tokens"] == architect.CHEW_MAX_TOKENS
    assert call["output_config"] == {"effort": architect.CHEW_EFFORT}


def test_refine_uses_raised_tokens_and_effort(monkeypatch):
    reply = "Looks good.\n```json\n" + json.dumps(PLAN) + "\n```"
    fake = _install_client(monkeypatch, text=reply)
    text, updated = architect.refine_turn("add list-posts", [], PLAN, api_key="sk-test")
    assert "Looks good" in text
    assert updated[0]["command"] == "list-posts"
    call = fake.messages.calls[0]
    assert call["max_tokens"] == architect.CHEW_MAX_TOKENS
    assert call["output_config"] == {"effort": architect.CHEW_EFFORT}


@pytest.mark.parametrize("fn", ["chew", "chew_merge", "refine_turn"])
def test_truncated_model_reply_fails_cleanly(monkeypatch, fn):
    _install_client(monkeypatch, text='[{"command": "list-posts"', stop_reason="max_tokens")
    with pytest.raises(ValueError, match="stop_reason=max_tokens"):
        if fn == "chew":
            architect.chew("# docs", api_key="sk-test")
        elif fn == "chew_merge":
            architect.chew_merge("# docs", PLAN, api_key="sk-test")
        else:
            architect.refine_turn("tweak", [], PLAN, api_key="sk-test")


def test_validate_key_uses_adequate_budget_and_low_effort(monkeypatch):
    fake = _install_client(monkeypatch, text="OK")
    assert architect.validate_anthropic_key(api_key="sk-test") is True
    call = fake.messages.calls[0]
    assert call["max_tokens"] == architect.KEY_CHECK_MAX_TOKENS
    assert call["max_tokens"] >= 1024
    assert call["output_config"] == {"effort": "low"}
    # Sonnet 5.6 returns 400 for thinking disabled; do not send that.
    assert "thinking" not in call


def test_validate_key_does_not_fail_on_truncation(monkeypatch):
    _install_client(monkeypatch, text="", stop_reason="max_tokens")
    assert architect.validate_anthropic_key(api_key="sk-test") is True


def test_old_sdk_without_output_config_raises_clear_error():
    class OldMessages:
        def create(self, *, model, max_tokens, messages, system=None):
            raise AssertionError("should not be called")

    client = SimpleNamespace(messages=OldMessages())
    with pytest.raises(PugError, match="output_config"):
        architect._create_message(
            client,
            model="claude-sonnet-5-6",
            max_tokens=16,
            effort="low",
            messages=[{"role": "user", "content": "x"}],
        )


# --- Item 2: smell test, base URL, bark_config --------------------------------

@pytest.fixture
def recording_api():
    """Records GET paths. /posts is 200; /posts/1 is 404 so a wrong first probe fails."""

    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?", 1)[0]
            seen.append(path)
            if path == "/posts":
                status, body = 200, b"[]"
            else:
                status, body = 404, b"{}"
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", seen
    srv.shutdown()


def test_smell_test_scans_past_parameterized_get(recording_api):
    base, seen = recording_api
    plan = [
        {"command": "get-post", "method": "GET", "path": "/posts/{id}", "flags": ["--id"]},
        {"command": "list-posts", "method": "GET", "path": "/posts", "flags": []},
    ]
    ok, err, url = barker.smell_test(plan, base)
    assert ok, err
    assert url.endswith("/posts")
    assert seen == ["/posts"]


def test_smell_test_falls_back_to_id_1_when_every_get_is_parameterized(monkeypatch):
    seen = []

    class FakeResponse:
        status_code = 200
        reason = "OK"

    def fake_get(url, headers=None, timeout=None):
        seen.append(url)
        return FakeResponse()

    monkeypatch.setattr(barker.requests, "get", fake_get)
    plan = [
        {"command": "get-post", "method": "GET", "path": "/posts/{id}", "flags": ["--id"]},
        {"command": "get-user", "method": "GET", "path": "/users/{id}", "flags": ["--id"]},
    ]
    ok, err, url = barker.smell_test(plan, "https://api.example.com")
    assert ok, err
    assert url == "https://api.example.com/posts/1"
    assert seen == ["https://api.example.com/posts/1"]


def test_load_bark_config_uses_bark_config_not_docs_origin(tmp_path):
    (tmp_path / "last_sniff_url").write_text("https://docs.example.com")
    (tmp_path / "bark_config.json").write_text(
        json.dumps({"base_url": "https://api.real.example", "auth_type": "none", "api_key_env": "API_KEY"})
    )
    cfg = barker.load_bark_config(tmp_path)
    assert cfg["base_url"] == "https://api.real.example"


def test_load_bark_config_does_not_fall_back_to_docs_origin(tmp_path):
    (tmp_path / "last_sniff_url").write_text("https://docs.example.com")
    with pytest.raises(ValueError, match="No API base URL"):
        barker.load_bark_config(tmp_path)
    (tmp_path / "bark_config.json").write_text(json.dumps({"base_url": "", "auth_type": "bearer"}))
    with pytest.raises(ValueError, match="bark_config.json"):
        barker.load_bark_config(tmp_path)


def test_load_bark_config_reports_invalid_json(tmp_path):
    path = tmp_path / "bark_config.json"
    path.write_text("{not json")
    with pytest.raises(ValueError, match="Invalid bark_config.json") as ei:
        barker.load_bark_config(tmp_path)
    assert str(path) in str(ei.value)


def test_load_bark_config_reports_non_object_json(tmp_path):
    path = tmp_path / "bark_config.json"
    path.write_text('["https://api.example.com"]')
    with pytest.raises(ValueError, match="expected a JSON object") as ei:
        barker.load_bark_config(tmp_path)
    assert str(path) in str(ei.value)


def _run_main(monkeypatch, *argv, stdin=""):
    monkeypatch.setattr(sys, "argv", ["pug", *argv])
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    try:
        main.main()
    except SystemExit as e:
        return e.code or 0
    return 0


@pytest.fixture
def chew_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in ("ANTHROPIC_API_KEY", "PUG_MODEL", "PUG_DEBUG"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env")
    bone = tmp_path / "bones" / "jp"
    bone.mkdir(parents=True)
    (tmp_path / "bones" / "current").write_text("jp")
    (bone / "last_sniff.md").write_text("# API\nGET /posts\n")
    return tmp_path


def test_chew_saves_config_base_url_without_last_sniff_url(chew_cwd, monkeypatch, capsys):
    def fake_chew(md, **kw):
        return PLAN, {"base_url": "https://api.real.example", "auth_type": "none", "api_key_env": "API_KEY"}

    monkeypatch.setattr(main, "chew", fake_chew)
    assert not (chew_cwd / "bones" / "jp" / "last_sniff_url").exists()
    assert _run_main(monkeypatch, "chew") == 0, capsys.readouterr()
    cfg = json.loads((chew_cwd / "bones" / "jp" / "bark_config.json").read_text())
    assert cfg["base_url"] == "https://api.real.example"


def test_chew_does_not_write_docs_origin_when_base_url_missing(chew_cwd, monkeypatch, capsys):
    (chew_cwd / "bones" / "jp" / "last_sniff_url").write_text("https://docs.example.com")

    def fake_chew(md, **kw):
        return PLAN, {"auth_type": "bearer", "api_key_env": "API_TOKEN"}

    monkeypatch.setattr(main, "chew", fake_chew)
    assert _run_main(monkeypatch, "chew") == 0, capsys.readouterr()
    cfg = json.loads((chew_cwd / "bones" / "jp" / "bark_config.json").read_text())
    assert cfg.get("base_url") in ("", None)
    assert cfg["base_url"] != "https://docs.example.com"
    assert cfg["auth_type"] == "bearer"
    out = capsys.readouterr()
    text = (out.out + out.err).replace("\n", " ")
    assert "did not specify an API base URL" in text
    assert "docs site" in text


def test_bark_invalid_config_exits_with_path(tmp_path):
    bone = tmp_path / "bones" / "jp"
    bone.mkdir(parents=True)
    (tmp_path / "bones" / "current").write_text("jp")
    (bone / "bone_map.json").write_text(json.dumps(PLAN))
    (bone / "bark_config.json").write_text("{bad")
    r = __import__("subprocess").run(
        [sys.executable, str(Path(main.__file__).resolve()), "bark"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        env={k: v for k, v in __import__("os").environ.items() if k not in ("ANTHROPIC_API_KEY", "PUG_MODEL")},
    )
    out = r.stdout + r.stderr
    assert r.returncode == 1, out
    assert "Invalid bark_config.json" in out
    assert "bark_config.json" in out
    assert "Traceback" not in out
