"""bin/instruction-lint (issue 284, 2026-11-04): fixtures under tmp_path, no network."""
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "bin" / "instruction-lint"

GRAFT = "<!-- graft:start -->\n## Graft block\n%s\n<!-- graft:end -->\n"
LONG = ("This paragraph is deliberately long enough to pass the eighty character floor "
        "of the duplicate check, so it counts.")


def run(*args, cwd=None):
    r = subprocess.run([sys.executable, str(TOOL), *map(str, args)], capture_output=True,
                       text=True, cwd=cwd)
    return r.returncode, r.stdout, r.stderr


def lint(root, *args):
    rc, out, err = run("--root", root, "--json", *args)
    assert err == "" or rc == 2
    return rc, (json.loads(out) if out.strip() else None)


def checks(data, check=None):
    return [f for f in data["findings"] if check is None or f["check"] == check]


def write(root, rel, text):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_clean_tree_exit_0(tmp_path):
    write(tmp_path, "AGENTS.md", "# Title\n\nShort prose.\n")
    rc, d = lint(tmp_path)
    assert rc == 0 and d["findings"] == [] and d["files"] == ["AGENTS.md"]
    assert d["summary"] == {"error": 0, "warn": 0} and d["tool"] == "instruction-lint"


def test_tree_check_is_an_error(tmp_path):
    write(tmp_path, "AGENTS.md", "x\n\n```\nsrc/\n├── a.py\n└── b.py\n```\n")
    rc, d = lint(tmp_path)
    assert rc == 1
    (f,) = checks(d, "tree")
    assert f["severity"] == "error" and f["line"] == 5 and f["path"] == "AGENTS.md"


def test_tree_needs_two_lines_and_ignores_table_separators(tmp_path):
    write(tmp_path, "AGENTS.md",
          "one\n├── only\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n| c | d |\n|---|---|\n")
    rc, d = lint(tmp_path)
    assert rc == 0 and checks(d, "tree") == []


def test_tree_ascii_forms(tmp_path):
    write(tmp_path, "AGENTS.md", "|-- a\n`-- b\n\n+-- c\n+-- d\n")
    rc, d = lint(tmp_path)
    assert rc == 1 and len(checks(d, "tree")) == 2


def test_duplicate_across_distinct_files(tmp_path):
    write(tmp_path, "AGENTS.md", "Intro\n\n%s\n" % LONG)
    write(tmp_path, "GEMINI.md", "Other\n\n%s\n" % LONG.upper().replace("  ", " "))
    rc, d = lint(tmp_path)
    assert rc == 1
    (f,) = checks(d, "duplicate")
    assert f["path"] == "AGENTS.md" and "GEMINI.md" in f["detail"] and f["severity"] == "error"


def test_duplicate_whitespace_normalised_and_short_ignored(tmp_path):
    write(tmp_path, "AGENTS.md", "%s\n\nshort twin paragraph here\n" % LONG)
    write(tmp_path, "GEMINI.md", "%s\n\nshort twin paragraph here\n" % LONG.replace(" ", "   \n"))
    rc, d = lint(tmp_path)
    assert len(checks(d, "duplicate")) == 1  # the short paragraph is under 80 chars


def test_duplicate_within_one_file_is_not_flagged(tmp_path):
    write(tmp_path, "AGENTS.md", "%s\n\n%s\n" % (LONG, LONG))
    rc, d = lint(tmp_path)
    assert rc == 0 and checks(d, "duplicate") == []


def test_graft_blocks_are_not_duplicates_and_not_scanned(tmp_path):
    block = GRAFT % (LONG + "\nherdr is mentioned here")
    write(tmp_path, "AGENTS.md", "Intro\n\n" + block)
    write(tmp_path, "GEMINI.md", block)
    skills = tmp_path / "skills" / "graft"
    write(skills, "SKILL.md", "---\nname: graft\n---\n")
    rc, d = lint(tmp_path)
    assert rc == 0 and d["findings"] == []  # no duplicate, no herdr, no heading-skill


def test_symlink_is_read_once(tmp_path):
    write(tmp_path, "AGENTS.md", "%s\n" % LONG)
    os.symlink("AGENTS.md", tmp_path / "CLAUDE.md")
    rc, d = lint(tmp_path)
    assert rc == 0 and d["files"] == ["AGENTS.md"]
    assert d["skipped"] == ["CLAUDE.md: same file as AGENTS.md"]


def test_cursor_rules_are_default_files(tmp_path):
    write(tmp_path, ".cursor/rules/a.mdc", "---\nalwaysApply: true\n---\nHello\n")
    rc, d = lint(tmp_path)
    assert d["files"] == [".cursor/rules/a.mdc"]


def test_retired_term_is_a_word_bounded_warning(tmp_path):
    write(tmp_path, "AGENTS.md",
          "Use Herdr here.\nOrchestration of orcas is fine.\nUse herdr4paseo and paseo4herdr.\n"
          "See skills/session-finder/relay.py and acp-run and cow pasture and tmux.\n")
    rc, d = lint(tmp_path)
    assert rc == 0
    got = {f["line"]: f["detail"] for f in checks(d, "retired-term")}
    assert set(got) == {1, 4}
    assert "herdr" in got[1]
    for t in ("relay.py", "acp-run", "cow pasture", "tmux"):
        assert t in got[4]
    assert all(f["severity"] == "warn" for f in checks(d, "retired-term"))
    assert all("D7 sweep term" in f["detail"] and "retired" not in f["detail"] for f in checks(d, "retired-term"))


def test_strict_makes_warnings_fail(tmp_path):
    write(tmp_path, "AGENTS.md", "mentions tmux\n")
    assert lint(tmp_path)[0] == 0
    assert lint(tmp_path, "--strict")[0] == 1


def test_heading_skill_warns(tmp_path):
    write(tmp_path / "skills" / "retro", "SKILL.md", "---\nname: retro-night\n---\nx\n")
    write(tmp_path / "skills", "notes.md", "not a skill dir")
    write(tmp_path, "AGENTS.md",
          "## Retro\n\n## retro night plan\n\n## Retrospective\n\n```\n## Retro\n```\n")
    rc, d = lint(tmp_path)
    assert rc == 0
    got = checks(d, "heading-skill")
    assert [f["line"] for f in got] == [1, 3] and got[0]["severity"] == "warn"


def test_skills_dir_option(tmp_path):
    other = tmp_path / "elsewhere"
    write(other / "foo", "SKILL.md", "---\nname: foo\n---\n")
    write(tmp_path, "AGENTS.md", "# Foo\n")
    assert checks(lint(tmp_path)[1], "heading-skill") == []
    assert len(checks(lint(tmp_path, "--skills-dir", other)[1], "heading-skill")) == 1


def test_explicit_files_replace_defaults(tmp_path):
    write(tmp_path, "AGENTS.md", "tmux\n")
    f = write(tmp_path, "other.md", "clean\n")
    rc, d = lint(tmp_path, f)
    assert d["files"] == ["other.md"] and d["findings"] == []


def test_tilde_file_args_expand(tmp_path, monkeypatch):
    """Quoted ~/AGENTS.md must expand (issue 284 D7: home instruction files)."""
    home = tmp_path / "home"
    write(home, "AGENTS.md", "Short home instructions.\n")
    monkeypatch.setenv("HOME", str(home))
    # --root is an unrelated scratch dir so the FILE path is the only hit.
    other = tmp_path / "other"
    other.mkdir()
    rc, d = lint(other, "~/AGENTS.md")
    assert rc == 0 and d["findings"] == []
    assert d["files"] == [str(home / "AGENTS.md")]


def test_home_root_discovers_agents_and_home_agents_mdc(tmp_path):
    """--root ~ (here a fixture home) picks up AGENTS.md and .cursor/rules/home-agents.mdc."""
    write(tmp_path, "AGENTS.md", "Home AGENTS body.\n")
    write(tmp_path, ".cursor/rules/home-agents.mdc",
          "---\nalwaysApply: true\n---\nHome cursor rule.\n")
    write(tmp_path, ".cursor/rules/other.mdc", "ignored sibling still listed\n")
    rc, d = lint(tmp_path)
    assert rc == 0 and d["findings"] == []
    assert d["files"] == [
        "AGENTS.md",
        ".cursor/rules/home-agents.mdc",
        ".cursor/rules/other.mdc",
    ]


def test_output_is_byte_stable(tmp_path):
    write(tmp_path, "AGENTS.md", "tmux\n\n|-- a\n|-- b\n\n%s\n" % LONG)
    write(tmp_path, "GEMINI.md", "%s\n" % LONG)
    a = run("--root", tmp_path, "--json")
    b = run("--root", tmp_path, "--json")
    assert a == b and "generated_at" not in a[1]


def test_keys_are_unique_stable_and_line_independent(tmp_path):
    write(tmp_path, "AGENTS.md", "tmux\ntmux\n")
    d1 = lint(tmp_path)[1]
    keys = [f["key"] for f in d1["findings"]]
    assert len(set(keys)) == 2 and all(len(k) == 12 for k in keys)
    write(tmp_path, "AGENTS.md", "\n\ntmux\ntmux\n")
    assert [f["key"] for f in lint(tmp_path)[1]["findings"]] == keys


def test_text_output_never_echoes_document_text(tmp_path):
    write(tmp_path, "AGENTS.md", "SECRETWORD tmux\n")
    rc, out, err = run("--root", tmp_path)
    assert rc == 0 and "SECRETWORD" not in out and "warning(s)" in out.splitlines()[0]


def test_exit_2_cases(tmp_path):
    assert run("--root", tmp_path / "nope")[0] == 2
    assert run("--root", tmp_path, tmp_path / "missing.md")[0] == 2
    assert run("--bogus")[0] == 2


def test_internal_error_prints_class_name_only(tmp_path, monkeypatch):
    write(tmp_path, "AGENTS.md", "SECRETWORD\n")
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("instruction_lint", str(TOOL))
    spec = importlib.util.spec_from_loader("instruction_lint", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)

    def boom(*a, **k):
        raise KeyError("SECRETWORD")
    monkeypatch.setattr(mod, "mask_graft", boom)
    import io
    err = io.StringIO()
    monkeypatch.setattr(sys, "stderr", err)
    assert mod.main(["--root", str(tmp_path)]) == 2
    assert err.getvalue().strip() == "instruction-lint: internal error: KeyError"


def test_real_repo_has_no_errors():
    rc, out, err = run("--root", REPO, "--json")
    d = json.loads(out)
    assert rc == 0 and d["summary"]["error"] == 0, out
    assert "AGENTS.md" in d["files"] and "CLAUDE.md" not in d["files"]


# --- #1086: calibrated unresolvable-reference scanner (--check-refs, --since) -----------------

def test_check_refs_classifies_all_six_categories_and_clean_run_is_empty(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "ops" / "site-private-djbclark" / "bin").mkdir(parents=True)
    (home / "ops" / "site-private-djbclark" / "bin" / "bgrun").write_text("#!/bin/sh\n")
    monkeypatch.setenv("HOME", str(home))

    repo = tmp_path / "repo"
    write(repo, "bin/real-tool", "#!/bin/sh\n")
    write(repo, "claude/hooks/real_gate.py", "# hook\n")
    write(repo, "docs/guide.md", "# Guide\n")
    write(repo, ".github/workflows/ci.yml", "name: ci\n")
    # Put a file with the same name in a fake sibling checkout to prove implicit host fallback is OFF.
    write(home, "src/djbclark-ade/bin/missing-script", "#!/bin/sh\n")
    write(
        repo,
        "AGENTS.md",
        "\n".join([
            "# Instructions",
            "Run `bin/real-tool`, `./bin/real-tool`, `.github/workflows/ci.yml`, `docs/guide.md:10-20`, `docs/`, and `claude/hooks/real_gate.py`.",
            "Old path `bin/old-relay.py` <!-- retired: 2026-11-14 -->.",
            "Historical `bin/deleted-tool` was deleted on 2026-11-14.",
            "Template `docs/<slug>.md` and proposed `config/future.toml`.",
            "Sibling `memory/feedback_foo.md` and `../other-repo/bin/x`.",
            "External `~/.codex/config.toml`, `/var/db/sudo-ask/grant`, `djbclark/djbclark-ade`, `claude/sonnet-5-5`, `codex/gpt-6-astra`, and `/goal`.",
            "Broken local `bin/missing-script`, `./bin/typo`, `.github/workflows/typo.yml`, `claude/hooks/typo_gate.py`, `bin/foo-deleted.sh`, and `~/ops/site-private-djbclark/bin/bg`.",
            "```bash",
            "bin/inside-fence-ignored",
            "```",
            "",
        ]),
    )

    rc, d = lint(repo, "--check-refs")
    assert rc == 0
    counts = d["refs"]["counts"]
    items = d["refs"]["items"]
    assert counts["resolved"] == 6  # bin/real-tool, ./bin/real-tool, .github/workflows/ci.yml, docs/guide.md, docs/, claude/hooks/real_gate.py
    assert counts["retired"] == 2  # old-relay.py, deleted-tool
    assert counts["placeholder"] == 2  # docs/<slug>.md, config/future.toml
    assert counts["sibling-repo"] == 2  # memory/feedback_foo.md, ../other-repo/bin/x
    assert counts["external"] == 2  # ~/.codex/config.toml, /var/db/sudo-ask/grant
    assert counts["unresolved"] == 6  # bin/missing-script, ./bin/typo, .github/workflows/typo.yml, claude/hooks/typo_gate.py, bin/foo-deleted.sh, ~/ops/.../bin/bg
    assert any(i["ref"] == "../other-repo/bin/x" and i["category"] == "sibling-repo" for i in items)
    assert not any(i["ref"] in ("claude/sonnet-5-5", "codex/gpt-6-astra") for i in items)

    unres = checks(d, "unresolved-ref")
    assert len(unres) == 6
    assert all(f["severity"] == "warn" for f in unres)
    for expected in (
        "bin/missing-script",
        "./bin/typo",
        ".github/workflows/typo.yml",
        "claude/hooks/typo_gate.py",
        "bin/foo-deleted.sh",
        "~/ops/site-private-djbclark/bin/bg",
    ):
        assert any(expected in f["detail"] for f in unres), expected

    # Opt-in --sibling-root resolves `bin/missing-script` as sibling-repo when explicitly passed.
    rc_sib, d_sib = lint(repo, "--check-refs", "--sibling-root", home / "src" / "djbclark-ade")
    assert rc_sib == 0 and d_sib["refs"]["counts"]["unresolved"] == 5

    # Multi-argument inline command spans scan every path token (no 4-token cutoff).
    write(repo, "AGENTS.md", "Run `python3 bin/real-tool bin/real-tool bin/real-tool bin/late-typo-1 bin/late-typo-2`.\n")
    rc_multi, d_multi = lint(repo, "--check-refs", "--strict")
    assert rc_multi == 1
    multi_details = [f["detail"] for f in checks(d_multi, "unresolved-ref")]
    assert any("bin/late-typo-1" in d_txt for d_txt in multi_details)
    assert any("bin/late-typo-2" in d_txt for d_txt in multi_details)

    # --strict turns unresolved-ref warnings into exit 1.
    rc_strict, _ = lint(repo, "--check-refs", "--strict")
    assert rc_strict == 1

    # Without --check-refs, existing schema has no `refs` key and zero unresolved-ref findings.
    rc_plain, d_plain = lint(repo)
    assert rc_plain == 0 and "refs" not in d_plain and checks(d_plain, "unresolved-ref") == []


def test_since_baseline_filters_findings_and_fails_closed_on_bad_ref(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    repo = tmp_path / "gitrepo"
    repo.mkdir()
    def git(*a):
        return subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *a],
            cwd=repo, capture_output=True, text=True, check=True,
        ).stdout.strip()

    git("init", "-q")
    write(repo, "bin/ok-tool", "#!/bin/sh\n")
    write(repo, "AGENTS.md", "Legacy broken `bin/legacy-missing`.\nValid `bin/ok-tool`.\n\n%s\n" % LONG)
    git("add", "AGENTS.md", "bin/ok-tool")
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD")

    # Configure a bogus diff.external AND make AGENTS.md stat-dirty + chmod-only; read-only git cat-file
    # must never invoke diff.external, never write `.git/index`, and treat mode-only changes as unchanged.
    git("config", "diff.external", "/usr/bin/false")
    index_path = repo / ".git" / "index"
    idx_before = (index_path.stat().st_ino, index_path.stat().st_mtime_ns, index_path.stat().st_size)
    os.chmod(repo / "AGENTS.md", 0o755)
    os.utime(repo / "AGENTS.md", None)

    # No content changes since base -> clean run is empty even with --strict, and `.git/index` is untouched.
    rc0, d0 = lint(repo, "--check-refs", "--strict", "--since", base)
    assert rc0 == 0 and d0["findings"] == []
    idx_after = (index_path.stat().st_ino, index_path.stat().st_mtime_ns, index_path.stat().st_size)
    assert idx_after == idx_before

    # Adding a new broken ref on line 6 (separated by a blank line so LONG stays its own paragraph) is caught
    # while line 1 legacy ref stays filtered out.
    write(repo, "AGENTS.md", "Legacy broken `bin/legacy-missing`.\nValid `bin/ok-tool`.\n\n%s\n\nNew broken `bin/new-typo`.\n" % LONG)
    rc1, d1 = lint(repo, "--check-refs", "--strict", "--since", base)
    assert rc1 == 1
    unres = checks(d1, "unresolved-ref")
    assert len(unres) == 1 and unres[0]["line"] == 6 and "bin/new-typo" in unres[0]["detail"]

    # Untracked file with a broken ref AND a cross-file duplicate of unchanged AGENTS.md are BOTH caught under --since!
    write(repo, "GEMINI.md", "Untracked broken `bin/untracked-typo`.\n\n%s\n" % LONG)
    rc2, d2 = lint(repo, "--check-refs", "--strict", "--since", base)
    assert rc2 == 1
    assert any("bin/untracked-typo" in f["detail"] for f in checks(d2, "unresolved-ref"))
    assert len(checks(d2, "duplicate")) == 1

    # Invalid --since ref fails closed with exit 2.
    rc_bad, _, err_bad = run("--root", repo, "--check-refs", "--since", "nonexistent-ref-xyz")
    assert rc_bad == 2 and "invalid --since git ref" in err_bad

    # Invalid --since ref and non-git root BOTH fail closed with exit 2 even when zero instruction files exist.
    empty_git = tmp_path / "empty_git"
    empty_git.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=empty_git, check=True)
    rc_empty_bad, _, err_empty_bad = run("--root", empty_git, "--check-refs", "--since", "nonexistent-ref-xyz")
    assert rc_empty_bad == 2 and "invalid --since git ref" in err_empty_bad
    non_git = tmp_path / "non_git"
    non_git.mkdir()
    rc_nongit, _, err_nongit = run("--root", non_git, "--check-refs", "--since", "HEAD")
    assert rc_nongit == 2 and "not a git repository" in err_nongit

    # Form-feed control character (`\x0c`) on line 1 must not shift line numbers and hide line 3 under `--since`.
    ff_repo = tmp_path / "ff_repo"
    ff_repo.mkdir()
    def git_ff(*a):
        return subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *a],
            cwd=ff_repo, capture_output=True, text=True, check=True,
        ).stdout.strip()
    git_ff("init", "-q")
    write(ff_repo, "bin/ok-tool", "#!/bin/sh\n")
    write(ff_repo, "AGENTS.md", "Header\x0cpart\nValid `bin/ok-tool`.\n")
    git_ff("add", "AGENTS.md", "bin/ok-tool")
    git_ff("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "base")
    ff_base = git_ff("rev-parse", "HEAD")
    write(ff_repo, "AGENTS.md", "Header\x0cpart\nValid `bin/ok-tool`.\nNew broken `bin/ff-typo`.\n")
    rc_ff, d_ff = lint(ff_repo, "--check-refs", "--strict", "--since", ff_base)
    assert rc_ff == 1
    ff_unres = checks(d_ff, "unresolved-ref")
    assert len(ff_unres) == 1 and ff_unres[0]["line"] == 3 and "bin/ff-typo" in ff_unres[0]["detail"]


def test_real_repo_check_refs_has_zero_unresolved(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    rc, out, err = run("--root", REPO, "--check-refs", "--json")
    assert rc == 0, err
    d = json.loads(out)
    assert d["refs"]["counts"]["unresolved"] == 0, [f for f in d["findings"] if f["check"] == "unresolved-ref"]
    assert d["refs"]["counts"]["retired-toolchain"] == 0, [f for f in d["findings"] if f["check"] == "retired-toolchain-ref"]
    # Verify the scanner reached the real merge instruction even as the doc index changes size.
    assert any(
        item["path"] == "AGENTS.md" and item["ref"] == "bin/ade-merge-ready" and item["category"] == "resolved"
        for item in d["refs"]["items"]
    )


# --- #1111: canonical toolchain retirements, cross-repo check-refs, --scan-dir, --refs-only ---

def test_list_retirements_json_text_and_validation(tmp_path):
    rc, out, err = run("--list-retirements", "--json")
    assert rc == 0, err
    data = json.loads(out)
    assert data["tool"] == "instruction-lint"
    assert data["mode"] == "retirements"
    assert data["schema_version"] == 1
    names = {e["name"] for e in data["retirements"]}
    for expected in ("acp-run", "acp-dispatch", "relay.py", "fleet.py", "web-get", "self-slash", "agy", "omp", "crush", "opencode"):
        assert expected in names
    assert data["count"] == len(data["retirements"])

    rc_txt, out_txt, err_txt = run("--list-retirements")
    assert rc_txt == 0 and err_txt == ""
    assert "acp-dispatch" in out_txt and "web-get" in out_txt

    # Bad flag combos and malformed/missing/duplicate catalogs fail closed with exit 2.
    assert run("--list-retirements", "--check-refs")[0] == 2
    assert run("--refs-only")[0] == 2
    assert run("--retirements-file", tmp_path / "x.toml")[0] == 2
    assert run("--list-retirements", "--retirements-file", tmp_path / "missing.toml")[0] == 2

    bad_toml = write(tmp_path, "bad.toml", "schema_version = [\n")
    assert run("--list-retirements", "--retirements-file", bad_toml)[0] == 2
    bad_ver = write(tmp_path, "bad_ver.toml", "schema_version = 99\nretirements = []\n")
    assert run("--list-retirements", "--retirements-file", bad_ver)[0] == 2
    dup_toml = write(
        tmp_path,
        "dup.toml",
        'schema_version = 1\n[[retirements]]\nname = "agy"\n[[retirements]]\nname = "AGY"\n',
    )
    assert run("--list-retirements", "--retirements-file", dup_toml)[0] == 2
    bool_ver = write(tmp_path, "bool_ver.toml", "schema_version = true\nretirements = []\n")
    assert run("--list-retirements", "--retirements-file", bool_ver)[0] == 2
    int_name = write(tmp_path, "int_name.toml", "schema_version = 1\n[[retirements]]\nname = 5\n")
    assert run("--list-retirements", "--retirements-file", int_name)[0] == 2
    slash_name = write(tmp_path, "slash_name.toml", 'schema_version = 1\n[[retirements]]\nname = "bin/agy"\n')
    assert run("--list-retirements", "--retirements-file", slash_name)[0] == 2
    bad_kind = write(tmp_path, "bad_kind.toml", 'schema_version = 1\n[[retirements]]\nname = "agy"\nkind = "bogus"\n')
    assert run("--list-retirements", "--retirements-file", bad_kind)[0] == 2


def test_check_refs_flags_retired_toolchain_across_consumer_repos_without_false_positives(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    consumer = tmp_path / "consumer-repo"
    write(consumer, "bin/crush", "#!/bin/sh\n")  # repo's own local file -> resolved, not retired!
    write(consumer, "docs/opencode-plugin-v2.md", "# Doc\n")
    write(
        consumer,
        "AGENTS.md",
        "\n".join([
            "# Consumer Instructions",
            # Unannotated retired toolchain refs (bare commands, home paths absent on CI, sibling paths, tools/<retired>/):
            "Run `acp-dispatch --kind code` or `web-get https://example.com` or `self-slash`.",
            "Call `~/src/djbclark-ade/bin/relay.py` and `djbclark-ade/bin/acp-run` and `tools/acp-run/README.md`.",
            "Try `agy`, `omp`, `crush`, `opencode`, and `fleet.py`.",
            # Properly annotated retired references -> classified as `retired`, zero warnings:
            "Old `acp-dispatch` <!-- retired: 2026-11-14 --> and `web-get` was retired 2026-11-06.",
            "Historical `~/src/djbclark-ade/bin/relay.py` was replaced by `paseo send --json`.",
            # Non-matching / active lookalikes & local files -> zero retired-toolchain warnings:
            "Use `paseo run --provider pi/opencode-go/deepseek-v4.1-flash`, `opencode-go`, `docs/opencode-plugin-v2.md`, `herdr4paseo`, `paseo4herdr`, and local `bin/crush`.",
            "Prose mentioning crush, opencode, or agy without backticks is not a code ref.",
            "```bash",
            "acp-dispatch --inside-fence-ignored",
            "```",
            "",
        ]),
    )

    rc, d = lint(consumer, "--check-refs", "--refs-only")
    assert rc == 0
    ret_findings = checks(d, "retired-toolchain-ref")
    unres_findings = checks(d, "unresolved-ref")
    assert unres_findings == []
    flagged_refs = [r["ref"] for r in d["refs"]["items"] if r["category"] == "retired-toolchain"]
    assert flagged_refs == [
        "acp-dispatch",
        "web-get",
        "self-slash",
        "~/src/djbclark-ade/bin/relay.py",
        "djbclark-ade/bin/acp-run",
        "tools/acp-run/README.md",
        "agy",
        "omp",
        "crush",
        "opencode",
        "fleet.py",
    ]
    assert len(ret_findings) == len(flagged_refs)
    assert d["refs"]["counts"]["retired-toolchain"] == len(flagged_refs)
    assert d["refs"]["counts"]["retired"] == 3  # annotated acp-dispatch, web-get, relay.py
    # Local `bin/crush` and `docs/opencode-plugin-v2.md` resolved cleanly.
    resolved_refs = {r["ref"] for r in d["refs"]["items"] if r["category"] == "resolved"}
    assert "bin/crush" in resolved_refs and "docs/opencode-plugin-v2.md" in resolved_refs

    # --strict turns retired-toolchain-ref into exit 1.
    rc_strict, _ = lint(consumer, "--check-refs", "--refs-only", "--strict")
    assert rc_strict == 1


def test_scan_dir_and_refs_only_for_spec_docs_and_symlink_escape(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    outside = write(tmp_path, "outside-secret.md", "Run `acp-run`.\n")
    repo = tmp_path / "repo"
    write(repo, "AGENTS.md", "Run `agy`.\n")
    write(repo, "skills/retro/SKILL.md", "---\nname: retro\n---\n")
    # Spec doc has a directory tree, a skill-matching heading, and a retired tool ref:
    write(
        repo,
        "docs/specs/plan.md",
        "# Retro\n\n```\nsrc/\n├── a.py\n└── b.py\n```\n\nRun `web-get` and `bin/missing.sh`.\n",
    )
    write(repo, "docs/specs/sub/clean.md", "Old `acp-run` was retired 2026-11-14.\n")
    write(repo, "docs/specs/.hidden/ignored.md", "Run `acp-dispatch`.\n")
    # Symlink escaping scan dir must be skipped fail-closed (never read).
    os.symlink(outside, repo / "docs" / "specs" / "escape.md")
    # Symlink to twin inside scan dir is deduplicated.
    os.symlink(repo / "docs" / "specs" / "sub" / "clean.md", repo / "docs" / "specs" / "twin.md")

    rc, d = lint(repo, "--check-refs", "--refs-only", "--scan-dir", "docs/specs")
    assert rc == 0
    assert d["files"] == ["docs/specs/plan.md", "docs/specs/sub/clean.md"]
    assert any("escape.md: symlink escapes scan dir" in s for s in d["skipped"])
    assert any("twin.md: same file as" in s for s in d["skipped"])
    # --refs-only skips tree, heading-skill, duplicate, and D7 retired-term.
    assert checks(d, "tree") == []
    assert checks(d, "heading-skill") == []
    assert checks(d, "retired-term") == []
    # Only the spec's retired-toolchain-ref and unresolved-ref are reported (AGENTS.md not scanned).
    assert len(checks(d, "retired-toolchain-ref")) == 1
    assert "web-get" in checks(d, "retired-toolchain-ref")[0]["detail"]
    assert len(checks(d, "unresolved-ref")) == 1
    assert "bin/missing.sh" in checks(d, "unresolved-ref")[0]["detail"]

    # Missing or non-dir --scan-dir fails closed with exit 2.
    assert run("--root", repo, "--check-refs", "--scan-dir", "docs/nope")[0] == 2
    assert run("--root", repo, "--check-refs", "--scan-dir", "AGENTS.md")[0] == 2


def test_r2_hardening_terminal_scrubbing_abs_local_file_and_scan_dir_fifo_with_file(tmp_path, monkeypatch):
    """F1/F3/F6 regressions from PR #1117 adversary review."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    repo = tmp_path / "repo"
    local_crush = write(repo, "bin/crush", "#!/bin/sh\n")
    # F3: absolute path to an existing file under --root resolves cleanly (not flagged as retired).
    abs_doc = write(repo, "docs/abs.md", f"Run `{local_crush}`.\n")
    rc_abs, d_abs = lint(repo, "--check-refs", "--refs-only", abs_doc)
    assert rc_abs == 0
    assert checks(d_abs, "retired-toolchain-ref") == []
    assert d_abs["refs"]["counts"]["resolved"] == 1

    # F1: control chars / ANSI escape sequences in --scan-dir filenames are scrubbed from stdout and stderr.
    evil_name = "evil\x1b[31mRED\x1b[0m.md"
    write(repo, f"scan/{evil_name}", "Run `acp-dispatch`.\n")
    outside = write(tmp_path, "outside.md", "secret\n")
    os.symlink(outside, repo / "scan" / "esc\x1b[32mLINK\x1b[0m.md")
    rc_txt, out_txt, err_txt = run("--root", repo, "--check-refs", "--refs-only", "--scan-dir", "scan")
    assert rc_txt == 0 and err_txt == ""
    assert "\x1b" not in out_txt
    assert "retired-toolchain-ref" in out_txt
    assert "symlink escapes scan dir" in out_txt

    # F1 stderr: --since out-of-repo error path also scrubs ESC.
    git_repo = tmp_path / "gitrepo"
    git_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=git_repo, check=True)
    write(git_repo, "README.md", "hi\n")
    subprocess.run(["git", "add", "README.md"], cwd=git_repo, check=True)
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init"],
        cwd=git_repo, check=True,
    )
    rc_err, _, err_since = run("--root", git_repo, "--check-refs", "--refs-only", "--since", "HEAD", "--scan-dir", str(repo / "scan"))
    assert rc_err == 2 and "\x1b" not in err_since

    # F6: unreadable FIFO in --scan-dir is skipped (not exit 2) even when an explicit FILE is also passed.
    fifo_dir = repo / "fifo_scan"
    fifo_dir.mkdir()
    os.mkfifo(fifo_dir / "pipe.md")
    rc_fifo, d_fifo = lint(repo, "--check-refs", "--refs-only", "--scan-dir", "fifo_scan", abs_doc)
    assert rc_fifo == 0
    assert any("pipe.md: not readable" in s for s in d_fifo["skipped"])


def test_false_positive_classes_migration_data_path_provider_and_doc_relative(tmp_path, monkeypatch):
    """Dann 11 triage of PR #1117 on techno-euphora: 4 false-positive classes must stay clean while real hits warn."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    repo = tmp_path / "consumer"
    write(repo, "tools/peer-comms/docs/DESIGN.md", "# Design\n")
    write(repo, "tools/peer-comms/bin/peer-link", "#!/bin/sh\n")
    write(repo, "tools/shared/guide.md", "# Shared\n")
    doc = write(
        repo,
        "tools/peer-comms/install/README.md",
        "\n".join([
            "# Install & Migration",
            # Class 1: migration / historical / pre-retirement dated records -> `retired` (0 warnings).
            "Migrating Grok Bot from `acp-run` to `peer-link`.",
            "This seat formerly ran `omp` and previously used `web-get`.",
            "On 2026-10-10 the experiment ran `acp-run` against a test model.",
            # Post-retirement date without historical wording STILL warns!
            "As of 2026-11-20 run `acp-run` for tasks.",
            # Class 2: XDG / home dotfile data dirs -> `external` (0 warnings); `~/.local/bin/<retired>` STILL warns!
            "Back up `~/.local/share/opencode` and `~/.config/opencode`, but not `~/.local/bin/acp-run`.",
            # Class 3: live Paseo provider context for `opencode` -> `external` (0 warnings); bare TUI STILL warns!
            "Paseo `paseo-set-model` refuses a cross-provider switch from `cline` to `opencode`.",
            "Launch the `opencode` TUI for coding.",
            # Class 4: doc-relative & enclosing-subproject paths inside --root -> `resolved` (0 warnings); escaping or stale STILL warns!
            "See `docs/DESIGN.md`, `bin/peer-link`, and `../../shared/guide.md`.",
            "Stale `docs/topology.md` and escaping `docs/../../../../../etc/hosts` do not resolve inside root.",
            "",
        ]),
    )

    rc, d = lint(repo, "--check-refs", "--refs-only", doc)
    assert rc == 0
    ret_f = checks(d, "retired-toolchain-ref")
    unres_f = checks(d, "unresolved-ref")
    # Post-retirement `acp-run` (line 5), `~/.local/bin/acp-run` (line 6), and bare TUI `opencode` (line 8) warn.
    assert [f["line"] for f in ret_f] == [5, 6, 8]
    # Genuinely missing `docs/topology.md` and out-of-root traversal `docs/../../../../../etc/hosts` (line 10) warn.
    assert len(unres_f) == 2 and all(f["line"] == 10 for f in unres_f)
    # Verify exact categories on the non-warning items.
    by_ref = {(r["line"], r["ref"]): r["category"] for r in d["refs"]["items"]}
    assert by_ref[(2, "acp-run")] == "retired"
    assert by_ref[(3, "omp")] == "retired"
    assert by_ref[(3, "web-get")] == "retired"
    assert by_ref[(4, "acp-run")] == "retired"
    assert by_ref[(6, "~/.local/share/opencode")] == "external"
    assert by_ref[(6, "~/.config/opencode")] == "external"
    assert by_ref[(6, "~/.local/bin/acp-run")] == "retired-toolchain"
    assert by_ref[(7, "opencode")] == "external"
    assert by_ref[(9, "docs/DESIGN.md")] == "resolved"
    assert by_ref[(9, "bin/peer-link")] == "resolved"
    assert by_ref[(9, "../../shared/guide.md")] == "resolved"


def test_pr1129_r2_adversary_regressions_and_containment_mutation_guards(tmp_path, monkeypatch):
    """PR #1129 Round-1 adversary findings F1-F5: no FN regressions and realpath containment is exercised."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    # Real existing file strictly OUTSIDE --root for F4 realpath containment mutation-killing checks.
    outside = tmp_path / "outside"
    write(outside, "secret.md", "# outside root\n")

    repo = tmp_path / "repo"
    write(repo, "docs/sub/local.md", "# ok\n")
    (repo / "docs" / "sub").mkdir(parents=True, exist_ok=True)
    os.symlink(outside, repo / "docs" / "sub" / "esc")

    doc = write(
        repo,
        "docs/sub/audit.md",
        "\n".join([
            "# Adversary F1-F5",
            # F1: non-XDG dotdirs, hooks, double-slash .local//bin, and bin/ inside XDG MUST STILL warn.
            "Hook `~/.claude/hooks/quota_nudge.py` and `~/.opencode/bin/opencode` and `~/.local//bin/acp-run`.",
            "Nested bin `~/.local/share/tool/bin/opencode` still warns while `~/.cache/opencode` is external.",
            # F2: present-tense imperatives with "is used to", "to migrate", "previously-unknown" MUST STILL warn.
            "The `acp-run` script is used to dispatch work.",
            "Run `acp-run` to migrate the queue.",
            "Previously-unknown issue: run `herdr` now.",
            # F3: mixed old+new dates, invalid calendar date 2026-00-00, and dated operator rulings MUST STILL warn.
            "Updated 2026-11-21 (from 2026-10-31): use `agy` for routing.",
            "Since 2026-00-00 run `acp-run`.",
            "(operator, 2026-10-24): run `acp-run` for every slice.",
            # F5: TUI/launch wording with `providers` on the same line MUST STILL warn.
            "Launch the `opencode` TUI; it supports many providers.",
            # F4: symlink escaping root and `../` escaping root via doc_dir to an EXISTING file MUST NOT resolve.
            "Escapes: `esc/secret.md` and `../../../outside/secret.md`.",
            "",
        ]),
    )

    rc, d = lint(repo, "--check-refs", "--refs-only", doc)
    assert rc == 0
    by_ref = {(r["line"], r["ref"]): r["category"] for r in d["refs"]["items"]}

    # F1 assertions
    assert by_ref[(2, "~/.claude/hooks/quota_nudge.py")] == "retired-toolchain"
    assert by_ref[(2, "~/.opencode/bin/opencode")] == "retired-toolchain"
    assert by_ref[(2, "~/.local//bin/acp-run")] == "retired-toolchain"
    assert by_ref[(3, "~/.local/share/tool/bin/opencode")] == "retired-toolchain"
    assert by_ref[(3, "~/.cache/opencode")] == "external"

    # F2 assertions
    assert by_ref[(4, "acp-run")] == "retired-toolchain"
    assert by_ref[(5, "acp-run")] == "retired-toolchain"
    assert by_ref[(6, "herdr")] == "retired-toolchain"

    # F3 assertions
    assert by_ref[(7, "agy")] == "retired-toolchain"
    assert by_ref[(8, "acp-run")] == "retired-toolchain"
    assert by_ref[(9, "acp-run")] == "retired-toolchain"

    # F5 assertion
    assert by_ref[(10, "opencode")] == "retired-toolchain"

    # F4 containment assertions: neither symlink escape nor doc-relative `../` escape may resolve!
    assert by_ref[(11, "esc/secret.md")] != "resolved"
    assert by_ref[(11, "../../../outside/secret.md")] != "resolved"


