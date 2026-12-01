"""Call sites that ignored a nonzero exit and so gave a wrong answer (issue #1148 follow-up): each test fakes the failing command."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "bin"))

import gui_hog_freeze as gf  # noqa: E402
from test_ade_pr_open import BRANCH, FRAGMENT, commit_fragment, env  # noqa: E402,F401
from test_load_watch import load_module  # noqa: E402


def load(name, rel):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / rel))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


def done(argv, rc=0, out="", err=""):
    return subprocess.CompletedProcess(argv, rc, out, err)


def fail_git(mod, monkeypatch, subcommand):
    """Real git, except SUBCOMMAND exits 128 with no output and `ls-remote` finds no branch. Returns the gh calls."""
    real, gh_calls = mod.run, []

    def fake(argv, cwd, timeout=900, **kw):
        if argv[0] == mod.GH:
            gh_calls.append(argv)
            return done(argv, 1, "", "no gh in this test")
        if argv[0] == "git" and argv[3] == subcommand:
            return done(argv, 128, "", "fatal: boom")
        if argv[0] == "git" and argv[3] == "ls-remote":
            return done(argv)
        return real(argv, cwd, timeout, **kw)

    monkeypatch.setattr(mod, "run", fake)
    return gh_calls


def test_pr_open_creates_nothing_when_git_status_fails(env, monkeypatch, capsys):
    repo = env[0]
    commit_fragment(repo, "### Fixed\n\n- one (#PR)\n")
    mod = load("ade_pr_open_triage", "bin/ade-pr-open")
    gh_calls = fail_git(mod, monkeypatch, "status")
    monkeypatch.chdir(repo)
    assert mod.main(["--title", "T"]) == mod.EXIT_USAGE
    assert gh_calls == [] and "nothing was created" in capsys.readouterr().err


@pytest.mark.parametrize("subcommand,existing", [("status", False), ("status", True), ("rev-parse", True)])
def test_pr_open_follow_up_does_not_report_clean_when_git_fails(env, monkeypatch, capsys, subcommand, existing):
    repo = env[0]
    commit_fragment(repo, "### Fixed\n\n- already numbered (#7)\n")
    mod = load("ade_pr_open_triage", "bin/ade-pr-open")
    fail_git(mod, monkeypatch, subcommand)
    code = mod.follow_up(7, "PR #7", BRANCH, repo, repo / FRAGMENT, FRAGMENT, None, existing)
    out = capsys.readouterr()
    assert code == mod.EXIT_FOLLOWUP, out
    assert "nothing to commit" not in out.out and "exited 128" in out.err


def test_freeze_process_table_raises_when_ps_fails(monkeypatch):
    monkeypatch.setattr(gf.subprocess, "run", lambda argv, **kw: done(argv, 1))
    with pytest.raises(OSError, match="exit 1"):
        gf.Ops(my_uid=501).table()
    with pytest.raises(OSError):  # `thaw --stopped-apps` must not report that nothing is stopped
        gf.stopped_apps(gf.Ops(my_uid=501))


@pytest.fixture
def lw(tmp_path, monkeypatch):
    mod = load_module()
    monkeypatch.setattr(mod, "STATE_DIR", tmp_path)
    monkeypatch.setattr(mod, "GUARD", tmp_path / "guard.tsv")
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    return mod


@pytest.mark.parametrize("name", ["ps_table", "launchd_jobs"])
def test_a_failed_listing_is_unknown_not_empty(lw, monkeypatch, name):
    monkeypatch.setattr(lw.subprocess, "run", lambda argv, **kw: done(argv, 1))
    assert getattr(lw, name)() is None


@pytest.mark.parametrize("bad,rounds", [(set(), 0), ({"bootout"}, 0), ({"bootout"}, 4), ({"disable"}, 4)])
def test_guard_stop_reports_a_refused_launchctl(lw, monkeypatch, bad, rounds):
    pings, events = [], []
    monkeypatch.setattr(lw, "gping", lambda msg, dry: pings.append(msg))
    monkeypatch.setattr(lw, "gevent", lambda *a: events.append(a))
    monkeypatch.setattr(lw.subprocess, "run",
                        lambda argv, **kw: done(argv, 5 if argv[1] in bad else 0, b"", b"Input/output error"))
    t = 10000.0
    s = {"plist": "/x.plist", "rounds": [t - 100 * i for i in range(1, rounds + 1)]}
    lw.guard_stop("com.x.job", "hung", s, [], {}, t, False)
    assert s["state"] == ("permanent" if rounds else "cooldown")  # the state machine is unchanged
    msg = pings[0]
    assert msg.startswith("tried to stop" if bad else "stopped")
    for verb in bad:
        assert f"`launchctl {verb}` exited 5 (Input/output error)" in msg and verb in events[0][2]
    if rounds:
        assert ("NOT launchctl-disabled" in msg) == ("disable" in bad)


@pytest.mark.parametrize("bad,loaded,rc", [("enable", False, 1), ("bootstrap", False, 1), ("bootstrap", True, 0), (None, False, 0)])
def test_guard_reset_fails_when_the_job_was_not_brought_back(lw, tmp_path, monkeypatch, capsys, bad, loaded, rc):
    plist = tmp_path / "j.plist"
    plist.write_text("x")
    saved = []
    monkeypatch.setattr(lw.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(lw, "load_state", lambda: {"guard": {"com.x.job": {"state": "permanent", "plist": str(plist)}}})
    monkeypatch.setattr(lw, "save_state", saved.append)
    monkeypatch.setattr(lw, "launchd_jobs", lambda: {"com.x.job": (1, "0")} if loaded else {})
    monkeypatch.setattr(lw.subprocess, "run", lambda argv, **kw: done(argv, 5 if argv[1] == bad else 0, b"", b""))
    assert lw.cmd_guard(SimpleNamespace(op="reset", label="com.x.job")) == rc
    out = capsys.readouterr()
    assert bool(saved) == (rc == 0)
    assert ("guard state is kept" in out.err) == (rc == 1) and ("reset com.x.job\n" == out.out) == (rc == 0)


def test_dialogue_inventory_reports_a_failed_git_status(tmp_path, monkeypatch):
    mod = load("dialogue_triage", "skills/dialogue/scripts/dialogue.py")

    def fake(argv, **kw):
        if argv[1] == "rev-parse":
            return done(argv, 0, f"{tmp_path}\n")
        return done(argv, 128 if argv[1] == "status" else 0, "", "fatal: boom")

    monkeypatch.setattr(mod.subprocess, "run", fake)
    paths, problems = mod.git_changed(tmp_path, "abc123")
    assert paths == set() and len(problems) == 1
    assert "git status failed" in problems[0] and "fatal: boom" in problems[0]


@pytest.mark.parametrize("result,want", [
    (done([], 0, "1\t0\tcom.x.job\n"), True),
    (done([], 0, "1\t0\tcom.y\n"), False),
    (done([], 1), None),
    (subprocess.TimeoutExpired("launchctl", 15), None),
    (PermissionError("no"), None),
    (FileNotFoundError("launchctl"), False),
])
def test_chains_check_does_not_read_a_failed_launchctl_as_not_loaded(monkeypatch, result, want):
    mod = load("chains_check_triage", "skills/model-routing/scripts/chains-check.py")

    def fake(argv, **kw):
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(mod.subprocess, "run", fake)
    assert mod._launchd_loaded("com.x.job") is want
