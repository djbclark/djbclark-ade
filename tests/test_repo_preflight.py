"""bin/ade-repo-preflight + bin/ade_repo_preflight.py (Issue #1152): offline fixtures and an injected GitHub runner."""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import types
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
try:
    import ade_repo_preflight as pf
finally:
    sys.path.pop(0)

CLI = ROOT / "bin" / "ade-repo-preflight"
SHA = "0123456789abcdef0123456789abcdef01234567"


def load_cli() -> types.ModuleType:
    loader = SourceFileLoader("ade_repo_preflight_cli", str(CLI))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def tree(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def run(root: Path | None = None, github: str | None = None, **kw) -> dict:
    kw.setdefault("which", lambda name: None)
    return pf.run_preflight(root, github, **kw)


def found(document: dict, check: str) -> list[dict]:
    return [f for f in document["findings"] if f["check"] == check]


def workflow(tmp_path: Path, body: str, name: str = "ci.yml") -> dict:
    return run(tree(tmp_path, {f".github/workflows/{name}": body}))


# ---------------------------------------------------------------- workflows

CLEAN = f"""name: ci
on: [push]
permissions:
  contents: read
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@{SHA} # v7
      - uses: ./.github/actions/local
      - uses: docker://alpine@sha256:{"a" * 64}
      - env:
          TITLE: ${{{{ github.event.pull_request.title }}}}
        run: |
          # pip install in a comment
          echo "$TITLE" "${{{{ github.event_name }}}}" "${{{{ github.sha }}}}"
          pip install --require-hashes --no-deps \\
            -r requirements.txt
          apt-get install -y jq
"""


def test_a_hardened_workflow_has_no_workflow_findings(tmp_path: Path) -> None:
    document = workflow(tmp_path, CLEAN)
    assert [f for f in document["findings"] if f["path"] and "workflows" in f["path"]] == []


@pytest.mark.parametrize("top, severity", [("", "medium"), ("permissions: write-all\n", "high"),
                                           ('permissions: "write-all" # why\n', "high")])
def test_top_level_permissions_missing_or_write_all(tmp_path: Path, top: str, severity: str) -> None:
    body = top + "on: push\njobs:\n  a:\n    permissions:\n      contents: read\n    steps: []\n"
    assert [f["severity"] for f in found(workflow(tmp_path, body), "workflow-permissions")] == [severity]


def test_job_level_write_all_is_flagged(tmp_path: Path) -> None:
    body = "permissions: {}\njobs:\n  a:\n    permissions: write-all\n"
    assert [(f["severity"], f["line"]) for f in found(workflow(tmp_path, body), "workflow-permissions")] == [("high", 4)]


@pytest.mark.parametrize("ref, severity", [
    ("vendor/tool@v4", "medium"), ("vendor/tool@main", "high"), ("vendor/tool@0123abc", "medium"),
    ("actions/checkout@v4", "low"), ("other/repo/.github/workflows/x.yml@main", "high"),
    ("docker://alpine:3", "medium"),
])
def test_unpinned_actions_are_flagged(tmp_path: Path, ref: str, severity: str) -> None:
    for step in (f"      - uses: {ref}\n", f"      - name: x\n        uses: '{ref}' # c\n",
                 f"      - {{uses: {ref}}}\n"):
        body = "permissions: {}\njobs:\n  a:\n    steps:\n" + step
        assert [f["severity"] for f in found(workflow(tmp_path, body), "action-pin")] == [severity], step


def test_same_repository_reusable_refs_are_excluded(tmp_path: Path) -> None:
    root = tree(tmp_path, {".github/workflows/ci.yml":
                           "permissions: {}\njobs:\n  a:\n    uses: Me/Mine/.github/workflows/x.yml@main\n"})
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(root), "remote", "add", "origin", "git@github.com:me/mine.git"], check=True)
    assert found(run(root), "action-pin") == []


def test_uses_text_inside_a_run_block_is_not_an_action(tmp_path: Path) -> None:
    body = "permissions: {}\njobs:\n  a:\n    steps:\n      - run: |\n          uses: vendor/tool@v1\n"
    assert found(workflow(tmp_path, body), "action-pin") == []


@pytest.mark.parametrize("expression", [
    "inputs.name", "github.event.pull_request.title", "github.head_ref", "github.event.inputs.x",
    "toJSON(github.event)", "github['event'].issue.body", "format('{0}', inputs['x'])",
])
@pytest.mark.parametrize("shape", [
    "      - run: echo ${{{{ {} }}}}\n",
    "      - run: |\n          set -e\n\n          echo '${{{{ {} }}}}'\n",
    "      - name: x\n        run: >-\n          echo ${{{{ {} }}}}\n",
    "      - run: echo\n          ${{{{ {} }}}}\n",
])
def test_untrusted_interpolation_in_run_is_flagged(tmp_path: Path, expression: str, shape: str) -> None:
    body = "permissions: {}\njobs:\n  a:\n    steps:\n" + shape.format(expression)
    hits = found(workflow(tmp_path, body), "script-injection")
    assert [h["severity"] for h in hits] == ["high"]


def test_injection_line_number_points_at_the_expression(tmp_path: Path) -> None:
    body = "permissions: {}\njobs:\n  a:\n    steps:\n      - run: |\n          true\n          echo ${{ inputs.x }}\n"
    assert found(workflow(tmp_path, body), "script-injection")[0]["line"] == 7


def test_expressions_outside_run_are_allowed(tmp_path: Path) -> None:
    body = ("permissions: {}\njobs:\n  a:\n    if: ${{ inputs.go }}\n    steps:\n      - with:\n"
            "          ref: ${{ github.head_ref }}\n        uses: ./x\n      - run: echo ${{ matrix.inputs }}\n")
    assert found(workflow(tmp_path, body), "script-injection") == []


@pytest.mark.parametrize("command", [
    "pip install pytest", "pip3 install -U pip", "python -m pip install -r r.txt", "uv pip install build",
    "true && pip --no-cache-dir install x",
])
def test_unhashed_pip_install_is_flagged(tmp_path: Path, command: str) -> None:
    body = f"permissions: {{}}\njobs:\n  a:\n    steps:\n      - run: {command}\n"
    assert [f["severity"] for f in found(workflow(tmp_path, body), "pip-hashes")] == ["low"]
    assert [f["severity"] for f in found(workflow(tmp_path, body, "release.yml"), "pip-hashes")
            if f["path"].endswith("release.yml")] == ["medium"]


@pytest.mark.parametrize("runner, hits", [("ubuntu-24.04", 1), ("self-hosted", 0)])
def test_apt_pins_are_noted_only_on_hosted_runners(tmp_path: Path, runner: str, hits: int) -> None:
    body = (f"permissions: {{}}\njobs:\n  a:\n    runs-on: {runner}\n    steps:\n"
            "      - run: sudo apt-get install -y jq=1.6-2 curl\n")
    assert len(found(workflow(tmp_path, body), "apt-pin")) == hits


def test_a_symlink_out_of_the_checkout_is_never_read(tmp_path: Path) -> None:
    outside = tmp_path / "outside.yml"
    outside.write_text("jobs:\n  a:\n    steps:\n      - uses: secret/value@v1\n", encoding="utf-8")
    root = tmp_path / "repo"
    (root / ".github/workflows").mkdir(parents=True)
    (root / ".github/workflows/x.yml").symlink_to(outside)
    document = run(root)
    assert found(document, "workflows")[0]["severity"] == "unknown"
    assert "secret/value" not in json.dumps(document)


def test_release_doc_drift_offline(tmp_path: Path) -> None:
    document = run(tree(tmp_path, {
        ".github/workflows/release.yml": "on: push\npermissions: {}\n",
        "docs/release.md": "Run `gh workflow run release.yml`.\nThen gh workflow run gone.yml\n"
                           "gh workflow run other.yml -R a/b\n",
    }))
    assert [(f["line"], "trigger" in f["message"]) for f in found(document, "release-doc-drift")] == [(1, True), (2, False)]


# ---------------------------------------------------------------- zizmor

def test_zizmor_missing_is_unknown_not_a_pass(tmp_path: Path) -> None:
    root = tree(tmp_path, {".github/workflows/ci.yml": CLEAN})
    document = run(root, run_zizmor=True)
    assert [f["severity"] for f in found(document, "zizmor")] == ["unknown", "low"]
    assert document["facts"]["zizmor"] == {"available": False, "configured_in_ci": False, "ran": False}
    assert pf.exit_code(document) == 3


def test_zizmor_runs_offline_and_reports_findings(tmp_path: Path) -> None:
    root = tree(tmp_path, {".github/workflows/ci.yml": CLEAN + "      - run: zizmor .\n"})
    seen: list[list[str]] = []

    def fake(argv, **kw):
        seen.append(argv)
        return types.SimpleNamespace(stdout=json.dumps([
            {"ident": "template-injection", "desc": "bad\x1b[31m", "determinations": {"severity": "High"}},
            {"ident": "skipped", "desc": "x", "ignored": True},
        ]), returncode=14)

    document = run(root, run_zizmor=True, which=lambda name: "/bin/zizmor", runner=fake)
    assert seen == [["/bin/zizmor", "--offline", "--format", "json", str(root.resolve())]]
    assert [(f["severity"], "\x1b" in f["message"]) for f in found(document, "zizmor")] == [("high", False)]
    assert document["facts"]["zizmor"] == {"available": True, "configured_in_ci": True, "ran": True}


@pytest.mark.parametrize("code", [1, 2, 3, -9])
def test_zizmor_failed_audit_is_unknown_even_with_json_output(tmp_path: Path, code: int) -> None:
    root = tree(tmp_path, {".github/workflows/ci.yml": CLEAN + "      - run: zizmor .\n"})

    def fake(argv, **kw):
        return types.SimpleNamespace(stdout="[]", returncode=code)

    document = run(root, run_zizmor=True, which=lambda name: "/bin/zizmor", runner=fake)
    assert [f["severity"] for f in found(document, "zizmor")] == ["unknown"]
    assert document["facts"]["zizmor"]["ran"] is False
    assert pf.exit_code(document) == 3


# ---------------------------------------------------------------- GitHub

class FakeGh:
    """GET-only fake: `answers` maps a path after `repos/` to a document, an Exception, or "" (HTTP 204)."""

    def __init__(self, answers: dict) -> None:
        self.answers, self.calls = answers, []

    def __call__(self, *args: str) -> str:
        pf.rb.assert_read_only_gh_argv(args)
        assert len(args) == 2 and args[0] == "api" and args[1].startswith("repos/"), args
        self.calls.append(args[1])
        answer = self.answers.get(args[1][len("repos/"):], pf.rb.GhError("gh: Not Found (HTTP 404)"))
        if isinstance(answer, Exception):
            raise answer
        return answer if answer == "" else json.dumps(answer)


def content(text: str) -> dict:
    return {"type": "file", "encoding": "base64", "size": len(text),
            "content": base64.b64encode(text.encode()).decode()}


def world(**over) -> dict:
    answers = {
        "o/r": {"full_name": "o/r", "default_branch": "main", "fork": False, "private": False,
                "permissions": {"admin": True, "maintain": True, "push": True, "triage": True, "pull": True}},
        "o/r/private-vulnerability-reporting": {"enabled": True},
        "o/r/vulnerability-alerts": "",
        "o/r/rules/branches/main": [{"type": "pull_request", "parameters": {"required_approving_review_count": 1}}],
        "o/r/branches/main": {"protected": True},
        "o/r/environments?per_page=100": {"environments": []},
        "o/r/releases?per_page=30": [{"tag_name": "v1", "draft": False, "immutable": True}],
        "o/r/git/ref/tags/v1": {"object": {"type": "tag", "sha": SHA}},
        f"o/r/git/tags/{SHA}": {"verification": {"verified": True, "reason": "valid"}},
    }
    answers.update(over)
    return answers


def test_a_well_governed_repo_is_quiet_and_every_call_is_a_read() -> None:
    gh = FakeGh(world())
    document = run(None, "o/r", gh=gh)
    assert document["summary"]["high"] == document["summary"]["medium"] == document["summary"]["unknown"] == 0
    assert document["facts"]["permissions"]["maintain"] is True
    assert document["facts"]["latest_release"]["tag_verified"] is True
    assert pf.exit_code(document) == 0 and "o/r/private-vulnerability-reporting" in " ".join(gh.calls)


def test_permissions_are_read_not_assumed() -> None:
    meta = {**world()["o/r"], "permissions": {"pull": True, "triage": False, "push": False}}
    document = run(None, "o/r", gh=FakeGh(world(**{"o/r": meta})), require_permission="push")
    assert document["facts"]["permissions"] == {
        "pull": True, "triage": False, "push": False, "maintain": False, "admin": False}
    assert [f["severity"] for f in found(document, "permissions")] == ["high", "info"]


def test_missing_permissions_object_is_unknown() -> None:
    meta = {k: v for k, v in world()["o/r"].items() if k != "permissions"}
    document = run(None, "o/r", gh=FakeGh(world(**{"o/r": meta})))
    assert found(document, "permissions")[0]["severity"] == "unknown"


def test_unreadable_repository_is_unknown_and_stops_github_checks() -> None:
    gh = FakeGh({})
    document = run(None, "o/r", gh=gh)
    assert [f["check"] for f in document["findings"]] == ["github"] and pf.exit_code(document) == 3
    assert gh.calls == ["repos/o/r"]


@pytest.mark.parametrize("admin, severity", [(True, "medium"), (False, "unknown")])
def test_dependabot_404_means_disabled_only_for_an_admin(admin: bool, severity: str) -> None:
    answers = world()
    del answers["o/r/vulnerability-alerts"]
    answers["o/r"] = {**answers["o/r"], "permissions": {"admin": admin, "push": True, "pull": True}}
    assert [f["severity"] for f in found(run(None, "o/r", gh=FakeGh(answers)), "dependabot")] == [severity]


def test_unprotected_default_branch_and_required_code_owners_without_the_file() -> None:
    bare = world(**{"o/r/rules/branches/main": [], "o/r/branches/main": {"protected": False}})
    assert found(run(None, "o/r", gh=FakeGh(bare)), "branch-protection")[0]["severity"] == "medium"
    owners = world(**{"o/r/rules/branches/main": [
        {"type": "pull_request", "parameters": {"require_code_owner_review": True}}]})
    assert found(run(None, "o/r", gh=FakeGh(owners)), "codeowners")[-1]["severity"] in ("medium", "low")
    assert "medium" in [f["severity"] for f in found(run(None, "o/r", gh=FakeGh(owners)), "codeowners")]


def test_classic_protection_review_rule_and_its_unreadable_form() -> None:
    base = {"o/r/rules/branches/main": []}
    denied = world(**base, **{"o/r/branches/main/protection": pf.rb.GhError("HTTP 403")})
    assert found(run(None, "o/r", gh=FakeGh(denied)), "review-rules")[0]["severity"] == "unknown"
    required = world(**base, **{"o/r/branches/main/protection": {
        "required_pull_request_reviews": {"required_approving_review_count": 2}}})
    assert found(run(None, "o/r", gh=FakeGh(required)), "review-rules") == []


@pytest.mark.parametrize("name, severity", [("release-signing", "high"), ("staging", "medium")])
def test_environment_secrets_without_required_reviewers(name: str, severity: str) -> None:
    envs = {"environments": [
        {"name": name, "protection_rules": []},
        {"name": "guarded", "protection_rules": [{"type": "required_reviewers", "reviewers": [{}]}]},
    ]}
    answers = world(**{"o/r/environments?per_page=100": envs,
                       f"o/r/environments/{name}/secrets": {"total_count": 2, "secrets": [{"name": "KEY_NAME_X"}]},
                       "o/r/environments/guarded/secrets": {"total_count": 1}})
    document = run(None, "o/r", gh=FakeGh(answers))
    assert [f["severity"] for f in found(document, "environments")] == [severity]
    assert "KEY_NAME_X" not in json.dumps(document)


def test_environment_names_are_url_encoded() -> None:
    gh = FakeGh(world(**{"o/r/environments?per_page=100": {"environments": [{"name": "../../x?y"}]}}))
    run(None, "o/r", gh=gh)
    assert "repos/o/r/environments/..%2F..%2Fx%3Fy/secrets" in gh.calls


@pytest.mark.parametrize("over", [
    {"o/r/git/ref/tags/v1": {"object": {"type": "commit", "sha": SHA}}},
    {f"o/r/git/tags/{SHA}": {"verification": {"verified": False, "reason": "unsigned"}}},
])
def test_unsigned_release_tags(over: dict) -> None:
    answers = world(**over, **{"o/r/releases?per_page=30": [{"tag_name": "v1", "immutable": False}]})
    document = run(None, "o/r", gh=FakeGh(answers))
    assert found(document, "signed-tags")[0]["severity"] == "medium"
    assert found(document, "releases")[0]["severity"] == "low"


@pytest.mark.parametrize("path, check", [
    ("o/r/private-vulnerability-reporting", "pvr"), ("o/r/environments?per_page=100", "environments"),
    ("o/r/releases?per_page=30", "releases"), ("o/r/rules/branches/main", "branch-protection"),
])
def test_api_failures_are_unknown_never_a_pass(path: str, check: str) -> None:
    document = run(None, "o/r", gh=FakeGh(world(**{path: pf.rb.GhError("HTTP 502")})))
    assert [f["severity"] for f in found(document, check)] == ["unknown"] and pf.exit_code(document) == 3


def github_files(files: dict[str, str]) -> dict:
    answers: dict = {}
    folders: dict[str, list] = {}
    for rel, text in files.items():
        answers[f"o/r/contents/{rel}"] = content(text)
        folder, _, name = rel.rpartition("/")
        folders.setdefault(folder, []).append({"type": "file", "name": name})
    answers.update({f"o/r/contents/{k}": v for k, v in folders.items() if k.startswith(".github")})
    return answers


def test_github_only_mode_reads_policy_and_workflows_and_flags_pvr_link() -> None:
    files = github_files({
        "SECURITY.md": "Report at https://github.com/o/r/security/advisories/new\n",
        ".github/ISSUE_TEMPLATE/config.yml": "url: ../../security/advisories/new\n",
        ".github/workflows/release.yml": "on: workflow_dispatch\njobs: {}\n",
    })
    answers = world(**files, **{
        "o/r/private-vulnerability-reporting": {"enabled": False},
        "o/r/actions/workflows/release.yml/runs?event=workflow_dispatch&status=success&per_page=1": {"total_count": 0},
    })
    document = run(None, "o/r", gh=FakeGh(answers))
    assert [(f["severity"], f["path"]) for f in found(document, "pvr-link")] == [
        ("high", ".github/ISSUE_TEMPLATE/config.yml"), ("high", "SECURITY.md")]
    assert found(document, "workflow-permissions") and found(document, "release-doc-drift")
    assert pf.exit_code(document) == 1


def test_enabled_pvr_link_is_fine_and_offline_link_is_only_info(tmp_path: Path) -> None:
    text = "https://github.com/o/r/security/advisories/new\n"
    assert found(run(None, "o/r", gh=FakeGh(world(**github_files({"SECURITY.md": text})))), "pvr-link") == []
    offline = run(tree(tmp_path, {"SECURITY.md": text}))
    assert [f["severity"] for f in found(offline, "pvr-link")] == ["info"]


def test_fork_with_the_upstream_policy_is_flagged(tmp_path: Path) -> None:
    policy = ("Mail security@upstream.example. Forks are not supported.\n"
              "https://github.com/up/r/security/advisories/new\n")
    meta = {**world()["o/r"], "fork": True, "parent": {"full_name": "up/r"}}
    answers = world(**{"o/r": meta, "up/r/contents/SECURITY.md": content(policy)})
    document = run(tree(tmp_path, {"SECURITY.md": policy}), "o/r", gh=FakeGh(answers))
    messages = " | ".join(f["message"] for f in found(document, "fork-security-policy"))
    assert "forks are excluded" in messages and "points to upstream" in messages and "copied unchanged" in messages
    assert found(document, "pvr-link")[0]["message"].endswith("another repository: up/r")


def test_offline_fork_detection_uses_the_upstream_remote(tmp_path: Path) -> None:
    root = tree(tmp_path, {"SECURITY.md": "Mail security@upstream.example\n"})
    for argv in (["init", "-q"], ["remote", "add", "origin", "https://github.com/me/r.git"],
                 ["remote", "add", "upstream", "https://github.com/up/r"]):
        subprocess.run(["git", "-C", str(root), *argv], check=True)
    document = run(root)
    assert document["facts"]["fork_of"] == "up/r"
    assert [f["severity"] for f in found(document, "fork-security-policy")] == ["low"]


# ---------------------------------------------------------------- ADB

@pytest.mark.parametrize("line", [
    "adb shell ls", "  adb -d install app.apk", "if adb wait-for-device; then :; fi", "x=$(adb get-state)",
    '"$ANDROID_HOME"/platform-tools/adb logcat', "@adb reverse tcp:1 tcp:1",
])
def test_bare_adb_device_commands_are_found(line: str) -> None:
    assert len(pf.scan_adb(line + "\n")) == 1


@pytest.mark.parametrize("line", [
    "adb -s X shell ls", 'adb -s "$serial" install a.apk', "adb -t 3 shell", "adb devices -l",
    "adb connect 100.1.2.3:5555", "adb kill-server", "# adb shell", "echo adb shell", "adb is disconnected",
    "ANDROID_SERIAL=x adb shell", "myadb shell",
])
def test_targeted_or_server_level_adb_is_fine(line: str) -> None:
    assert pf.scan_adb(line + "\n") == []


@pytest.mark.parametrize("setup", [
    "export ANDROID_SERIAL := env('ANDROID_SERIAL')", 'export ANDROID_SERIAL="$1"', ': "${ANDROID_SERIAL:?set it}"',
    'os.environ["ANDROID_SERIAL"] = serial', "  ANDROID_SERIAL: abc",
])
def test_a_file_that_resolves_android_serial_is_accepted(setup: str) -> None:
    assert pf.scan_adb(setup + "\nadb shell ls\n") == []


def test_adb_scan_covers_scripts_justfiles_and_python_argv_not_docs_or_tests(tmp_path: Path) -> None:
    document = run(tree(tmp_path, {
        "qa/Justfile": "t:\n    adb shell input tap 1 1\n",
        "bin/phone": "#!/bin/sh\nadb install x.apk\n",
        "tools/p.py": 'subprocess.run(["adb", "pull", "/x"])\nprint("then adb shell")\n',
        "docs/x.sh": "adb shell\n", "tests/t.sh": "adb shell\n", "notes.md": "adb shell\n",
    }))
    assert sorted(f["path"] for f in found(document, "adb-target")) == ["bin/phone", "qa/Justfile", "tools/p.py"]


ONE = "List of devices attached\nSER1\tdevice\n\n"
TWO = "List of devices attached\nSER1\tdevice\n100.64.0.2:5555\toffline\n"


@pytest.mark.parametrize("output, kw, expected", [
    (ONE, {}, ("SER1", "only device")),
    (TWO, {"explicit": "SER1"}, ("SER1", "--serial")),
    (TWO, {"env": {"ANDROID_SERIAL": "SER1"}}, ("SER1", "ANDROID_SERIAL")),
    (TWO, {"config_text": "# phone\nSER1\n"}, ("SER1", ".adb-serial")),
])
def test_adb_target_resolution(output: str, kw: dict, expected: tuple) -> None:
    assert pf.resolve_adb_serial(output, **kw) == expected


@pytest.mark.parametrize("output, kw", [
    (TWO, {}), ("List of devices attached\n", {}), ("x\toffline\n", {}), ("x\tunauthorized\n", {}),
    (TWO, {"explicit": "100.64.0.2:5555"}), (ONE, {"explicit": "OTHER"}), (ONE, {"env": {"ANDROID_SERIAL": "OTHER"}}),
    (ONE, {"explicit": "-s"}), (ONE, {"config_text": "SER1; rm -rf /\n"}),
])
def test_adb_target_refuses_rather_than_guesses(output: str, kw: dict) -> None:
    with pytest.raises(pf.AdbTargetError):
        pf.resolve_adb_serial(output, **kw)


# ---------------------------------------------------------------- CLI

def test_cli_exit_codes_and_json(tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    cli = load_cli()
    root = tree(tmp_path, {".github/workflows/ci.yml": "on: push\n"})
    assert cli.main(["--repo-dir", str(root), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["summary"]["medium"] == 1
    assert cli.main(["--repo-dir", str(root), "--fail-on", "high"]) == 0
    assert "[medium] workflow-permissions" in capsys.readouterr().out
    assert cli.main(["--github", "o/r"], gh_runner=FakeGh({})) == 3
    for argv in ([], ["--github", "bad"], ["--repo-dir", str(tmp_path / "no")], ["--serial", "x"],
                 ["--repo-dir", str(root), "--require-permission", "push"], ["--adb-target", "--github", "o/r"]):
        assert cli.main(argv) == 2, argv


def test_cli_executes_and_resolves_an_adb_target(tmp_path: Path) -> None:
    adb = tmp_path / "adb"
    adb.write_text("#!/bin/sh\n[ \"$*\" = devices ] || exit 9\nprintf 'SER1\\tdevice\\nSER2\\toffline\\n'\n",
                   encoding="utf-8")
    adb.chmod(0o755)
    tree(tmp_path, {".adb-serial": "SER1\n"})
    env = {k: v for k, v in os.environ.items() if k != "ANDROID_SERIAL"}
    assert os.access(CLI, os.X_OK)
    ok = subprocess.run([str(CLI), "--adb-target", "--adb", str(adb), "--repo-dir", str(tmp_path)],
                        capture_output=True, text=True, timeout=60, env=env)
    assert (ok.returncode, ok.stdout) == (0, "SER1\n"), ok.stderr
    refused = subprocess.run([str(CLI), "--adb-target", "--adb", str(adb)], capture_output=True, text=True,
                             timeout=60, env=env)
    assert refused.returncode == 1 and refused.stdout == "" and "2 devices listed" in refused.stderr


def test_1170_adb_empty_serial_unreadable_config_comments_and_workflows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#1170: fail closed on empty --serial and unreadable .adb-serial; strip comments, detect $ADB, scan workflows."""
    with pytest.raises(pf.AdbTargetError, match="empty"):
        pf.resolve_adb_serial(ONE, explicit="")

    # Unreadable .adb-serial (symlink escaping repo) refuses rather than falling back to the single device.
    adb = tmp_path / "adb"
    adb.write_text("#!/bin/sh\nprintf 'SER1\\tdevice\\n'\n", encoding="utf-8")
    adb.chmod(0o755)
    outside = tmp_path / "outside-serial"
    outside.write_text("SER1\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".adb-serial").symlink_to(outside)
    env = {k: v for k, v in os.environ.items() if k != "ANDROID_SERIAL"}
    r = subprocess.run([str(CLI), "--adb-target", "--adb", str(adb), "--repo-dir", str(repo)],
                       capture_output=True, text=True, timeout=60, env=env)
    assert r.returncode == 1 and ".adb-serial" in r.stderr

    # Commented ANDROID_SERIAL= must NOT suppress bare adb detection; $ADB / "${ADB}" must be caught.
    sh_text = "# ANDROID_SERIAL=123\n$ADB shell id\n\"${ADB}\" install app.apk\n"
    hits = pf.scan_adb(sh_text, python=False)
    assert hits == [(2, "shell"), (3, "install")]

    # Bare adb inside workflow YAML run: step is caught.
    wf_root = tree(tmp_path / "wf", {
        ".github/workflows/qa.yml": "permissions: read-all\non: push\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: |\n          adb shell getprop\n",
    })
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    doc = pf.run_preflight(wf_root)
    assert any(f["check"] == "adb-target" and ".github/workflows/qa.yml" in (f["path"] or "") for f in doc["findings"])


def test_1170_workflow_parser_release_re_dispatch_and_unexpected_exit3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#1170: word-boundary RELEASE_RE, safe event fields, flow-style run unknown, script: scan, on: dispatch, exit 3."""
    assert not pf.RELEASE_RE.search("design-distinct.yml")
    assert pf.RELEASE_RE.search("release-package.yml")
    assert pf.RELEASE_RE.search("release_package.yml")
    assert pf.RELEASE_RE.search("publish_release.yml")

    wf = (
        "permissions: read-all\n"
        "on:\n  pull_request:\n"
        "jobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - run: echo ${{ github.event.pull_request.number }}\n"
        "      - {run: 'echo flow'}\n"
        "      - uses: actions/github-script@0123456789abcdef0123456789abcdef01234567\n"
        "        with:\n"
        "          script: |\n"
        "            console.log(`${{ github.event.pull_request.title }}`)\n"
        "      - run: echo workflow_dispatch\n"
    )
    assert not pf._has_dispatch(wf)
    rep = pf.Report()
    pf.check_workflow(rep, ".github/workflows/test.yml", wf, own="o/r")
    assert any(f.check == "workflows" and f.severity == "unknown" for f in rep.findings)
    inj = [f for f in rep.findings if f.check == "script-injection"]
    assert len(inj) == 1 and "pull_request.title" in inj[0].message

    # repository_dispatch populates github.event.action with untrusted caller event_type: must remain flagged.
    wf_action = (
        "permissions: read-all\n"
        "on: repository_dispatch\n"
        "jobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n"
        "      - run: echo \"${{ github.event.action }}\"\n"
    )
    rep_action = pf.Report()
    pf.check_workflow(rep_action, ".github/workflows/disp.yml", wf_action, own="o/r")
    assert any(f.check == "script-injection" and "github.event.action" in f.message for f in rep_action.findings)

    # Job-scoped ANDROID_SERIAL in job B must NOT suppress bare adb in job A; top-level workflow env does.
    wf_mixed = (
        "on: push\n"
        "jobs:\n"
        "  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: adb shell id\n"
        "  b:\n    runs-on: ubuntu-latest\n    env:\n      ANDROID_SERIAL: device-b\n    steps:\n      - run: echo ok\n"
    )
    rep_mixed = pf.Report()
    pf.check_adb(rep_mixed, pf.LocalTree(tmp_path), [], workflows={".github/workflows/mixed.yml": wf_mixed})
    assert len([f for f in rep_mixed.findings if f.check == "adb-target"]) == 1

    wf_top_env = "on: push\nenv:\n  ANDROID_SERIAL: device-all\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: adb shell id\n"
    rep_top = pf.Report()
    pf.check_adb(rep_top, pf.LocalTree(tmp_path), [], workflows={".github/workflows/top.yml": wf_top_env})
    assert rep_top.findings == []

    # Top-level unexpected exception in CLI exits 3.
    cli = load_cli()
    monkeypatch.setattr(pf, "run_preflight", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert cli.main(["--repo-dir", str(tmp_path)]) == 3
    assert cli.main(["--serial", ""]) == 2
