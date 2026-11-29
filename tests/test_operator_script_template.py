"""Offline unit tests for skills/operator-script/templates/operator_script.py."""
from __future__ import annotations

import importlib.util
import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
TEMPLATE = REPO / "skills" / "operator-script" / "templates" / "operator_script.py"
SKILL_MD = REPO / "skills" / "operator-script" / "SKILL.md"
VALID_UUID = "adc10229-a76a-457d-91e6-ad66a90e153f"


def _load_template():
    spec = importlib.util.spec_from_file_location("operator_script_template", TEMPLATE)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_fake_secretspec(tmp_path: Path, *, stdout_val: str = "", exit_code: int = 0) -> tuple[Path, Path, Path]:
    argv_log = tmp_path / "ss-argv.json"
    stdin_log = tmp_path / "ss-stdin.txt"
    val_file = tmp_path / "ss-out.txt"
    val_file.write_text(stdout_val, encoding="utf-8")
    exe = tmp_path / "fake-sudo-secretspec"
    exe.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        f"Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
        f"Path({str(stdin_log)!r}).write_text(sys.stdin.read(), encoding='utf-8')\n"
        f"sys.stdout.write(Path({str(val_file)!r}).read_text(encoding='utf-8'))\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    exe.chmod(0o700)
    return exe, argv_log, stdin_log


def _make_fake_paseo(tmp_path: Path, *, exit_code: int = 5) -> tuple[Path, Path]:
    argv_log = tmp_path / "paseo-argv.json"
    exe = tmp_path / "fake-paseo"
    exe.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        f"Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    exe.chmod(0o700)
    return exe, argv_log


def test_skill_and_template_exist():
    assert SKILL_MD.is_file()
    assert TEMPLATE.is_file()
    text = SKILL_MD.read_text(encoding="utf-8")
    assert "Measure, don't assume" in text
    assert "sudo-secretspec" in text


def test_validate_agent_id_accepts_canonical_uuid_and_rejects_bad_inputs():
    mod = _load_template()
    assert mod.validate_agent_id(VALID_UUID) == VALID_UUID
    for bad in ("", "not-a-uuid", f"-{VALID_UUID}", f" {VALID_UUID}", f"{VALID_UUID}\n", "1234"):
        with pytest.raises(mod.StepError) as exc_info:
            mod.validate_agent_id(bad)
        assert exc_info.value.code == mod.EXIT_USAGE


def test_ss_get_and_ss_set_enforce_stdin_only_and_never_leak_secret(tmp_path: Path, capsys):
    mod = _load_template()
    secret = "super-synthetic-secret-value-999"

    get_dir = tmp_path / "get"
    get_dir.mkdir()
    ss_get_exe, get_argv, _ = _make_fake_secretspec(get_dir, stdout_val=secret + "\n", exit_code=0)
    val = mod.ss_get("TEST_SYNTHETIC_SECRET", "unit test read", secretspec_bin=str(ss_get_exe))
    assert val == secret
    assert json.loads(get_argv.read_text(encoding="utf-8")) == ["get", "TEST_SYNTHETIC_SECRET", "--reason", "unit test read"]

    set_dir = tmp_path / "set"
    set_dir.mkdir()
    ss_set_exe, set_argv, set_stdin = _make_fake_secretspec(set_dir, exit_code=0)
    mod.ss_set("TEST_SYNTHETIC_SECRET", secret, "unit test write", secretspec_bin=str(ss_set_exe))
    argv_written = json.loads(set_argv.read_text(encoding="utf-8"))
    assert argv_written == ["set", "TEST_SYNTHETIC_SECRET", "--reason", "unit test write"]
    assert secret not in json.dumps(argv_written)
    assert set_stdin.read_text(encoding="utf-8") == secret
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err
    assert mod.sha8(secret) in captured.out

    # Dry-run ss_set does not invoke broker or print secret.
    dry_dir = tmp_path / "dry"
    dry_dir.mkdir()
    ss_dry_exe, dry_argv, _ = _make_fake_secretspec(dry_dir, exit_code=0)
    mod.ss_set("TEST_SYNTHETIC_SECRET", secret, "dry write", secretspec_bin=str(ss_dry_exe), dry_run=True)
    assert not dry_argv.exists()
    captured_dry = capsys.readouterr()
    assert secret not in captured_dry.out

    # Non-zero broker exit maps to deterministic EXIT_PREFLIGHT / EXIT_STORE.
    fail_dir = tmp_path / "fail"
    fail_dir.mkdir()
    ss_fail_exe, _, _ = _make_fake_secretspec(fail_dir, exit_code=1)
    with pytest.raises(mod.StepError) as exc_get:
        mod.ss_get("TEST_SYNTHETIC_SECRET", "fail read", secretspec_bin=str(ss_fail_exe))
    assert exc_get.value.code == mod.EXIT_PREFLIGHT
    with pytest.raises(mod.StepError) as exc_set:
        mod.ss_set("TEST_SYNTHETIC_SECRET", secret, "fail write", secretspec_bin=str(ss_fail_exe))
    assert exc_set.value.code == mod.EXIT_STORE


def test_ss_get_error_paths_detach_causes_and_preserve_whitespace(tmp_path: Path):
    mod = _load_template()

    # 1. Timeout with partial secret bytes on stdout must NOT attach TimeoutExpired as __cause__/__context__.
    secret_marker = "TOP_SECRET_TIMEOUT_TOKEN_XYZ"
    slow_exe = tmp_path / "slow-ss"
    slow_exe.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        f"sys.stdout.write({secret_marker!r})\n"
        "sys.stdout.flush()\n"
        "time.sleep(5)\n",
        encoding="utf-8",
    )
    slow_exe.chmod(0o700)
    with pytest.raises(mod.StepError) as exc_to:
        mod.ss_get("TEST_TIMEOUT_SECRET", "timeout test", secretspec_bin=str(slow_exe), timeout=1)
    assert exc_to.value.code == mod.EXIT_PREFLIGHT
    assert exc_to.value.__cause__ is None
    assert exc_to.value.__context__ is None
    assert secret_marker not in str(exc_to.value)

    # 2. Invalid UTF-8 bytes from broker must map to EXIT_PREFLIGHT with no chained UnicodeDecodeError.
    bad_utf8 = tmp_path / "bad-utf8-ss"
    bad_utf8.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "sys.stdout.buffer.write(b'\\xff\\xfeSECRET\\n')\n",
        encoding="utf-8",
    )
    bad_utf8.chmod(0o700)
    with pytest.raises(mod.StepError) as exc_dec:
        mod.ss_get("TEST_BAD_UTF8", "utf8 test", secretspec_bin=str(bad_utf8))
    assert exc_dec.value.code == mod.EXIT_PREFLIGHT
    assert exc_dec.value.__cause__ is None
    assert exc_dec.value.__context__ is None
    assert "SECRET" not in str(exc_dec.value)

    # 3. Single framing LF stripped, payload whitespace and trailing CR preserved on read; outer whitespace rejected on set.
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    ws_exe, _, _ = _make_fake_secretspec(ws_dir, stdout_val="  padded token  \n", exit_code=0)
    assert mod.ss_get("TEST_WS_SECRET", "ws read", secretspec_bin=str(ws_exe)) == "  padded token  "
    cr_exe = tmp_path / "cr-ss"
    cr_exe.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "sys.stdout.buffer.write(b'token\\r\\n')\n",
        encoding="utf-8",
    )
    cr_exe.chmod(0o700)
    assert mod.ss_get("TEST_CR_SECRET", "cr read", secretspec_bin=str(cr_exe)) == "token\r"
    for bad_val in (" leading", "trailing ", "has\x00nul"):
        with pytest.raises(mod.StepError) as exc_ws:
            mod.ss_set("TEST_WS_SECRET", bad_val, "ws write", secretspec_bin=str(ws_exe))
        assert exc_ws.value.code == mod.EXIT_USAGE


def test_atomic_write_private_sets_0600_maps_setup_errors_and_cleans_temp(tmp_path: Path):
    mod = _load_template()
    target = tmp_path / "priv" / "state.json"
    mod.atomic_write_private(target, '{"ok": true}\n')
    assert target.read_text(encoding="utf-8") == '{"ok": true}\n'
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    # Non-private mode rejected with EXIT_USAGE.
    with pytest.raises(mod.StepError) as exc_mode:
        mod.atomic_write_private(target, "{}", mode=0o644)
    assert exc_mode.value.code == mod.EXIT_USAGE

    # Setup failure (parent is a regular file, not a directory) maps to EXIT_STORE instead of uncaught OSError.
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file", encoding="utf-8")
    with pytest.raises(mod.StepError) as exc_mkdir:
        mod.atomic_write_private(blocker / "state.json", "{}")
    assert exc_mkdir.value.code == mod.EXIT_STORE

    # Invalid UTF-8 (lone surrogate) maps to EXIT_STORE in both dry-run and live paths without leaving temp files.
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    with pytest.raises(mod.StepError) as exc_dry_enc:
        mod.atomic_write_private(clean_dir / "state.json", "\ud800", dry_run=True)
    assert exc_dry_enc.value.code == mod.EXIT_STORE
    with pytest.raises(mod.StepError) as exc_enc:
        mod.atomic_write_private(clean_dir / "state.json", "\ud800")
    assert exc_enc.value.code == mod.EXIT_STORE
    assert list(clean_dir.iterdir()) == []

    # Replace failure (target is a directory) maps to EXIT_STORE and cleans up the staged temp file.
    dir_target = clean_dir / "existing-dir"
    dir_target.mkdir()
    with pytest.raises(mod.StepError) as exc_rep:
        mod.atomic_write_private(dir_target, "{}")
    assert exc_rep.value.code == mod.EXIT_STORE
    assert list(clean_dir.iterdir()) == [dir_target]


def test_cli_dry_run_and_live_notify_exit_codes(tmp_path: Path):
    paseo_exe, paseo_argv = _make_fake_paseo(tmp_path, exit_code=5)

    # --dry-run succeeds and does not invoke paseo binary.
    r_dry = subprocess.run(
        [sys.executable, str(TEMPLATE), "--dry-run", "--notify-agent", VALID_UUID, "--paseo-bin", str(paseo_exe)],
        capture_output=True, text=True, check=False,
    )
    assert r_dry.returncode == 0, r_dry.stderr
    assert "VERDICT:" in r_dry.stdout
    assert not paseo_argv.exists()

    # Live run invokes paseo send --json --no-wait -- <uuid> <msg> and treats exit 5 (queued) as success.
    r_live = subprocess.run(
        [sys.executable, str(TEMPLATE), "--notify-agent", VALID_UUID, "--paseo-bin", str(paseo_exe)],
        capture_output=True, text=True, check=False,
    )
    assert r_live.returncode == 0, r_live.stderr
    sent_argv = json.loads(paseo_argv.read_text(encoding="utf-8"))
    assert sent_argv[:5] == ["send", "--json", "--no-wait", "--", VALID_UUID]
    assert "operator-script-template: ok" in sent_argv[5]

    # Invalid --notify-agent fails with deterministic EXIT_USAGE (2).
    r_bad = subprocess.run(
        [sys.executable, str(TEMPLATE), "--notify-agent", "--evil"],
        capture_output=True, text=True, check=False,
    )
    assert r_bad.returncode == 2


def test_ss_assert_declared_uses_exact_set_membership_and_fails_closed(tmp_path: Path, monkeypatch):
    mod = _load_template()
    sample_toml = (
        '[project]\n'
        'name = "demo"\n'
        'MY_NAME = "project-key-must-not-match"\n'
        '\n'
        '[profiles.default]\n'
        'MY_NAME_SUFFIX = { description = "near match", required = false }\n'
        'EXACT_TARGET = { description = "real target", required = false } # comment with """\n'
        '"QUOTED_TARGET" = { description = "quoted key", required = false }\n'
        'DOTTED_TARGET.description = "dotted key"\n'
        '\n'
        '[[other]]\n'
        'ARRAY_TABLE_KEY = { description = "must not leak into default" }\n'
        '\n'
        '[profiles.default.SUBTABLE_TARGET]\n'
        'description = """\n'
        'SPOOFED_IN_MULTILINE = "not a declaration"\n'
        '"""\n'
        'required = false\n'
        '\n'
        '[profiles.dev.prod]\n'
        'NESTED_DEV_PROD_KEY = { description = "nested under dev, not literal dev.prod" }\n'
        '\n'
        '[profiles."dev.prod"]\n'
        'LITERAL_DOTTED_PROFILE_KEY = { description = "literal dotted profile" }\n'
        '\n'
        '[profiles.staging]\n'
        'STAGING_ONLY = { description = "wrong profile", required = false }\n'
    )
    decl_dir = tmp_path / "decl"
    decl_dir.mkdir()
    ss_decl_exe, decl_argv, _ = _make_fake_secretspec(decl_dir, stdout_val=sample_toml, exit_code=0)

    # Exact matches in [profiles.default] succeed (inline, quoted, dotted, and subtable syntax).
    for ok_name in ("EXACT_TARGET", "QUOTED_TARGET", "DOTTED_TARGET", "SUBTABLE_TARGET"):
        mod.ss_assert_declared(ok_name, "preflight check", secretspec_bin=str(ss_decl_exe))
    assert json.loads(decl_argv.read_text(encoding="utf-8")) == ["export-declarations", "--reason", "preflight check"]

    # Substring near-match, project-level key, array-table key, and multiline spoof MUST fail EXIT_PREFLIGHT.
    for bad_name in ("MY_NAME", "ARRAY_TABLE_KEY", "SPOOFED_IN_MULTILINE"):
        with pytest.raises(mod.StepError) as exc_sub:
            mod.ss_assert_declared(bad_name, "preflight check", secretspec_bin=str(ss_decl_exe))
        assert exc_sub.value.code == mod.EXIT_PREFLIGHT
        assert f"sudo-secretspec add {bad_name}" in exc_sub.value.fix

    # Wrong profile and dotted-profile vs nested-table scoping MUST be exact.
    with pytest.raises(mod.StepError) as exc_prof:
        mod.ss_assert_declared("STAGING_ONLY", "preflight check", secretspec_bin=str(ss_decl_exe))
    assert exc_prof.value.code == mod.EXIT_PREFLIGHT
    mod.ss_assert_declared("STAGING_ONLY", "preflight check", profile="staging", secretspec_bin=str(ss_decl_exe))
    mod.ss_assert_declared("LITERAL_DOTTED_PROFILE_KEY", "preflight check", profile="dev.prod", secretspec_bin=str(ss_decl_exe))
    with pytest.raises(mod.StepError) as exc_nested:
        mod.ss_assert_declared("NESTED_DEV_PROD_KEY", "preflight check", profile="dev.prod", secretspec_bin=str(ss_decl_exe))
    assert exc_nested.value.code == mod.EXIT_PREFLIGHT

    # Missing TOML parser (e.g. bare Python 3.9/3.10 without tomli) MUST fail closed with EXIT_PREFLIGHT.
    monkeypatch.setattr(mod, "tomllib", None)
    with pytest.raises(mod.StepError) as exc_noparser:
        mod.ss_assert_declared("EXACT_TARGET", "no parser", secretspec_bin=str(ss_decl_exe))
    assert exc_noparser.value.code == mod.EXIT_PREFLIGHT
    monkeypatch.undo()

    # Non-zero exit, bad UTF-8, and malformed TOML (including missing assignment value) fail closed with detached EXIT_PREFLIGHT.
    fail_dir = tmp_path / "decl-fail"
    fail_dir.mkdir()
    ss_fail_exe, _, _ = _make_fake_secretspec(fail_dir, stdout_val="", exit_code=1)
    with pytest.raises(mod.StepError) as exc_rc:
        mod.ss_assert_declared("EXACT_TARGET", "fail", secretspec_bin=str(ss_fail_exe))
    assert exc_rc.value.code == mod.EXIT_PREFLIGHT

    for idx, bad_toml in enumerate(("[profiles.default\nbroken", "[profiles.default]\nWRONG_TARGET =\n")):
        bad_toml_dir = tmp_path / f"decl-bad-toml-{idx}"
        bad_toml_dir.mkdir()
        ss_bad_toml, _, _ = _make_fake_secretspec(bad_toml_dir, stdout_val=bad_toml, exit_code=0)
        with pytest.raises(mod.StepError) as exc_toml:
            mod.ss_assert_declared("WRONG_TARGET", "bad toml", secretspec_bin=str(ss_bad_toml))
        assert exc_toml.value.code == mod.EXIT_PREFLIGHT
        assert exc_toml.value.__cause__ is None
        assert exc_toml.value.__context__ is None

    bad_utf8_exe = tmp_path / "decl-bad-utf8"
    bad_utf8_exe.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.buffer.write(b'\\xff\\xfe')\n", encoding="utf-8")
    bad_utf8_exe.chmod(0o700)
    with pytest.raises(mod.StepError) as exc_utf8:
        mod.ss_assert_declared("EXACT_TARGET", "bad utf8", secretspec_bin=str(bad_utf8_exe))
    assert exc_utf8.value.code == mod.EXIT_PREFLIGHT
    assert exc_utf8.value.__cause__ is None
    assert exc_utf8.value.__context__ is None
