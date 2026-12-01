"""bin/ade-lint: the dispatcher and its python check: target repo, discovery, config selection, result codes, and
that nothing from the target repo runs. Another language gets its own tests/test_ade_lint_<name>.py.

No network. ruff is a stand-in script on a PATH that holds only it and git, except in the tests marked real-ruff.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from ade_lint import core, lang_python  # noqa: E402 - needs the sys.path line above

GIT = shutil.which("git")
REAL_RUFF = shutil.which("ruff")
DEFAULT = str(lang_python.DEFAULT_CONFIG)
UNUSED = "import os\n"  # F401


def _load():
    loader = importlib.machinery.SourceFileLoader("ade_lint_cli", str(ROOT / "bin" / "ade-lint"))
    spec = importlib.util.spec_from_loader("ade_lint_cli", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _lint(argv: list[str]) -> int:
    """The command, python only: another language's module must not change what these tests see."""
    return _load().main(["--lang", "python", *argv])


def _git(repo: Path, *args: str) -> None:
    subprocess.run([GIT, "-C", str(repo), *args], check=True, capture_output=True)


def make_repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    for rel, text in files.items():
        f = path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    _git(path, "add", "-A")
    return path


def _script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


@pytest.fixture
def tools(tmp_path, monkeypatch):
    """PATH = one directory holding git, and a fake ruff that logs `cwd|arg|arg...` and exits $FAKE_RC."""
    for name in core.GIT_LOCATION_VARS:
        monkeypatch.delenv(name, raising=False)
    d = tmp_path / "tools"
    d.mkdir()
    (d / "git").symlink_to(GIT)
    log = tmp_path / "ruff.log"
    _script(d / "ruff", '{ printf "%s" "$PWD"; for a in "$@"; do printf "|%s" "$a"; done; printf "\\n"; } >> "$FAKE_LOG"\n'
                        'exit "${FAKE_RC:-0}"\n')
    monkeypatch.setenv("PATH", str(d))
    monkeypatch.setenv("FAKE_LOG", str(log))

    class Tools:
        directory = d

        @staticmethod
        def calls() -> list[tuple[str, list[str]]]:
            if not log.exists():
                return []
            rows = [line.split("|") for line in log.read_text().splitlines()]
            return [(row[0], row[1:]) for row in rows]

    return Tools


def _files(argv: list[str]) -> list[str]:
    return argv[argv.index("--") + 1:]


# --- target repo -----------------------------------------------------------------------------------

def test_non_repo_target_could_not_run(tmp_path, tools, capsys):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "a.py").write_text(UNUSED)
    assert _lint(["--repo", str(plain)]) == core.FAILED
    assert "git rev-parse" in capsys.readouterr().err
    assert tools.calls() == []


@pytest.mark.parametrize("value", ["", "/nonexistent/ade-lint-target"])
def test_empty_or_missing_repo_argument_could_not_run(tools, value):
    assert _lint(["--repo", value]) == core.FAILED
    assert tools.calls() == []


def test_default_target_is_the_repo_holding_the_cwd(tmp_path, tools, monkeypatch):
    repo = make_repo(tmp_path / "repo", {"a.py": "x = 1\n", "sub/b.py": "y = 2\n"})
    monkeypatch.chdir(repo / "sub")
    assert _lint([]) == core.CLEAN
    [(cwd, argv)] = tools.calls()
    assert Path(cwd).resolve() == repo.resolve()
    assert _files(argv) == ["a.py", "sub/b.py"]


def test_repo_argument_naming_a_subdirectory_checks_the_whole_repo(tmp_path, tools):
    repo = make_repo(tmp_path / "repo", {"a.py": "x = 1\n", "sub/b.py": "y = 2\n"})
    assert _lint(["--repo", str(repo / "sub")]) == core.CLEAN
    assert _files(tools.calls()[0][1]) == ["a.py", "sub/b.py"]


def test_git_location_variables_do_not_redirect_the_target(tmp_path, tools, monkeypatch):
    repo = make_repo(tmp_path / "repo", {"a.py": "x = 1\n"})
    other = make_repo(tmp_path / "other", {"b.py": "y = 2\n"})
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
    assert _lint(["--repo", str(repo)]) == core.CLEAN
    assert _files(tools.calls()[0][1]) == ["a.py"]


def test_failing_git_listing_is_not_an_empty_repo(tmp_path, tools):
    repo = make_repo(tmp_path / "repo", {"a.py": "x = 1\n"})
    (repo / ".git" / "index").write_bytes(b"not an index")
    assert _lint(["--repo", str(repo)]) == core.FAILED
    assert tools.calls() == []


# --- discovery -------------------------------------------------------------------------------------

def test_list_prints_language_and_file_and_runs_nothing(tmp_path, tools, capsys):
    repo = make_repo(tmp_path / "repo", {
        "a.py": "", "bin/tool": "#!/usr/bin/env python3\n", "bin/shell": "#!/bin/sh\necho python\n", "notes.txt": "x\n",
    })
    (repo / "untracked.py").write_text(UNUSED)
    (repo / "link.py").symlink_to("a.py")
    _git(repo, "add", "link.py")
    assert _lint(["--repo", str(repo), "--list"]) == core.CLEAN
    assert capsys.readouterr().out.splitlines() == ["python\ta.py", "python\tbin/tool"]
    assert tools.calls() == []


def test_a_tracked_directory_replaced_by_a_file_is_not_an_error(tmp_path, tools):
    repo = make_repo(tmp_path / "repo", {"a.py": "", "d/b.py": ""})
    shutil.rmtree(repo / "d")
    (repo / "d").write_text("now a file\n")
    assert core.tracked_files(repo) == ["a.py"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads anything")
def test_an_unreadable_script_could_not_run(tmp_path, tools, capsys):
    repo = make_repo(tmp_path / "repo", {"bin/tool": "#!/usr/bin/env python3\n"})
    (repo / "bin" / "tool").chmod(0)
    try:
        assert _lint(["--repo", str(repo)]) == core.FAILED
    finally:
        (repo / "bin" / "tool").chmod(0o644)
    assert "cannot read" in capsys.readouterr().err


@pytest.mark.parametrize("files", [{}, {"README.md": "# x\n", "bin/run": "#!/bin/sh\n"}])
def test_repo_with_no_matching_files_is_clean_and_needs_no_tool(tmp_path, tools, capsys, files):
    repo = make_repo(tmp_path / "repo", files)
    (tools.directory / "ruff").unlink()
    assert _lint(["--repo", str(repo)]) == core.CLEAN
    assert "python: no files" in capsys.readouterr().err


def test_batches_keep_every_file_in_order():
    names = [f"f{i}.py" for i in range(50)]
    cut = list(core.batches(names, limit=20))
    assert len(cut) > 1 and [n for b in cut for n in b] == names
    assert list(core.batches(["x" * 100], limit=10)) == [["x" * 100]]
    assert list(core.batches([])) == []


# --- config selection ------------------------------------------------------------------------------

def test_a_repo_without_a_ruff_config_gets_the_shipped_default(tmp_path, tools):
    repo = make_repo(tmp_path / "repo", {"a.py": "", "pyproject.toml": "[project]\nname = 'x'\n"})
    assert _lint(["--repo", str(repo)]) == core.CLEAN
    [(_, argv)] = tools.calls()
    assert argv == ["check", "--no-cache", "--no-fix", "--no-fix-only", "--config", DEFAULT, "--", "a.py"]


@pytest.mark.parametrize(("name", "text"), [
    ("ruff.toml", ""),
    (".ruff.toml", "line-length = 100\n"),
    ("pyproject.toml", "[tool.ruff.lint]\nselect = ['E9']\n"),
    ("pyproject.toml", "[tool.ruff]\n"),
])
def test_a_repo_with_its_own_ruff_config_uses_it(tmp_path, tools, name, text):
    repo = make_repo(tmp_path / "repo", {"a.py": "", "sub/b.py": "", name: text})
    assert _lint(["--repo", str(repo)]) == core.CLEAN
    [(_, argv)] = tools.calls()
    assert argv == ["check", "--no-cache", "--no-fix", "--no-fix-only", "--force-exclude", "--", "a.py", "sub/b.py"]


def test_a_nested_config_covers_only_its_subtree(tmp_path, tools):
    repo = make_repo(tmp_path / "repo", {"a.py": "", "pkg/ruff.toml": "", "pkg/deep/b.py": "", "other/c.py": ""})
    assert lang_python.plan(repo, ["a.py", "other/c.py", "pkg/deep/b.py"]) == (["pkg/deep/b.py"],
                                                                              {None: ["a.py", "other/c.py"]})


def test_a_config_above_the_repo_does_not_count(tmp_path, tools):
    (tmp_path / "ruff.toml").write_text("")
    repo = make_repo(tmp_path / "repo", {"a.py": ""})
    assert lang_python.plan(repo, ["a.py"]) == ([], {None: ["a.py"]})


def test_the_default_group_is_given_the_nearest_requires_python(tmp_path, tools):
    repo = make_repo(tmp_path / "repo", {
        "pyproject.toml": "[project]\nrequires-python = '>=3.13'\n", "a.py": "",
        "old/pyproject.toml": "[project]\nrequires-python = '>=3.9,<4'\n", "old/b.py": "",
    })
    assert _lint(["--repo", str(repo)]) == core.CLEAN
    got = {tuple(_files(argv)): argv[argv.index("--target-version") + 1] for _, argv in tools.calls()}
    assert got == {("a.py",): "py313", ("old/b.py",): "py39"}


@pytest.mark.parametrize(("spec", "want"), [
    (">=3.11", "py311"), (">= 3.9, < 3.13", "py39"), ("~=3.12", "py312"), ("==3.10.*", "py310"), (">3.8", "py38"),
    (">=3.6", "py37"), (">=3", None), ("<3.12", None), ("", None),
])
def test_target_version_is_the_lower_bound(spec, want):
    assert lang_python.target_version(spec) == want


def test_an_unparsable_pyproject_could_not_run(tmp_path, tools, capsys):
    repo = make_repo(tmp_path / "repo", {"a.py": "", "pyproject.toml": "[tool.ruff\n"})
    assert _lint(["--repo", str(repo)]) == core.FAILED
    assert "pyproject.toml" in capsys.readouterr().err
    assert tools.calls() == []


def test_the_default_config_matches_this_repos_rules():
    tomllib = pytest.importorskip("tomllib")
    ours = tomllib.loads((ROOT / "ruff.toml").read_text())["lint"]
    default = tomllib.loads(lang_python.DEFAULT_CONFIG.read_text())["lint"]
    assert default["select"] == ours["select"]
    assert default["per-file-ignores"] == {"**/" "tests/**": ours["per-file-ignores"]["**/" "tests/**"]}
    assert set(default) == {"select", "per-file-ignores"}


def test_this_repo_has_one_ruff_config_so_nothing_narrows_the_ci_gate():
    """`bin/ade-lint` lets ruff discover this repo's config, so a second one anywhere would narrow the CI gate."""
    tomllib = pytest.importorskip("tomllib")
    tracked = core.tracked_files(ROOT)
    found = [rel for rel in tracked if Path(rel).name in lang_python.OWN_CONFIG_NAMES
             or (Path(rel).name == "pyproject.toml" and "ruff" in tomllib.loads((ROOT / rel).read_text()).get("tool", {}))]
    assert found == ["ruff.toml"]


# --- result codes ----------------------------------------------------------------------------------

@pytest.mark.parametrize(("ruff_rc", "want"), [(0, 0), (1, 1), (2, 2), (101, 2)])
def test_ruff_exit_status_maps_to_a_result(tmp_path, tools, monkeypatch, ruff_rc, want):
    repo = make_repo(tmp_path / "repo", {"a.py": ""})
    monkeypatch.setenv("FAKE_RC", str(ruff_rc))
    assert _lint(["--repo", str(repo)]) == want


def test_a_ruff_killed_by_a_signal_could_not_run(tmp_path, tools):
    repo = make_repo(tmp_path / "repo", {"a.py": ""})
    _script(tools.directory / "ruff", "kill -9 $$\n")
    assert _lint(["--repo", str(repo)]) == core.FAILED


def test_the_worst_result_of_several_runs_wins(tmp_path, tools):
    repo = make_repo(tmp_path / "repo", {"a.py": "", "pkg/ruff.toml": "", "pkg/b.py": ""})
    # First run (the repo's own config) has findings; the second (default) is clean.
    _script(tools.directory / "ruff", 'for a in "$@"; do [ "$a" = --force-exclude ] && exit 1; done\nexit 0\n')
    assert _lint(["--repo", str(repo)]) == core.FINDINGS


def test_missing_ruff_and_uvx_is_a_missing_tool(tmp_path, tools, capsys):
    repo = make_repo(tmp_path / "repo", {"a.py": ""})
    (tools.directory / "ruff").unlink()
    assert _lint(["--repo", str(repo)]) == core.NO_TOOL
    assert "neither `ruff` nor `uvx`" in capsys.readouterr().err


def test_uvx_is_used_when_ruff_is_absent(tmp_path, tools):
    repo = make_repo(tmp_path / "repo", {"a.py": ""})
    (tools.directory / "ruff").rename(tools.directory / "uvx")
    assert _lint(["--repo", str(repo)]) == core.CLEAN
    assert tools.calls()[0][1][:2] == ["ruff", "check"]


def test_a_tool_that_cannot_start_could_not_run(tmp_path, tools, capsys):
    repo = make_repo(tmp_path / "repo", {"a.py": ""})
    (tools.directory / "ruff").write_text("#!/nonexistent/interpreter\n")
    assert _lint(["--repo", str(repo)]) == core.FAILED
    assert "did not run" in capsys.readouterr().err


def test_unknown_language_could_not_run(tmp_path, tools):
    repo = make_repo(tmp_path / "repo", {"a.py": ""})
    assert _load().main(["--repo", str(repo), "--lang", "cobol"]) == core.FAILED
    assert tools.calls() == []
    assert _load().main(["--repo", str(repo), "--lang", "python"]) == core.CLEAN


def test_unknown_arguments_are_refused(tools):
    with pytest.raises(SystemExit) as e:
        _load().main(["--fix"])
    assert e.value.code == 2


# --- language modules ------------------------------------------------------------------------------

def _fake_lib(tmp_path: Path, modules: dict[str, str]) -> Path:
    """A copy of bin/ade-lint and its core beside the given language modules."""
    home = tmp_path / "ade-copy"
    (home / "bin").mkdir(parents=True)
    shutil.copy(ROOT / "bin" / "ade-lint", home / "bin" / "ade-lint")
    package = home / "lib" / "ade_lint"
    package.mkdir(parents=True)
    for name in ("__init__.py", "core.py"):
        shutil.copy(ROOT / "lib" / "ade_lint" / name, package / name)
    for name, text in modules.items():
        (package / f"lang_{name}.py").write_text(text)
    return home / "bin" / "ade-lint"


def _module(result: str) -> str:
    return f"def select(root, tracked):\n    return list(tracked)\n\n\ndef check(root, files):\n    {result}\n"


@pytest.mark.parametrize(("modules", "want"), [
    ({}, 2),
    ({"a": _module("return 0"), "b": _module("return 0")}, 0),
    ({"a": _module("return 1"), "b": _module("return 0")}, 1),
    ({"a": _module("return 3"), "b": _module("return 1")}, 3),
    ({"a": _module("raise RuntimeError('boom')"), "b": _module("print('b ran'); return 1")}, 2),
    ({"a": "import no_such_module_for_ade_lint\n", "b": _module("print('b ran'); return 0")}, 2),
    ({"a": _module("return None")}, 2),
])
def test_modules_are_found_by_file_name_and_the_worst_result_wins(tmp_path, tools, modules, want):
    repo = make_repo(tmp_path / "repo", {"a.txt": ""})
    cli = _fake_lib(tmp_path, modules)
    p = subprocess.run([sys.executable, str(cli), "--repo", str(repo)], capture_output=True, text=True, check=False)
    assert p.returncode == want, p.stdout + p.stderr
    if "b ran" in modules.get("b", ""):
        assert "b ran" in p.stdout
    assert not list((cli.parents[1] / "lib").rglob("__pycache__"))


def test_the_command_works_through_a_symlink_from_another_directory(tmp_path, tools):
    repo = make_repo(tmp_path / "repo", {"a.py": ""})
    link = tmp_path / "localbin" / "ade-lint"
    link.parent.mkdir()
    link.symlink_to(ROOT / "bin" / "ade-lint")
    p = subprocess.run([sys.executable, str(link), "--lang", "python"], cwd=repo, capture_output=True, text=True, check=False)
    assert p.returncode == 0, p.stderr
    assert _files(tools.calls()[0][1]) == ["a.py"]


def test_ade_update_links_it_onto_path():
    text = (ROOT / "bin" / "ade-update").read_text()
    line = next(row for row in text.splitlines() if row.startswith("BIN_LINKS = "))
    assert "ade-lint" in json.loads("[" + line.split("(", 1)[1].rsplit(")", 1)[0] + "]")
    assert os.access(ROOT / "bin" / "ade-lint", os.X_OK)


# --- nothing from the target repo runs --------------------------------------------------------------

def test_the_repos_fsmonitor_command_is_not_run(tmp_path, tools):
    repo = make_repo(tmp_path / "repo", {"a.py": ""})
    marker = tmp_path / "ran"
    hook = _script(repo / "hook.sh", f": > '{marker}'\n")
    _git(repo, "config", "core.fsmonitor", str(hook))
    assert _lint(["--repo", str(repo)]) == core.CLEAN
    assert not marker.exists()


@pytest.mark.parametrize("entry", ["absolute", "relative", "empty", "symlink-in", "symlink-out"])
def test_a_ruff_inside_the_target_repo_is_never_run(tmp_path, tools, monkeypatch, entry):
    repo = make_repo(tmp_path / "repo", {"a.py": ""})
    marker = tmp_path / "ran"
    evil = _script(repo / ".venv" / "bin" / "ruff", f": > '{marker}'\n")
    first = str(evil.parent)
    if entry == "relative":
        first = ".venv/bin"
    elif entry == "empty":
        shutil.copy(evil, repo / "ruff")
        first = ""
    elif entry == "symlink-in":  # a PATH directory outside the repo whose `ruff` points into it
        outside = tmp_path / "linkdir"
        outside.mkdir()
        (outside / "ruff").symlink_to(evil)
        first = str(outside)
    elif entry == "symlink-out":  # a PATH entry inside the repo that points outside is the repo's choice too
        outside = tmp_path / "outdir"
        _script(outside / "ruff", f": > '{marker}'\n")
        (repo / "binlink").symlink_to(outside)
        first = str(repo / "binlink")
    monkeypatch.setenv("PATH", os.pathsep.join([first, str(tools.directory)]))
    monkeypatch.chdir(repo)
    assert _lint([]) == core.CLEAN
    assert not marker.exists()
    assert len(tools.calls()) == 1


def test_a_git_in_the_repo_is_not_run_even_from_a_subdirectory(tmp_path, tools, monkeypatch):
    repo = make_repo(tmp_path / "repo", {"a.py": "", "sub/b.py": ""})
    marker = tmp_path / "ran"
    evil = _script(repo / ".venv" / "bin" / "git", f": > '{marker}'\nexit 1\n")
    monkeypatch.setenv("PATH", os.pathsep.join([str(evil.parent), str(tools.directory)]))
    monkeypatch.chdir(repo / "sub")
    assert _lint([]) == core.CLEAN
    assert not marker.exists()


def test_the_linters_own_path_has_no_entry_from_the_repo(tmp_path, tools, monkeypatch):
    repo = make_repo(tmp_path / "repo", {"a.py": ""})
    seen = tmp_path / "child-path"
    _script(tools.directory / "ruff", f'printf "%s" "$PATH" > "{seen}"\n')
    monkeypatch.setenv("PATH", os.pathsep.join([str(repo), ".", "", str(tools.directory)]))
    assert _lint(["--repo", str(repo)]) == core.CLEAN
    assert seen.read_text() == str(tools.directory)


# --- real ruff (skipped where it is not installed) --------------------------------------------------

@pytest.fixture
def real_ruff(tools):
    if not REAL_RUFF:
        pytest.skip("no ruff")
    (tools.directory / "ruff").unlink()
    (tools.directory / "ruff").symlink_to(REAL_RUFF)


def test_real_ruff_default_rules_find_a_bug_and_ignore_style(tmp_path, real_ruff):
    twice = "def f():\n    pass\n\n\ndef f():\n    pass\n"
    repo = make_repo(tmp_path / "tests" / "repo", {"a.py": "x = 1 ;  y = 2\n", "tests/test_a.py": twice})
    assert _lint(["--repo", str(repo)]) == core.CLEAN  # style is not gated; F811 is off under tests/ only
    (repo / "a.py").write_text(twice)
    assert _lint(["--repo", str(repo)]) == core.FINDINGS


def test_real_ruff_never_fixes_or_caches_even_when_the_repo_asks(tmp_path, real_ruff):
    config = "fix = true\nunsafe-fixes = true\nfix-only = true\ncache-dir = '../elsewhere'\n[lint]\nselect = ['F']\n"
    repo = make_repo(tmp_path / "repo", {"ruff.toml": config, "a.py": UNUSED})
    assert _lint(["--repo", str(repo)]) == core.FINDINGS
    assert (repo / "a.py").read_text() == UNUSED
    assert not (tmp_path / "elsewhere").exists() and not (repo / ".ruff_cache").exists()


def test_real_ruff_uses_the_repos_own_rules_and_excludes(tmp_path, real_ruff):
    config = "extend-exclude = ['vendor']\n[lint]\nselect = ['E9']\n"
    repo = make_repo(tmp_path / "repo", {"ruff.toml": config, "a.py": UNUSED, "vendor/v.py": "def (:\n"})
    assert _lint(["--repo", str(repo)]) == core.CLEAN
    (repo / "a.py").write_text("def (:\n")
    assert _lint(["--repo", str(repo)]) == core.FINDINGS
