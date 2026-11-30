"""Tests for agy_reviewer, configure.py harness modes, and report_sessions."""

from __future__ import annotations

import asyncio
from http import client as http_client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "providers"))

import agy_reviewer  # noqa: E402


class TestConfigureScript(unittest.TestCase):
    def _run_configure(
        self,
        tmp: Path,
        *,
        models_data: dict | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], dict, dict[str, str]]:
        providers_dir = tmp / "providers"
        providers_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / "providers" / "configure.py", providers_dir / "configure.py")
        if models_data is None:
            shutil.copy2(REPO_ROOT / "providers" / "models.yaml", providers_dir / "models.yaml")
        else:
            (providers_dir / "models.yaml").write_text(yaml.safe_dump(models_data), encoding="utf-8")

        omnigent_home = tmp / "omnigent-home"
        work_dir = tmp / "work"
        work_dir.mkdir(exist_ok=True)
        env = {
            "PATH": os.environ["PATH"],
            "NEON_AI_GATEWAY_BASE_URL": "https://gateway.example",
            "NEON_AI_GATEWAY_TOKEN": "nt_live_test_token_12345",
            "OMNIGENT_CONFIG_HOME": str(omnigent_home),
        }
        if extra_env:
            env.update(extra_env)

        proc = subprocess.run(
            [sys.executable, str(providers_dir / "configure.py")],
            cwd=work_dir,
            env=env,
            capture_output=True,
            text=True,
        )
        cfg = {}
        cfg_file = omnigent_home / "config.yaml"
        if cfg_file.exists():
            cfg = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
        reviewer_env = {}
        env_file = work_dir / "reviewer.env"
        if env_file.exists():
            parsed = subprocess.run(
                ["bash", "-c", f"set -a && source {str(env_file)!r} && python3 -c 'import json,os; print(json.dumps({{k: os.environ[k] for k in [\"POLLY_HARNESS\",\"POLLY_MODEL\",\"REVIEWER_MODEL\",\"REVIEWERS\",\"POLLY_REVIEWERS\",\"AGY_REVIEWERS\"]}}))'"],
                capture_output=True,
                text=True,
                check=True,
            )
            reviewer_env = json.loads(parsed.stdout)
        return proc, cfg, reviewer_env

    def test_default_three_reviewers_auto_and_yolo_modes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proc, cfg, rev_env = self._run_configure(Path(td))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                cfg["harness"],
                {
                    "claude-native": {"args": ["--permission-mode", "auto"]},
                    "codex-native": {"args": ["--dangerously-bypass-approvals-and-sandbox"]},
                },
            )
            self.assertEqual(rev_env["AGY_REVIEWERS"], "gemini-4-carbon-high")
            self.assertEqual(
                rev_env["POLLY_REVIEWERS"],
                "claude_code with model claude-sonnet-5-5 (title review-1) and codex with model gpt-6-1-sol (title review-2)",
            )
            self.assertIn("agy with model gemini-4-carbon-high (title review-3)", rev_env["REVIEWERS"])

    def test_static_repair_preserves_claude_args_and_passes_repair_configure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            proc, cfg, rev_env = self._run_configure(
                tmp, extra_env={"OMNIGENT_STATIC_REPAIR": "1"}
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                cfg["harness"]["claude-native"]["args"],
                [
                    "--tools",
                    "Read,Edit,Write,Glob,Grep",
                    "--disallowedTools",
                    "mcp__omnigent__*",
                    "--setting-sources",
                    "",
                    "--strict-mcp-config",
                    "--disable-slash-commands",
                ],
            )
            self.assertEqual(
                cfg["harness"]["codex-native"]["args"],
                ["--dangerously-bypass-approvals-and-sandbox"],
            )
            repair_dir = tmp / "repair"
            shutil.copytree(REPO_ROOT / "agents" / "repair", repair_dir)
            repair_env = {
                "PATH": os.environ["PATH"],
                "OMNIGENT_STATIC_REPAIR": "1",
                "OMNIGENT_CONFIG_HOME": str(tmp / "omnigent-home"),
                "GITHUB_WORKSPACE": str(tmp / "work"),
                **rev_env,
            }
            repair_proc = subprocess.run(
                [sys.executable, str(repair_dir / "configure.py")],
                env=repair_env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(repair_proc.returncode, 0, repair_proc.stderr)
            repair_cfg = yaml.safe_load((repair_dir / "config.yaml").read_text(encoding="utf-8"))
            self.assertEqual(repair_cfg["executor"]["config"]["permission_mode"], "auto")

    def test_agy_only_models_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            models = {
                "neon": {
                    "polly": "claude-sdk",
                    "polly_model": "claude-sonnet-5-5",
                    "reviewers": [{"agent": "agy", "model": "gemini-4-carbon-high"}],
                }
            }
            proc, _, rev_env = self._run_configure(Path(td), models_data=models)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(rev_env["POLLY_REVIEWERS"], "")
            self.assertEqual(rev_env["AGY_REVIEWERS"], "gemini-4-carbon-high")

    def test_unknown_agent_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            models = {
                "neon": {
                    "polly": "claude-sdk",
                    "reviewers": [{"agent": "unknown_agent", "model": "foo"}],
                }
            }
            proc, _, _ = self._run_configure(Path(td), models_data=models)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Unsupported reviewer agent", proc.stderr)


class TestAgyReviewer(unittest.TestCase):
    def test_normalize_neon_gemini_model(self) -> None:
        cases = {
            "gemini-4-carbon": "gemini-4-carbon",
            "gemini-4-argon": "gemini-4-argon",
            "gemini-3.1-flash-lite-preview": "gemini-3-1-flash-lite",
            "gemini-3.8-flash": "gemini-3-8-flash",
            "gemini-3.1-pro-preview": "gemini-3-1-pro",
        }
        for raw, expected in cases.items():
            self.assertEqual(agy_reviewer.normalize_neon_gemini_model(raw), expected)

    def test_neon_gemini_proxy_auth_and_forwarding(self) -> None:
        recorded: list[dict] = []

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                recorded.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "x_goog": self.headers.get("x-goog-api-key"),
                        "body": body.decode("utf-8"),
                    }
                )
                payload = b"data: {\"ok\": true}\n\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        t = threading.Thread(target=upstream.serve_forever, daemon=True)
        t.start()
        try:
            upstream_url = f"http://127.0.0.1:{upstream.server_address[1]}"
            with agy_reviewer.NeonGeminiProxy(upstream_url, "nt_live_secret_xyz") as proxy:
                host_port = proxy.base_url.removeprefix("http://")
                host, port_str = host_port.split(":")
                port = int(port_str)

                # 1. Missing/wrong session key -> 401
                conn = http_client.HTTPConnection(host, port)
                conn.request("POST", "/v1beta/models/gemini-4-carbon:generateContent", body=b"{}", headers={"x-goog-api-key": "wrong"})
                resp = conn.getresponse()
                resp.read()
                conn.close()
                self.assertEqual(resp.status, 401)

                # 2. Unsupported path -> 404
                conn = http_client.HTTPConnection(host, port)
                conn.request("POST", "/v1beta/models/gemini-4-carbon:countTokens", body=b"{}", headers={"x-goog-api-key": proxy.session_key})
                resp = conn.getresponse()
                resp.read()
                conn.close()
                self.assertEqual(resp.status, 404)

                # 3. Valid streaming request -> forwarded with Bearer token & normalized model
                conn = http_client.HTTPConnection(host, port)
                conn.request(
                    "POST",
                    "/v1beta/models/gemini-3.1-pro-preview:streamGenerateContent?alt=sse&key=leak",
                    body=b'{"contents":[]}',
                    headers={
                        "x-goog-api-key": proxy.session_key,
                        "Content-Type": "application/json",
                    },
                )
                resp = conn.getresponse()
                body = resp.read()
                conn.close()
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader("Content-Type"), "text/event-stream")
                self.assertEqual(body, b"data: {\"ok\": true}\n\n")
        finally:
            upstream.shutdown()
            upstream.server_close()

        self.assertEqual(len(recorded), 1)
        self.assertEqual(
            recorded[0]["path"],
            "/gemini/v1beta/models/gemini-3-1-pro:streamGenerateContent?alt=sse",
        )
        self.assertEqual(recorded[0]["auth"], "Bearer nt_live_secret_xyz")
        self.assertIsNone(recorded[0]["x_goog"])
        self.assertEqual(recorded[0]["body"], '{"contents":[]}')

    def test_run_agy_reviews_subprocess_args_scrubbed_env_and_session_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            mock_agy = tmp / "mock-agy"
            capture_file = tmp / "captured.json"
            mock_agy.write_text(
                f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
Path({str(capture_file)!r}).write_text(json.dumps({{
    "argv": sys.argv[1:],
    "env_keys": sorted(os.environ.keys()),
    "gemini_base_url": os.environ.get("GOOGLE_GEMINI_BASE_URL"),
    "gemini_key": os.environ.get("GEMINI_API_KEY"),
}}))
print("Found bug in notebin/store.py:12")
""",
                encoding="utf-8",
            )
            mock_agy.chmod(0o755)

            diff_file = tmp / "pr.diff"
            diff_file.write_text("diff --git a/a.py b/a.py\n", encoding="utf-8")
            models_file = tmp / "models.yaml"
            models_file.write_text(
                yaml.safe_dump(
                    {
                        "neon": {
                            "polly": "claude-sdk",
                            "reviewers": [
                                {"agent": "claude_code", "model": "claude-sonnet-5-5"},
                                {"agent": "agy", "model": "gemini-4-carbon-high"},
                            ],
                        }
                    }
                ),
                encoding="utf-8",
            )
            out_file = tmp / "agy-review.md"
            runtime_dir = tmp / "runtime"

            env_patch = {
                "NEON_AI_GATEWAY_BASE_URL": "https://gateway.example",
                "NEON_AI_GATEWAY_TOKEN": "nt_live_super_secret_token",
                "GH_TOKEN": "ghp_secret_token",
                "GEMINI_API_KEY": "",
            }
            with mock.patch.dict(os.environ, env_patch):
                ran = asyncio.run(
                    agy_reviewer.run_agy_reviews(
                        diff_path=diff_file,
                        focus="Check correctness.",
                        pr_number="42",
                        output_path=out_file,
                        models_file=models_file,
                        timeout_seconds=60,
                        agy_bin=str(mock_agy),
                        runtime_dir=runtime_dir,
                    )
                )

            self.assertTrue(ran)
            captured = json.loads(capture_file.read_text(encoding="utf-8"))
            argv = captured["argv"]
            self.assertIn("--mode", argv)
            self.assertEqual(argv[argv.index("--mode") + 1], "auto")
            self.assertEqual(argv[argv.index("--model") + 1], "gemini-4-carbon-high")
            self.assertIn("--disable-slash-commands", argv)
            self.assertEqual(argv[argv.index("--output-format") + 1], "text")
            self.assertEqual(argv[argv.index("--print-timeout") + 1], "60s")
            self.assertTrue(any(a.startswith("--gemini_dir=") for a in argv))

            self.assertNotIn("NEON_AI_GATEWAY_TOKEN", captured["env_keys"])
            self.assertNotIn("GH_TOKEN", captured["env_keys"])
            self.assertTrue(captured["gemini_base_url"].startswith("http://127.0.0.1:"))
            self.assertNotEqual(captured["gemini_key"], "nt_live_super_secret_token")

            review_text = out_file.read_text(encoding="utf-8")
            self.assertIn("### Reviewer: agy (gemini-4-carbon-high)", review_text)
            self.assertIn("notebin/store.py:12", review_text)

            sessions_lines = (runtime_dir / "agy-sessions.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(sessions_lines), 1)
            session_obj = json.loads(sessions_lines[0])
            self.assertEqual(session_obj["harness"], "agy-subprocess")
            self.assertEqual(session_obj["mode"], "auto")
            self.assertEqual(session_obj["reviewer"], "agy")
            self.assertEqual(session_obj["selected_model"], "gemini-4-carbon-high")

    def test_run_agy_reviews_refuses_leaked_secret(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            mock_agy = tmp / "mock-agy"
            mock_agy.write_text(
                f"#!{sys.executable}\nprint('leaked nt_live_super_secret_token')\n",
                encoding="utf-8",
            )
            mock_agy.chmod(0o755)
            diff_file = tmp / "pr.diff"
            diff_file.write_text("diff\n", encoding="utf-8")
            models_file = tmp / "models.yaml"
            models_file.write_text(
                yaml.safe_dump({"neon": {"polly": "claude-sdk", "reviewers": [{"agent": "agy", "model": "gemini-4-carbon-high"}]}}),
                encoding="utf-8",
            )
            env_patch = {
                "NEON_AI_GATEWAY_BASE_URL": "https://gateway.example",
                "NEON_AI_GATEWAY_TOKEN": "nt_live_super_secret_token",
                "GEMINI_API_KEY": "",
            }
            with mock.patch.dict(os.environ, env_patch):
                with self.assertRaises(RuntimeError):
                    asyncio.run(
                        agy_reviewer.run_agy_reviews(
                            diff_path=diff_file,
                            focus="Check.",
                            pr_number="1",
                            output_path=tmp / "out.md",
                            models_file=models_file,
                            agy_bin=str(mock_agy),
                            runtime_dir=tmp / "runtime",
                        )
                    )
            self.assertFalse((tmp / "out.md").exists())

    def test_run_agy_reviews_noop_when_absent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            models_file = tmp / "models.yaml"
            models_file.write_text(
                yaml.safe_dump({"neon": {"polly": "claude-sdk", "reviewers": [{"agent": "claude_code", "model": "claude-sonnet-5-5"}]}}),
                encoding="utf-8",
            )
            ran = asyncio.run(
                agy_reviewer.run_agy_reviews(
                    diff_path=tmp / "pr.diff",
                    focus="Check.",
                    pr_number="1",
                    output_path=tmp / "out.md",
                    models_file=models_file,
                )
            )
            self.assertFalse(ran)
            self.assertFalse((tmp / "out.md").exists())


class TestReportSessions(unittest.TestCase):
    def test_report_sessions_reads_agy_jsonl_and_screens_secrets(self) -> None:
        # Stub sqlalchemy & omnigent if not installed in the unit-test interpreter.
        fake_omnigent = mock.MagicMock()
        fake_sqlalchemy = mock.MagicMock()
        with mock.patch.dict(
            sys.modules,
            {
                "sqlalchemy": fake_sqlalchemy,
                "omnigent": fake_omnigent,
                "omnigent.db": fake_omnigent,
                "omnigent.db.db_models": fake_omnigent,
            },
        ):
            import report_sessions  # noqa: E402

            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                (root / "agy-sessions.jsonl").write_text(
                    json.dumps(
                        {
                            "session": "agy-abc123",
                            "parent": None,
                            "agent_id": "agy",
                            "agent_name": "agy",
                            "reviewer": "agy",
                            "bound_executor_harness": "agy-subprocess",
                            "harness": "agy-subprocess",
                            "mode": "auto",
                            "claude_native_bridge_bound": False,
                            "selected_model": "gemini-4-carbon-high",
                            "reported_model": "gemini-4-carbon-high",
                            "inference_model": "gemini-4-carbon-high",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                buf = io.StringIO()
                with mock.patch("sys.stdout", buf):
                    report_sessions.report(str(root))
                out = buf.getvalue()
                self.assertIn("Runtime session:", out)
                self.assertIn('"harness": "agy-subprocess"', out)
                self.assertIn('"reviewer": "agy"', out)
                self.assertIn('"mode": "auto"', out)

                # Secret leak rejection
                with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "agy-abc123"}):
                    with self.assertRaises(SystemExit):
                        report_sessions.report(str(root))


if __name__ == "__main__":
    unittest.main()
