"""Generated-CLI hardening: name-based path flags, HTTP timeout, go.mod versions."""

import json
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest

from core.barker import _build_method_info, generate_go_project

_NETWORK_ERRORS = ("dial tcp", "no such host", "connection refused", "i/o timeout", "proxy.golang.org", "TLS handshake")

PATH_PLAN = [
    {
        "command": "get-user-post",
        "method": "GET",
        "path": "/users/{userId}/posts/{postId}",
        # Flags listed in the opposite order from the path params.
        "flags": ["--post-id", "--user-id", "--verbose"],
        "api_names": {"--verbose": "verbose"},
        "notes": "Get a user's post",
    }
]


def test_path_flags_match_by_name_not_position():
    info = _build_method_info(PATH_PLAN[0])
    assert info["path_param_names"] == ["userId", "postId"]
    assert info["param_names"] == ["user_id", "post_id"]
    assert [f["param"] for f in info["query_fields"]] == ["verbose"]


def test_generated_gomod_pins_current_toolchain(tmp_path, monkeypatch):
    import core.barker as barker

    monkeypatch.setattr(barker.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, b"", b""))
    generate_go_project(PATH_PLAN, {"base_url": "https://api.example.com"}, tmp_path / "cli", cli_name="demo")
    gomod = (tmp_path / "cli" / "go.mod").read_text()
    assert "go 1.26.0" in gomod
    assert "github.com/spf13/cobra v1.10.2" in gomod
    root_go = (tmp_path / "cli" / "cmd" / "root.go").read_text()
    assert "defaultTimeoutSec = 30" in root_go
    assert '"--timeout"' in root_go or '"timeout"' in root_go
    assert "http.DefaultClient" not in root_go
    cmd_go = (tmp_path / "cli" / "cmd" / "get_user_post.go").read_text()
    sprintf = cmd_go.split("fmt.Sprintf", 1)[1]
    assert sprintf.index("get_user_post_user_id") < sprintf.index("get_user_post_post_id")


@pytest.fixture(scope="module")
def echo_and_slow():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/slow":
                time.sleep(3)
                payload = {"ok": True}
            else:
                payload = {"method": self.command, "path": parsed.path, "query": parsed.query}
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture(scope="module")
def built_named_cli(tmp_path_factory):
    if shutil.which("go") is None:
        pytest.skip("go is not on PATH")
    out_dir = tmp_path_factory.mktemp("namedcli")
    generate_go_project(PATH_PLAN, {"base_url": "https://api.example.com", "auth_type": "none"}, out_dir, cli_name="demo")
    binary = out_dir / "bin" / "demo"
    if not binary.exists():
        log = (out_dir / "build.log").read_text() if (out_dir / "build.log").exists() else ""
        if any(s in log for s in _NETWORK_ERRORS):
            pytest.skip(f"go could not download modules:\n{log}")
        pytest.fail(f"go build failed:\n{log}")
    gomod = (out_dir / "go.mod").read_text()
    assert "github.com/spf13/cobra v1.10.2" in gomod
    return binary


def test_generated_cli_maps_path_flags_by_name(built_named_cli, echo_and_slow):
    r = subprocess.run(
        [str(built_named_cli), "get-user-post", "--post-id", "p9", "--user-id", "u1", "--base-url", echo_and_slow],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0, r.stderr
    body = json.loads(r.stdout)
    assert body["path"] == "/users/u1/posts/p9"


def test_generated_cli_times_out_slow_endpoint(tmp_path_factory, echo_and_slow):
    if shutil.which("go") is None:
        pytest.skip("go is not on PATH")
    plan = [{"command": "slow", "method": "GET", "path": "/slow", "flags": [], "notes": "slow"}]
    out_dir = tmp_path_factory.mktemp("slowcli")
    generate_go_project(plan, {"base_url": echo_and_slow, "auth_type": "none"}, out_dir, cli_name="slowcli")
    binary = out_dir / "bin" / "slowcli"
    if not binary.exists():
        log = (out_dir / "build.log").read_text() if (out_dir / "build.log").exists() else ""
        if any(s in log for s in _NETWORK_ERRORS):
            pytest.skip(f"go could not download modules:\n{log}")
        pytest.fail(f"go build failed:\n{log}")
    start = time.monotonic()
    r = subprocess.run(
        [str(binary), "slow", "--timeout", "1"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    elapsed = time.monotonic() - start
    assert r.returncode != 0
    assert r.stdout == ""
    assert elapsed < 3
    assert "timeout" in (r.stderr.lower() + r.stdout.lower()) or "deadline" in r.stderr.lower()
