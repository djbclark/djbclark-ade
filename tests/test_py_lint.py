"""bin/py-lint: file enumeration, argument pass-through, exit-code propagation, missing-ruff path. No network, no real ruff."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _git_env() -> dict[str, str]:
    """The environment without GIT_* variables (a hook or a wrapper may set GIT_DIR, GIT_CONFIG_*)."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def test_the_git_environment_has_no_git_variables(monkeypatch):
    monkeypatch.setenv("GIT_DIR", "/nonexistent")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    assert not [k for k in _git_env() if k.startswith("GIT_")]


def _load():
    loader = importlib.machinery.SourceFileLoader("py_lint_mod", str(ROOT / "bin" / "py-lint"))
    spec = importlib.util.spec_from_loader("py_lint_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    subprocess.run(["git", "init", "-q", str(r)], check=True, env=_git_env())
    (r / "bin").mkdir()
    (r / "a.py").write_text("x = 1\n")
    (r / "bin" / "tool").write_text("#!/usr/bin/env python3\nprint(1)\n")
    (r / "bin" / "tool2").write_text("#!/usr/local/bin/python3.12\nprint(1)\n")
    (r / "bin" / "shell").write_text("#!/usr/bin/env bash\necho python\n")
    (r / "bin" / "noshebang").write_text("print(1)\n")
    (r / "bin" / "data.txt").write_text("#!/usr/bin/env python3\n")
    (r / "bin" / "link.py").symlink_to("../a.py")
    (r / "bin" / "gone.py").write_text("y = 2\n")
    subprocess.run(["git", "-C", str(r), "add", "-A"], check=True, env=_git_env())
    (r / "bin" / "gone.py").unlink()  # tracked but missing from disk
    (r / "untracked.py").write_text("z = 3\n")  # never added
    return r


def _fake_ruff(tmp_path, monkeypatch, mod, rc):
    """A stand-in ruff executable, injected by absolute path through `mod.ruff_command` (PATH is never touched)."""
    d = tmp_path / "fakebin"
    d.mkdir()
    out = tmp_path / "ruff-argv.txt"
    exe = d / "ruff"
    exe.write_text('#!/bin/sh\nprintf "%s\\n" "$PWD" "$@" > "$FAKE_OUT"\nexit "$FAKE_RC"\n')
    exe.chmod(0o755)
    monkeypatch.setattr(mod, "ruff_command", lambda: [str(exe)])
    monkeypatch.setenv("FAKE_OUT", str(out))
    monkeypatch.setenv("FAKE_RC", str(rc))
    return out


def test_enumeration_keeps_python_and_shebang_scripts_only(repo):
    mod = _load()
    assert mod.tracked_python_files(repo) == ["a.py", "bin/tool", "bin/tool2"]


def test_list_prints_files_and_runs_nothing(repo, monkeypatch, capsys, tmp_path):
    mod = _load()
    monkeypatch.setattr(mod, "ROOT", repo)
    out = _fake_ruff(tmp_path, monkeypatch, mod, 7)
    assert mod.main(["--list"]) == 0
    assert capsys.readouterr().out.split() == ["a.py", "bin/tool", "bin/tool2"]
    assert not out.exists()


def test_args_pass_through_before_files_and_run_from_repo_root(repo, monkeypatch, tmp_path):
    mod = _load()
    monkeypatch.setattr(mod, "ROOT", repo)
    monkeypatch.chdir(tmp_path)
    out = _fake_ruff(tmp_path, monkeypatch, mod, 0)
    assert mod.main(["--fix", "--select", "F401"]) == 0
    lines = out.read_text().splitlines()
    assert Path(lines[0]).resolve() == repo.resolve()
    assert lines[1:] == ["check", "--config", str(repo / "ruff.toml"), "--fix", "--select", "F401", "--", "a.py", "bin/tool", "bin/tool2"]


def test_a_file_named_like_an_argument_file_is_passed_as_a_path(repo, monkeypatch, tmp_path):
    (repo / "@x.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(repo), "add", "--", "@x.py"], check=True, env=_git_env())
    mod = _load()
    monkeypatch.setattr(mod, "ROOT", repo)
    monkeypatch.chdir(tmp_path)
    out = _fake_ruff(tmp_path, monkeypatch, mod, 0)
    assert mod.main([]) == 0
    lines = out.read_text().splitlines()
    assert lines[lines.index("--") + 1:] == ["./@x.py", "a.py", "bin/tool", "bin/tool2"]


def test_a_human_supplied_config_file_replaces_the_pinned_one(repo, monkeypatch, tmp_path):
    mod = _load()
    monkeypatch.setattr(mod, "ROOT", repo)
    monkeypatch.chdir(tmp_path)
    out = _fake_ruff(tmp_path, monkeypatch, mod, 0)
    other = tmp_path / "other.toml"
    other.write_text("")
    assert mod.main(["--config", str(other), "--select", "F401"]) == 0
    lines = out.read_text().splitlines()
    assert lines[1:] == ["check", "--config", str(other), "--select", "F401", "--", "a.py", "bin/tool", "bin/tool2"]
    (repo / "rel.toml").write_text("")  # relative to the repo root, where ruff runs
    assert mod.main(["--config=rel.toml"]) == 0
    assert str(repo / "ruff.toml") not in out.read_text()


@pytest.mark.parametrize("override", [["--config", "line-length = 100"], ["--config=lint.select=['E9']"]])
def test_an_inline_config_override_keeps_the_pin(repo, monkeypatch, tmp_path, override):
    mod = _load()
    monkeypatch.setattr(mod, "ROOT", repo)
    monkeypatch.chdir(tmp_path)
    out = _fake_ruff(tmp_path, monkeypatch, mod, 0)
    assert mod.main(override) == 0
    lines = out.read_text().splitlines()
    assert lines[1:] == ["check", "--config", str(repo / "ruff.toml"), *override, "--", "a.py", "bin/tool", "bin/tool2"]


def test_the_tests_ignore_covers_nested_test_directories():
    tomllib = pytest.importorskip("tomllib")
    ignores = tomllib.loads((ROOT / "ruff.toml").read_text())["lint"]["per-file-ignores"]
    assert ignores["**/" "tests/**"] == ["F811", "PLW1510"]


@pytest.mark.parametrize("rc", [0, 1, 2])
def test_exit_code_is_ruffs_own(repo, monkeypatch, tmp_path, rc):
    mod = _load()
    monkeypatch.setattr(mod, "ROOT", repo)
    monkeypatch.chdir(tmp_path)
    _fake_ruff(tmp_path, monkeypatch, mod, rc)
    assert mod.main([]) == rc


def test_it_leaves_no_bytecode_in_the_checkout(tmp_path):
    home = tmp_path / "copy"
    shutil.copytree(ROOT / "lib" / "ade_lint", home / "lib" / "ade_lint", ignore=shutil.ignore_patterns("__pycache__"))
    (home / "bin").mkdir()
    shutil.copy(ROOT / "bin" / "py-lint", home / "bin" / "py-lint")
    subprocess.run(["git", "init", "-q", str(home)], check=True, env=_git_env())
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX")}
    p = subprocess.run([sys.executable, str(home / "bin" / "py-lint"), "--list"], env=env, capture_output=True,
                       text=True, check=False)
    assert p.returncode == 0, p.stderr
    assert not list(home.rglob("__pycache__"))


def test_falls_back_to_uvx_ruff(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/x/uvx" if name == "uvx" else None)
    assert mod.ruff_command() == ["uvx", "ruff"]


def test_prefers_ruff_when_found(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod.shutil, "which", lambda name: f"/x/{name}")
    assert mod.ruff_command() == ["ruff"]


def test_missing_ruff_and_uvx_exits_3_with_message(repo, monkeypatch, capsys):
    mod = _load()
    monkeypatch.setattr(mod, "ROOT", repo)
    monkeypatch.setattr(mod.shutil, "which", lambda name: None)
    assert mod.main([]) == 3
    assert "neither `ruff` nor `uvx`" in capsys.readouterr().err


def test_ruff_toml_selects_the_gate_rules():
    tomllib = pytest.importorskip("tomllib")
    cfg = tomllib.loads((ROOT / "ruff.toml").read_text())
    assert cfg["lint"]["select"] == ["E9", "F", "B", "PLE", "PLW1510", "BLE001"]
    assert "ignore" not in cfg["lint"]  # fix a finding or suppress it in place with a reason; never widen the config
    assert "format" not in cfg
