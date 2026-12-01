"""Unit tests for scripts/redmine.py using mocked HTTP and strict per-agent configs."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "redmine.py"
spec = importlib.util.spec_from_file_location("redmine_cli", SCRIPT_PATH)
assert spec and spec.loader
redmine = importlib.util.module_from_spec(spec)
sys.modules["redmine_cli"] = redmine
spec.loader.exec_module(redmine)


class FakeHTTPResponse:
    def __init__(self, status: int = 200, body: dict | str | None = None) -> None:
        self.status = status
        if body is None:
            self._raw = b""
        elif isinstance(body, str):
            self._raw = body.encode("utf-8")
        else:
            self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "FakeHTTPResponse":
        return self

    def __exit__(self, *args) -> None:
        return None


def make_http_error(code: int, reason: str, body: dict | str = "") -> urllib.error.HTTPError:
    raw = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body.encode("utf-8")
    return urllib.error.HTTPError(
        url="https://redmine.test/api",
        code=code,
        msg=reason,
        hdrs={},
        fp=io.BytesIO(raw),
    )


class RedmineCLITests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.config_dir = Path(self.tmpdir.name) / "redmine-skill"
        self.config_dir.mkdir(mode=0o700)
        self.write_profile("agy", api_key="agy-key")
        self.write_profile("claude", api_key="claude-key")
        self.write_profile("codex", api_key="codex-key")
        self.write_profile("admin", api_key="admin-key")
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "ANTIGRAVITY_AGENT": "1",
            },
            clear=True,
        )
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmpdir.cleanup()

    def write_profile(
        self,
        agent: str,
        *,
        url: str = "https://redmine.test",
        api_key: str = "bot-key",
        extended_api: bool = False,
        declared_agent: str | None = None,
    ) -> Path:
        path = self.config_dir / f"{agent}.json"
        payload = {
            "agent": declared_agent if declared_agent is not None else agent,
            "url": url,
            "api_key": api_key,
            "extended_api": extended_api,
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    def run_cli(
        self,
        argv: list[str],
        *,
        stdin_text: str | None = None,
        with_config_dir: bool = True,
    ) -> tuple[int, str, str]:
        full_argv = (["--config-dir", str(self.config_dir)] if with_config_dir else []) + argv
        stdout, stderr = io.StringIO(), io.StringIO()
        stdin = io.StringIO(stdin_text) if stdin_text is not None else sys.stdin
        with (
            mock.patch.object(sys, "stdout", stdout),
            mock.patch.object(sys, "stderr", stderr),
            mock.patch.object(sys, "stdin", stdin),
        ):
            code = redmine.main(full_argv)
        return code, stdout.getvalue(), stderr.getvalue()

    # ------------------------------------------------------------------
    # Strict Per-Agent Config & Identity Resolution Tests
    # ------------------------------------------------------------------

    def test_env_var_credentials_are_never_used(self) -> None:
        (self.config_dir / "agy.json").unlink()
        with mock.patch.dict(
            os.environ,
            {
                "ANTIGRAVITY_AGENT": "1",
                "REDMINE_URL": "https://redmine.test",
                "REDMINE_API_KEY": "legacy-shared-key",
            },
            clear=True,
        ):
            code, _out, err = self.run_cli(["me"])
        self.assertEqual(code, 1)
        payload = json.loads(err)
        self.assertIn("Missing Redmine config file for 'agy'", payload["error"])

    def test_auto_detection_runtime_markers_and_ignores_codex_home(self) -> None:
        # CODEX_HOME is a persistent user config var and must not trigger codex detection
        with mock.patch.dict(
            os.environ,
            {"ANTIGRAVITY_AGENT": "1", "CODEX_HOME": "/home/user/.codex"},
            clear=True,
        ):
            self.assertEqual(redmine.detect_agent(Path("/tmp/work/scripts/redmine.py")), "agy")

        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}, clear=True):
            self.assertEqual(redmine.detect_agent(Path("/tmp/work/scripts/redmine.py")), "claude")

        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "t-123"}, clear=True):
            self.assertEqual(redmine.detect_agent(Path("/tmp/work/scripts/redmine.py")), "codex")

    def test_auto_detection_path_fallback_and_ambiguity(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                redmine.detect_agent(Path("/home/user/.claude/skills/redmine/scripts/redmine.py")),
                "claude",
            )
            self.assertEqual(
                redmine.detect_agent(Path("/home/user/.codex/skills/redmine/scripts/redmine.py")),
                "codex",
            )
            self.assertEqual(
                redmine.detect_agent(Path("/home/user/.gemini/config/skills/redmine/scripts/redmine.py")),
                "agy",
            )
            self.assertIsNone(redmine.detect_agent(Path("/tmp/shared/scripts/redmine.py")))

        # Ambiguous env markers disambiguated by path
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_AGENT": "1", "CLAUDECODE": "1"}, clear=True):
            self.assertEqual(
                redmine.detect_agent(Path("/home/user/.claude/skills/redmine/scripts/redmine.py")),
                "claude",
            )
            with self.assertRaises(redmine.RedmineAPIError) as ctx:
                redmine.detect_agent(Path("/tmp/shared/scripts/redmine.py"))
            self.assertIn("Ambiguous agent runtime", ctx.exception.message)

    def test_explicit_agent_uses_matching_key_and_redacts_api_key_in_me(self) -> None:
        captured: list[urllib.request.Request] = []

        def fake_urlopen(req, timeout=30.0):
            captured.append(req)
            return FakeHTTPResponse(
                200,
                {"user": {"id": 40, "login": "claude", "admin": False, "api_key": "claude-key"}},
            )

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            code, out, err = self.run_cli(["--agent", "claude", "me"])
        self.assertEqual(code, 0, err)
        self.assertEqual(captured[0].get_header("X-redmine-api-key"), "claude-key")
        data = json.loads(out)
        self.assertEqual(data["agent"], "claude")
        self.assertEqual(data["user"]["login"], "claude")
        self.assertNotIn("api_key", data["user"])

    def test_daily_commands_block_admin_profile_and_invalid_agent_names(self) -> None:
        code, _out, err = self.run_cli(["--agent", "admin", "me"])
        self.assertEqual(code, 1)
        self.assertIn("Profile 'admin' cannot be used", json.loads(err)["error"])

        code, _out, err = self.run_cli(["--agent", "../admin", "me"])
        self.assertEqual(code, 1)
        self.assertIn("Invalid agent name", json.loads(err)["error"])

    def test_mismatched_declared_agent_in_config_rejected(self) -> None:
        self.write_profile("codex", api_key="stolen-key", declared_agent="claude")
        code, _out, err = self.run_cli(["--agent", "codex", "me"])
        self.assertEqual(code, 1)
        self.assertIn("declares agent='claude', expected 'codex'", json.loads(err)["error"])

    # ------------------------------------------------------------------
    # Admin Init & Agent Provisioning / Lifecycle Tests
    # ------------------------------------------------------------------

    def test_admin_init_verifies_admin_and_writes_0600(self) -> None:
        (self.config_dir / "admin.json").unlink()
        with mock.patch(
            "urllib.request.urlopen",
            return_value=FakeHTTPResponse(
                200, {"user": {"id": 1, "login": "rootadmin", "admin": True}}
            ),
        ):
            code, out, err = self.run_cli(
                ["admin", "init", "--url", "https://redmine.test", "--api-key-stdin"],
                stdin_text="secret-admin-key\n",
            )
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["login"], "rootadmin")
        self.assertNotIn("secret-admin-key", out)

        admin_path = self.config_dir / "admin.json"
        self.assertEqual(stat.S_IMODE(admin_path.stat().st_mode), 0o600)
        saved = json.loads(admin_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["api_key"], "secret-admin-key")
        self.assertEqual(saved["agent"], "admin")

        # Rejects non-admin key
        with mock.patch(
            "urllib.request.urlopen",
            return_value=FakeHTTPResponse(
                200, {"user": {"id": 33, "login": "bot", "admin": False}}
            ),
        ):
            code, _out, err = self.run_cli(
                ["admin", "init", "--url", "https://redmine.test", "--api-key-stdin", "--force"],
                stdin_text="non-admin-key",
            )
        self.assertEqual(code, 1)
        self.assertIn("non-admin user", json.loads(err)["error"])

    def test_admin_agent_provision_creates_assigns_writes_and_verifies(self) -> None:
        # Remove existing agent configs so provision writes fresh files
        for name in ("claude", "codex", "agy"):
            (self.config_dir / f"{name}.json").unlink()

        created_users = {
            "claude": {"id": 101, "login": "claude", "api_key": "k-claude", "admin": False},
            "codex": {"id": 102, "login": "codex", "api_key": "k-codex", "admin": False},
            "agy": {"id": 103, "login": "agy", "api_key": "k-agy", "admin": False},
        }
        key_to_user = {u["api_key"]: u for u in created_users.values()}
        memberships_added: list[dict] = []

        def fake_urlopen(req: urllib.request.Request, timeout: float = 30.0):
            url = req.full_url
            method = req.get_method()
            api_key = req.get_header("X-redmine-api-key")

            if url.endswith("/roles.json") and method == "GET":
                return FakeHTTPResponse(200, {"roles": [{"id": 13, "name": "OpenLexer Agent"}]})
            if "/users.json" in url and method == "GET":
                self.assertNotIn("status=&", url)
                self.assertFalse(url.endswith("status="))
                return FakeHTTPResponse(200, {"users": [], "total_count": 0, "offset": 0, "limit": 100})
            if "/projects/openlexer/memberships.json" in url and method == "GET":
                return FakeHTTPResponse(200, {"memberships": [], "total_count": 0, "offset": 0, "limit": 100})
            if url.endswith("/users.json") and method == "POST":
                body = json.loads(req.data.decode("utf-8"))
                login = body["user"]["login"]
                self.assertFalse(body["user"]["admin"])
                return FakeHTTPResponse(201, {"user": created_users[login]})
            if "/projects/openlexer/memberships.json" in url and method == "POST":
                body = json.loads(req.data.decode("utf-8"))
                memberships_added.append(body["membership"])
                return FakeHTTPResponse(201, {"membership": {"id": 200 + len(memberships_added)}})
            if url.endswith("/users/current.json") and method == "GET":
                return FakeHTTPResponse(200, {"user": key_to_user[api_key]})
            raise AssertionError(f"Unexpected HTTP call: {method} {url}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            code, out, err = self.run_cli(
                [
                    "admin",
                    "agent",
                    "provision",
                    "claude",
                    "codex",
                    "agy",
                    "--project",
                    "openlexer",
                    "--role",
                    "openlexer agent",
                ]
            )
        self.assertEqual(code, 0, err)
        # Never leak API keys to stdout
        for secret in ("k-claude", "k-codex", "k-agy", "admin-key"):
            self.assertNotIn(secret, out)

        report = json.loads(out)
        self.assertEqual(len(report["agents"]), 3)
        self.assertEqual(len(memberships_added), 3)
        for item in report["agents"]:
            self.assertEqual(item["action"], "created")
            self.assertTrue(item["config_written"])
            self.assertTrue(item["verified"])
            cfg_path = Path(item["config_path"])
            self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["agent"], item["agent"])
            self.assertEqual(saved["api_key"], created_users[item["agent"]]["api_key"])

    def test_admin_agent_provision_refuses_to_bind_admin_user(self) -> None:
        def fake_urlopen(req: urllib.request.Request, timeout: float = 30.0):
            if "/users.json" in req.full_url:
                return FakeHTTPResponse(
                    200,
                    {
                        "users": [{"id": 1, "login": "claude", "admin": True, "status": 1}],
                        "total_count": 1,
                    },
                )
            raise AssertionError(f"Unexpected call: {req.get_method()} {req.full_url}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            code, _out, err = self.run_cli(["admin", "agent", "provision", "claude", "--force"])
        self.assertEqual(code, 1)
        self.assertIn("Refusing to bind admin Redmine user", json.loads(err)["error"])

    def test_admin_agent_list_and_lock_unlock(self) -> None:
        def fake_verify(req: urllib.request.Request, timeout: float = 30.0):
            key = req.get_header("X-redmine-api-key")
            login = key.replace("-key", "")
            return FakeHTTPResponse(
                200, {"user": {"id": 10, "login": login, "admin": login == "admin"}}
            )

        with mock.patch("urllib.request.urlopen", side_effect=fake_verify):
            code, out, err = self.run_cli(["admin", "agent", "list", "--verify"])
        self.assertEqual(code, 0, err)
        for secret in ("agy-key", "claude-key", "codex-key", "admin-key"):
            self.assertNotIn(secret, out)
        listing = json.loads(out)
        self.assertEqual(listing["total_count"], 4)
        self.assertTrue(all(p["verified"] for p in listing["profiles"]))

        # Lock non-admin user
        captured_put: list[dict] = []

        def fake_lock(req: urllib.request.Request, timeout: float = 30.0):
            if "/users.json" in req.full_url and req.get_method() == "GET":
                return FakeHTTPResponse(
                    200,
                    {"users": [{"id": 102, "login": "codex", "admin": False, "status": 1}], "total_count": 1},
                )
            if req.full_url.endswith("/users/102.json") and req.get_method() == "PUT":
                captured_put.append(json.loads(req.data.decode("utf-8")))
                return FakeHTTPResponse(204)
            if req.full_url.endswith("/users/102.json") and req.get_method() == "GET":
                return FakeHTTPResponse(
                    200, {"user": {"id": 102, "login": "codex", "admin": False, "status": 3}}
                )
            raise AssertionError(f"Unexpected call: {req.get_method()} {req.full_url}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_lock):
            code, out, err = self.run_cli(["admin", "agent", "lock", "codex"])
        self.assertEqual(code, 0, err)
        self.assertEqual(captured_put[0], {"user": {"status": 3}})
        self.assertEqual(json.loads(out)["user_status"], 3)

    # ------------------------------------------------------------------
    # Core Redmine Workflow & Guardrail Tests
    # ------------------------------------------------------------------

    def test_custom_field_scalar_and_json_list(self) -> None:
        fields = redmine.parse_custom_fields(["5=hello", '12=["A", "B"]', "9=plain=with=equals"])
        self.assertEqual(
            fields,
            [
                {"id": 5, "value": "hello"},
                {"id": 12, "value": ["A", "B"]},
                {"id": 9, "value": "plain=with=equals"},
            ],
        )

    def test_custom_field_invalid_json_list_errors(self) -> None:
        with self.assertRaises(redmine.RedmineAPIError) as ctx:
            redmine.parse_custom_fields(["12=[broken"])
        self.assertIn("Invalid JSON list", ctx.exception.message)

    def test_issue_update_blocks_status(self) -> None:
        code, _out, err = self.run_cli(["issue", "update", "42", "--status", "Closed"])
        self.assertEqual(code, 1)
        payload = json.loads(err)
        self.assertIn("Status changes are blocked", payload["error"])
        self.assertIn("issue transition 42", payload["hint"])

    def test_issue_update_metadata_and_multivalue_cf(self) -> None:
        captured: list[urllib.request.Request] = []

        def fake_urlopen(req, timeout=30.0):
            captured.append(req)
            return FakeHTTPResponse(status=204)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            code, out, err = self.run_cli(
                [
                    "issue",
                    "update",
                    "42",
                    "--assignee",
                    "none",
                    "--version",
                    "5",
                    "--done-ratio",
                    "80",
                    "--custom-field",
                    '12=["python","api"]',
                ]
            )
        self.assertEqual(code, 0, err)
        sent = json.loads(captured[0].data.decode("utf-8"))
        self.assertEqual(
            sent["issue"],
            {
                "assigned_to_id": "",
                "fixed_version_id": 5,
                "done_ratio": 80,
                "custom_fields": [{"id": 12, "value": ["python", "api"]}],
            },
        )
        self.assertEqual(json.loads(out)["status"], "ok")

    def test_issue_transition_success_and_silent_rejection(self) -> None:
        responses = [
            FakeHTTPResponse(
                200,
                {
                    "issue": {
                        "id": 10,
                        "status": {"id": 1, "name": "New"},
                        "allowed_statuses": [
                            {"id": 1, "name": "New"},
                            {"id": 2, "name": "In Progress"},
                        ],
                    }
                },
            ),
            FakeHTTPResponse(204),
            FakeHTTPResponse(200, {"issue": {"id": 10, "status": {"id": 2, "name": "In Progress"}}}),
        ]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            code, out, err = self.run_cli(["issue", "transition", "10", "--status", "in progress"])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertTrue(data["verified"])
        self.assertEqual(data["current_status"]["id"], 2)

        with mock.patch(
            "urllib.request.urlopen",
            return_value=FakeHTTPResponse(
                200,
                {
                    "issue": {
                        "id": 10,
                        "status": {"id": 1, "name": "New"},
                        "allowed_statuses": [{"id": 1, "name": "New"}],
                    }
                },
            ),
        ):
            code, _out, err = self.run_cli(["issue", "transition", "10", "--status", "Closed"])
        self.assertEqual(code, 1)
        self.assertIn("not allowed", json.loads(err)["error"])

        silent_responses = [
            FakeHTTPResponse(
                200,
                {
                    "issue": {
                        "id": 10,
                        "status": {"id": 2, "name": "In Progress"},
                        "allowed_statuses": [{"id": 5, "name": "Closed"}],
                    }
                },
            ),
            FakeHTTPResponse(204),
            FakeHTTPResponse(
                200,
                {
                    "issue": {
                        "id": 10,
                        "status": {"id": 2, "name": "In Progress"},
                        "relations": [{"id": 99, "relation_type": "blocked"}],
                    }
                },
            ),
        ]
        with mock.patch("urllib.request.urlopen", side_effect=silent_responses):
            code, _out, err = self.run_cli(["issue", "transition", "10", "--status", "Closed"])
        self.assertEqual(code, 1)
        self.assertIn("silently rejected", json.loads(err)["error"])

    def test_wiki_put_optimistic_locking_create_and_force(self) -> None:
        captured: list[urllib.request.Request] = []

        def fake_existing(req, timeout=30.0):
            captured.append(req)
            if req.get_method() == "GET":
                return FakeHTTPResponse(200, {"wiki_page": {"title": "Arch", "version": 7}})
            return FakeHTTPResponse(204)

        with mock.patch("urllib.request.urlopen", side_effect=fake_existing):
            code, out, err = self.run_cli(["wiki", "put", "myproj", "Arch", "--text", "Updated"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(captured), 2)
        put_body = json.loads(captured[1].data.decode("utf-8"))
        self.assertEqual(put_body["wiki_page"]["version"], 7)
        self.assertEqual(json.loads(out)["previous_version"], 7)

        captured.clear()

        def fake_new(req, timeout=30.0):
            captured.append(req)
            if req.get_method() == "GET":
                raise make_http_error(404, "Not Found")
            return FakeHTTPResponse(201, {"wiki_page": {"title": "NewPage", "version": 1}})

        with mock.patch("urllib.request.urlopen", side_effect=fake_new):
            code, out, err = self.run_cli(["wiki", "put", "myproj", "NewPage", "--text", "Hello"])
        self.assertEqual(code, 0, err)
        put_body = json.loads(captured[1].data.decode("utf-8"))
        self.assertNotIn("version", put_body["wiki_page"])
        self.assertEqual(json.loads(out)["action"], "created")

        captured.clear()
        with mock.patch("urllib.request.urlopen", side_effect=fake_existing):
            code, out, err = self.run_cli(["wiki", "put", "myproj", "Arch", "--text", "Forced", "--force"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].get_method(), "PUT")
        self.assertTrue(json.loads(out)["forced"])

        def fake_conflict(req, timeout=30.0):
            if req.get_method() == "GET":
                return FakeHTTPResponse(200, {"wiki_page": {"title": "Arch", "version": 7}})
            raise make_http_error(409, "Conflict")

        with mock.patch("urllib.request.urlopen", side_effect=fake_conflict):
            code, _out, err = self.run_cli(["wiki", "put", "myproj", "Arch", "--text", "Race"])
        self.assertEqual(code, 1)
        self.assertIn("Conflict (409)", json.loads(err)["hint"])

    def test_extended_api_404_gives_diagnostic_hint(self) -> None:
        self.write_profile("agy", api_key="agy-key", extended_api=True)
        with mock.patch("urllib.request.urlopen", side_effect=make_http_error(404, "Not Found")):
            code, _out, err = self.run_cli(["me"])
        self.assertEqual(code, 1)
        payload = json.loads(err)
        self.assertIn("redmine_extended_api", payload["hint"])
        self.assertIn("extended_api", payload["hint"])

    def test_catalog_auto_pagination_and_issue_search_truncation(self) -> None:
        pages = [
            FakeHTTPResponse(200, {"projects": [{"id": 1}, {"id": 2}], "total_count": 3, "offset": 0, "limit": 2}),
            FakeHTTPResponse(200, {"projects": [{"id": 3}], "total_count": 3, "offset": 2, "limit": 2}),
        ]
        with mock.patch("urllib.request.urlopen", side_effect=pages):
            code, out, err = self.run_cli(["catalog", "projects"])
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(len(data["projects"]), 3)
        self.assertEqual(data["total_count"], 3)

        with mock.patch(
            "urllib.request.urlopen",
            return_value=FakeHTTPResponse(
                200,
                {"issues": [{"id": 1}, {"id": 2}], "total_count": 50, "offset": 0, "limit": 2},
            ),
        ):
            code, out, err = self.run_cli(["issue", "search", "--limit", "2"])
        self.assertEqual(code, 0, err)
        search_data = json.loads(out)
        self.assertTrue(search_data["truncated"])
        self.assertEqual(search_data["total_count"], 50)

    def test_user_search_403_graceful_fallback_hint(self) -> None:
        with mock.patch("urllib.request.urlopen", side_effect=make_http_error(403, "Forbidden")):
            code, _out, err = self.run_cli(["user", "search", "alice"])
        self.assertEqual(code, 1)
        payload = json.loads(err)
        self.assertEqual(payload["status_code"], 403)
        self.assertIn("catalog memberships", payload["hint"])

    def test_admin_request_blocks_delete(self) -> None:
        stderr = io.StringIO()
        with mock.patch.object(sys, "stderr", stderr):
            with self.assertRaises(SystemExit) as ctx:
                redmine.main(["--config-dir", str(self.config_dir), "admin", "request", "DELETE", "/issues/1.json"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("invalid choice: 'DELETE'", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
