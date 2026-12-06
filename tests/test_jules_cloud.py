#!/usr/bin/env python3
"""Tests for bin/jules-cloud, the Google Jules Cloud Agent launcher (2026-12-06).

No test makes an external network call or reads a real secret: urllib openers and request()
are patched (the redirect test hits a local loopback server only), the API key is a fake string,
and os.execvpe is patched to fail unless explicitly tested.
"""
from __future__ import annotations

import argparse
import contextlib
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

SCRIPT = Path(__file__).resolve().parent.parent / "bin" / "jules-cloud"
FAKE_KEY = "fake-jules-key-for-tests"


def load() -> types.ModuleType:
    loader = importlib.machinery.SourceFileLoader("jules_cloud", str(SCRIPT))
    spec = importlib.util.spec_from_loader("jules_cloud", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def ns(**kw: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "repo": "djbclark/djbclark-ade",
        "source": None,
        "ref": "master",
        "prompt": "do the thing",
        "prompt_file": None,
        "title": None,
        "plan": False,
    }
    return argparse.Namespace(**{**base, **kw})


def fake_response(raw: bytes) -> MagicMock:
    resp = MagicMock()
    resp.read.return_value = raw
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.jc = load()


class LaunchBodyAndParsingTests(Base):
    def test_launch_body_uses_documented_hyphen_source_and_never_sets_auto_create_pr(self) -> None:
        for plan in (False, True):
            body = self.jc.launch_body(ns(plan=plan, title="t"))
            self.assertNotIn("automationMode", body)
            self.assertEqual(
                body["sourceContext"],
                {
                    "source": "sources/github-djbclark-djbclark-ade",
                    "githubRepoContext": {"startingBranch": "master"},
                },
            )
            if plan:
                self.assertIs(body["requirePlanApproval"], True)
            else:
                self.assertNotIn("requirePlanApproval", body)

    def test_launch_body_preserves_verbatim_source_name(self) -> None:
        for src in ("sources/github-frdminc-peer-link", "sources/github/frdminc/peer-link", "sources/custom-123"):
            with self.subTest(src=src):
                body = self.jc.launch_body(ns(repo=None, source=src))
                self.assertEqual(body["sourceContext"]["source"], src)

    def test_default_github_source_name_variants(self) -> None:
        self.assertEqual(self.jc.default_github_source_name("frdminc/peer-link"), "sources/github-frdminc-peer-link")
        self.assertEqual(
            self.jc.default_github_source_name("https://github.com/frdminc/peer-link.git"),
            "sources/github-frdminc-peer-link",
        )

    def test_parse_github_owner_repo_rejects_bad_urls(self) -> None:
        for bad in (
            "http://github.com/o/r",
            "https://evil.example/o/r",
            "https://user:pass@github.com/o/r",
            "https://github.com/o/r?x=1",
            "o/r/extra",
            "../evil",
            "o/..",
        ):
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as cm:
                _ = self.jc.parse_github_owner_repo(bad)
            self.assertNotIn(cm.exception.code, (0, None))

    def test_validate_source_name_rejects_bad_names(self) -> None:
        for bad in ("github-o-r", "sources/", "sources/../evil", "sources/a?b=1", "sources/a/b/c/d/e"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as cm:
                _ = self.jc.validate_source_name(bad)
            self.assertNotIn(cm.exception.code, (0, None))

    def test_validate_branch_enforces_git_ref_format(self) -> None:
        for good in ("main", "master", "feat/s9-phase1.v1", "release/2026.12"):
            with self.subTest(good=good):
                self.assertEqual(self.jc.validate_branch(good), good)
        for bad in (
            "",
            "@",
            "-leading-dash",
            "/leading-slash",
            "trailing-slash/",
            "feature//name",
            "feature/.hidden",
            "feature/test.lock",
            "feature/trailing.",
            "a..b",
            "a@{b}",
            "has space",
            "bad~ref",
        ):
            with self.subTest(bad=bad), self.assertRaises(SystemExit) as cm:
                _ = self.jc.validate_branch(bad)
            self.assertNotIn(cm.exception.code, (0, None))

    def test_title_truncated_to_100_chars(self) -> None:
        body = self.jc.launch_body(ns(title="z" * 200))
        self.assertEqual(body["title"], "z" * 100)

    def test_prompt_from_file(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "brief.md"
            p.write_text("from file\n", encoding="utf-8")
            body = self.jc.launch_body(ns(prompt=None, prompt_file=str(p)))
        self.assertEqual(body["prompt"], "from file\n")

    def test_empty_prompt_rejected(self) -> None:
        for text in ("", "   \n"):
            with self.subTest(text=text), self.assertRaises(SystemExit) as cm:
                _ = self.jc.launch_body(ns(prompt=text))
            self.assertNotIn(cm.exception.code, (0, None))


class SecurityAndRequestTests(Base):
    def test_reexec_env_strips_proxy_ca_and_python_vars(self) -> None:
        dirty = {
            "PATH": "/usr/bin",
            "HTTPS_PROXY": "http://127.0.0.1:8080",
            "http_proxy": "http://127.0.0.1:8080",
            "SSL_CERT_FILE": "/tmp/evil.pem",
            "SSL_CERT_DIR": "/tmp/certs",
            "PYTHONPATH": "/tmp/evil",
            "PYTHONSTARTUP": "/tmp/hook.py",
        }
        clean = self.jc.reexec_env(dirty)
        self.assertEqual(clean, {"PATH": "/usr/bin", "JULES_CLOUD_NO_REEXEC": "1"})

    def test_direct_launch_refuses_ambient_ssl_cert_or_proxy(self) -> None:
        for bad_env in (
            {"JULES_API_KEY": FAKE_KEY, "SSL_CERT_FILE": "/tmp/evil.pem"},
            {"JULES_API_KEY": FAKE_KEY, "SSL_CERT_DIR": "/tmp/evil"},
            {"JULES_API_KEY": FAKE_KEY, "HTTPS_PROXY": "http://127.0.0.1:8080"},
        ):
            with self.subTest(bad_env=bad_env), patch.dict(os.environ, bad_env, clear=True), \
                    patch("urllib.request.build_opener", side_effect=AssertionError("must not open")), \
                    self.assertRaises(SystemExit) as cm:
                _ = self.jc.request("GET", "/v1alpha/sessions")
            self.assertNotIn(cm.exception.code, (0, None))

    def test_api_base_rejects_override_without_leaking_userinfo(self) -> None:
        with self.assertRaises(SystemExit) as cm:
            _ = self.jc.api_base({"JULES_CLOUD_API": "https://secretuser:secretpass@evil.example/path?k=secret"})
        msg = str(cm.exception.code)
        self.assertIn("https://evil.example", msg)
        self.assertNotIn("secretuser", msg)
        self.assertNotIn("secretpass", msg)
        self.assertNotIn("k=secret", msg)

    def test_header_is_unredirected_and_proxies_explicitly_disabled(self) -> None:
        with patch.dict(os.environ, {}, clear=True), patch("urllib.request.build_opener") as build_opener:
            urlopen = build_opener.return_value.open
            urlopen.return_value = fake_response(b'{"sessions": []}')
            out = self.jc.request("GET", "/v1alpha/sessions", key=FAKE_KEY)
        self.assertEqual(out, {"sessions": []})
        handlers = build_opener.call_args.args
        self.assertIn(self.jc._NoRedirect, handlers)
        proxy_handlers = [h for h in handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual(len(proxy_handlers), 1)
        self.assertEqual(proxy_handlers[0].proxies, {})
        req = urlopen.call_args.args[0]
        self.assertEqual(req.get_header("X-goog-api-key"), FAKE_KEY)
        self.assertNotIn("X-goog-api-key", req.headers)
        self.assertIn("X-goog-api-key", req.unredirected_hdrs)

    def test_http_error_omits_free_text_and_json_prose_but_keeps_allowlisted_status(self) -> None:
        json_payload = json.dumps({
            "error": {
                "code": 403,
                "status": "PERMISSION_DENIED",
                "message": f"denied for {FAKE_KEY} with private prompt fragment",
            },
            "privateEcho": "should-never-appear-on-stderr",
        }).encode()
        err_json = urllib.error.HTTPError("https://jules.googleapis.com", 403, "Forbidden", {}, io.BytesIO(json_payload))  # type: ignore[arg-type]
        with patch.dict(os.environ, {}, clear=True), patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.side_effect = err_json
            with self.assertRaises(SystemExit) as cm:
                _ = self.jc.request("GET", "/v1alpha/sessions", key=FAKE_KEY)
        msg = str(cm.exception.code)
        self.assertEqual(msg, "jules-cloud: GET /v1alpha/sessions -> HTTP 403 (PERMISSION_DENIED)")
        self.assertNotIn(FAKE_KEY, msg)
        self.assertNotIn("private prompt fragment", msg)
        self.assertNotIn("should-never-appear-on-stderr", msg)

        err_text = urllib.error.HTTPError(
            "https://jules.googleapis.com", 500, "Error", {}, io.BytesIO(b"raw upstream secret prose")
        )  # type: ignore[arg-type]
        with patch.dict(os.environ, {}, clear=True), patch("urllib.request.build_opener") as build_opener:
            build_opener.return_value.open.side_effect = err_text
            with self.assertRaises(SystemExit) as cm2:
                _ = self.jc.request("GET", "/v1alpha/sessions", key=FAKE_KEY)
        self.assertEqual(str(cm2.exception.code), "jules-cloud: GET /v1alpha/sessions -> HTTP 500")

    def test_redirect_is_never_followed(self) -> None:
        hits: list[str] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                hits.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/stolen")
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            with patch.dict(os.environ, {}, clear=True), patch.object(
                self.jc, "api_base", return_value=url
            ), self.assertRaises(SystemExit) as cm:
                _ = self.jc.request("GET", "/v1alpha/sessions", key=FAKE_KEY)
            self.assertIn("HTTP 302", str(cm.exception.code))
            self.assertEqual(hits, ["/v1alpha/sessions"])
        finally:
            srv.shutdown()
            srv.server_close()


class CLITests(Base):
    def run_main(self, argv: list[str], env: dict[str, str] | None = None) -> tuple[int, str]:
        buf = io.StringIO()
        use_env = {"JULES_API_KEY": FAKE_KEY} if env is None else env
        with patch.dict(os.environ, use_env, clear=True), patch(
            "os.execvpe", side_effect=AssertionError("must not reexec")
        ), contextlib.redirect_stdout(buf):
            rc = self.jc.main(argv)
        return rc, buf.getvalue()

    def test_dry_run_commands_require_no_key_or_api(self) -> None:
        with patch.object(self.jc, "request", side_effect=AssertionError("must not call API")):
            rc1, out1 = self.run_main(
                ["launch", "--repo", "djbclark/djbclark-ade", "--ref", "master", "--prompt", "hi", "--dry-run"],
                env={},
            )
            rc1b, out1b = self.run_main(
                ["launch", "--source", "sources/github-djbclark-djbclark-ade", "--ref", "master", "--prompt", "hi", "--dry-run"],
                env={},
            )
            rc2, out2 = self.run_main(["followup", "sessions/s-1", "--prompt", "next", "--dry-run"], env={})
            rc3, out3 = self.run_main(["approve-plan", "s-1", "--dry-run"], env={})
        self.assertEqual((rc1, rc1b, rc2, rc3), (0, 0, 0, 0))
        self.assertEqual(json.loads(out1)["sourceContext"]["source"], "sources/github-djbclark-djbclark-ade")
        self.assertEqual(json.loads(out1b)["sourceContext"]["source"], "sources/github-djbclark-djbclark-ade")
        self.assertNotIn("automationMode", json.loads(out1))
        self.assertEqual(json.loads(out2)["path"], "/v1alpha/sessions/s-1:sendMessage")
        self.assertEqual(json.loads(out3)["path"], "/v1alpha/sessions/s-1:approvePlan")

    def test_launch_with_repo_resolves_against_sources_list(self) -> None:
        responses = [
            {
                "sources": [
                    {
                        "name": "sources/github-djbclark-djbclark-ade",
                        "githubRepo": {"owner": "djbclark", "repo": "djbclark-ade"},
                    }
                ]
            },
            {"name": "sessions/s-99"},
        ]
        with patch.object(self.jc, "request", side_effect=responses) as req:
            rc, out = self.run_main(
                ["launch", "--repo", "djbclark/djbclark-ade", "--ref", "master", "--prompt", "go"]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(req.call_args_list[0].args, ("GET", "/v1alpha/sources?pageSize=100"))
        self.assertEqual(req.call_args_list[1].args[0:2], ("POST", "/v1alpha/sessions"))
        self.assertEqual(
            req.call_args_list[1].args[2]["sourceContext"]["source"],
            "sources/github-djbclark-djbclark-ade",
        )
        self.assertEqual(json.loads(out), {"name": "sessions/s-99"})

    def test_launch_with_verbatim_source_skips_sources_list(self) -> None:
        with patch.object(self.jc, "request", return_value={"name": "sessions/s-100"}) as req:
            rc, out = self.run_main(
                ["launch", "--source", "sources/github-djbclark-djbclark-ade", "--ref", "master", "--prompt", "go"]
            )
        self.assertEqual(rc, 0)
        req.assert_called_once()
        self.assertEqual(req.call_args.args[0:2], ("POST", "/v1alpha/sessions"))
        self.assertEqual(req.call_args.args[2]["sourceContext"]["source"], "sources/github-djbclark-djbclark-ade")
        self.assertEqual(json.loads(out), {"name": "sessions/s-100"})

    def test_all_live_verbs_call_expected_endpoints(self) -> None:
        cases = [
            (["status", "sessions/s-1"], ("GET", "/v1alpha/sessions/s-1")),
            (["activities", "s-1", "--page-size", "10", "--page-token", "tok+1"], ("GET", "/v1alpha/sessions/s-1/activities?pageSize=10&pageToken=tok%2B1")),
            (["followup", "s-1", "--prompt", "continue"], ("POST", "/v1alpha/sessions/s-1:sendMessage", {"prompt": "continue"})),
            (["approve-plan", "s-1"], ("POST", "/v1alpha/sessions/s-1:approvePlan", {})),
            (["list", "--page-size", "5"], ("GET", "/v1alpha/sessions?pageSize=5")),
            (["sources"], ("GET", "/v1alpha/sources?pageSize=20")),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv), patch.object(self.jc, "request", return_value={"ok": True}) as req:
                rc, out = self.run_main(argv)
            self.assertEqual(rc, 0)
            self.assertEqual(req.call_args.args, expected)
            self.assertEqual(json.loads(out), {"ok": True})

    def test_invalid_session_ids_and_page_size_rejected(self) -> None:
        for bad in ("../evil", "s-1?x=1", "sessions/../x", ".."):
            with self.subTest(bad=bad), patch.object(
                self.jc, "request", side_effect=AssertionError("must not call API")
            ), self.assertRaises(SystemExit) as cm:
                _ = self.run_main(["status", bad])
            self.assertNotIn(cm.exception.code, (0, None))
        with patch.object(self.jc, "request", side_effect=AssertionError("must not call API")), \
                self.assertRaises(SystemExit) as cm:
            _ = self.run_main(["list", "--page-size", "101"])
        self.assertNotIn(cm.exception.code, (0, None))

    def test_missing_key_triggers_sudo_secretspec_reexec(self) -> None:
        with patch.dict(os.environ, {"PATH": "/usr/bin", "HTTPS_PROXY": "http://bad"}, clear=True), \
                patch("os.execvpe") as ex:
            ex.side_effect = RuntimeError("reexec-called")
            with self.assertRaisesRegex(RuntimeError, "reexec-called"):
                _ = self.jc.main(["sources"])
        cmd, argv_exec, env_exec = ex.call_args.args
        self.assertEqual(cmd, "sudo-secretspec")
        self.assertEqual(argv_exec[:5], ["sudo-secretspec", "run", "--reason", "jules cloud agents", "--"])
        self.assertNotIn("HTTPS_PROXY", env_exec)
        self.assertEqual(env_exec["JULES_CLOUD_NO_REEXEC"], "1")


if __name__ == "__main__":
    unittest.main()
