"""Hermetic unit tests for skills/clipboard-history/scripts/clipboard_history.py.

Never touches the operator's real CopyClip/OctoClip databases or live clipboard.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import stat
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "skills"
    / "clipboard-history"
    / "scripts"
    / "clipboard_history.py"
)
SPEC = importlib.util.spec_from_file_location("clipboard_history", SCRIPT)
assert SPEC and SPEC.loader
mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mod)


def _make_copyclip_db(path: Path, rows: list[tuple[int, float, str, str, str]]) -> Path:
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE ZSOURCEAPP (Z_PK INTEGER PRIMARY KEY, ZNAME VARCHAR)")
    con.execute(
        "CREATE TABLE ZCLIPPING ("
        "Z_PK INTEGER PRIMARY KEY, ZSOURCE INTEGER, ZDATERECORDED TIMESTAMP, "
        "ZCONTENTS VARCHAR, ZDISPLAYNAME VARCHAR, ZTYPE VARCHAR)"
    )
    apps: dict[str, int] = {}
    for pk, ts_unix, app_name, ctype, content in rows:
        if app_name not in apps:
            apps[app_name] = len(apps) + 1
            con.execute("INSERT INTO ZSOURCEAPP (Z_PK, ZNAME) VALUES (?, ?)", (apps[app_name], app_name))
        con.execute(
            "INSERT INTO ZCLIPPING (Z_PK, ZSOURCE, ZDATERECORDED, ZCONTENTS, ZDISPLAYNAME, ZTYPE) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (pk, apps[app_name], ts_unix - mod.COREDATA_EPOCH_OFFSET, content, content[:40], ctype),
        )
    con.commit()
    con.close()
    return path


def _make_octoclip_store(
    base: Path,
    rows: list[tuple[str, int, str, str]],
    *,
    extra_types: dict[str, list[str]] | None = None,
) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    db = base / "clips.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE clip_apps (id TEXT PRIMARY KEY, macos TEXT)")
    con.execute(
        "CREATE TABLE history_index ("
        "id TEXT PRIMARY KEY, type TEXT, created_at BIGINT, source_app_id TEXT, "
        "preview_type TEXT, byte_size BIGINT)"
    )
    apps_seen: set[str] = set()
    extra_types = extra_types or {}
    for cid, created_ms, app_name, text in rows:
        aid = "app-" + app_name.lower()
        if aid not in apps_seen:
            apps_seen.add(aid)
            con.execute("INSERT INTO clip_apps (id, macos) VALUES (?, ?)", (aid, app_name))
        raw = text.encode("utf-8")
        con.execute(
            "INSERT INTO history_index (id, type, created_at, source_app_id, preview_type, byte_size) "
            "VALUES (?, 'clip', ?, ?, 'text', ?)",
            (cid, created_ms, aid, len(raw)),
        )
        bundle = base / "assets" / "clips" / f"{cid}.clipbundle"
        items_dir = bundle / "items"
        items_dir.mkdir(parents=True, exist_ok=True)
        item_id = hashlib.sha256(raw).hexdigest()
        (items_dir / f"{item_id}.clipdata").write_bytes(raw)
        entries = [
            {
                "data": {
                    "inner": {
                        "id": item_id,
                        "descriptor": {"type": "public.utf8-plain-text"},
                        "size": len(raw),
                    }
                }
            }
        ]
        for etype in extra_types.get(cid, ()):
            entries.append({"data": {"inner": {"id": "0" * 64, "descriptor": {"type": etype}, "size": 0}}})
        summary = {"id": cid, "content": {"items": [{"entries": entries}]}}
        (bundle / "info.clipsummary").write_text(json.dumps(summary), encoding="utf-8")
    con.commit()
    con.close()
    return base


@pytest.fixture
def isolated_stores(tmp_path, monkeypatch):
    fake_ghp = "ghp" + "_1234567890abcdefghijklmnopQRSTUV"
    fake_pem = "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nabc\n-----END OPENSSH " + "PRIVATE KEY-----"
    cc_db = _make_copyclip_db(
        tmp_path / "copyclip.sqlite",
        [
            (1, 1795970000.0, "Orion", "text", "https://example.com/paper-notes"),
            (2, 1795970100.0, "Terminal", "text", fake_ghp),
        ],
    )
    oc_id_plain = "a" * 64
    oc_id_secret = "b" * 64
    oc_id_concealed = "c" * 64
    oc_dir = _make_octoclip_store(
        tmp_path / "octoclip",
        [
            (oc_id_plain, 1795969000_000, "Safari", "Archived release checklist paragraph"),
            (oc_id_secret, 1795970200_000, "1Password", fake_pem),
            (oc_id_concealed, 1795970300_000, "Notes", "ordinary looking concealed phrase"),
        ],
        extra_types={oc_id_concealed: ["org.nspasteboard.ConcealedType"]},
    )
    monkeypatch.setenv("COPYCLIP_DB_PATH", str(cc_db))
    monkeypatch.setenv("OCTOCLIP_APP_SUPPORT_DIR", str(oc_dir))
    return cc_db, oc_dir, oc_id_plain, oc_id_secret, oc_id_concealed


@pytest.mark.parametrize(
    "text,source_app,concealed,expected",
    [
        # F1 bypass classes — ALL MUST be flagged True (constructed dynamically so push-protection / gitleaks ignore test fixtures)
        ('{"password": "' + 'hunter2hunter2"}', None, False, True),
        ('{"api_key": "' + 'abc123def456"}', None, False, True),
        ('{"client_secret":"' + 'GOCSPX' + '-1234567890abcdef"}', None, False, True),
        ("wJalrXUtnFEMI/" + "K7MDENG/bPxRfiCYEXAMPLEKEY", None, False, True),
        ("Xk9#mQ2!" + "vL7@pR4z", None, False, True),
        ("a1b2c3d4e5f60718" + "293a4b5c6d7e8f90", None, False, True),
        ("glpat" + "-1234567890abcdefghij", None, False, True),
        ("sk_" + "live_51H1234567890abcdef", None, False, True),
        ("rk_" + "live_51H1234567890abcdef", None, False, True),
        ("GOCSPX" + "-1234567890abcdefgh", None, False, True),
        ("hf" + "_abcdefghijklmnopqrstuvwxyz1234", None, False, True),
        ("npm" + "_abcdefghijklmnopqrstuvwxyz1234", None, False, True),
        ("xoxe" + "-1-1234567890abcdef", None, False, True),
        ("export HF_" + "TOKEN=hf" + "_1234567890abcdefghij", None, False, True),
        ("export MY_" + "TOKEN=not-so-short-value", None, False, True),
        ("just a normal phrase", "1Password", False, True),
        ("just a normal phrase", '{"name":"Bitwarden","bundle_id":"com.bitwarden.desktop"}', False, True),
        ("just a normal phrase", "Safari", True, True),
        # Safe non-secret values — MUST stay False
        ("https://example.com/paper-notes", "Orion", False, False),
        ("/Users/djbclark/src/djbclark-ade/README.md", "Terminal", False, False),
        ("Archived release checklist paragraph", "Safari", False, False),
        ("app-1.example.com", "Terminal", False, False),
        ("some_snake_case_identifier", "Terminal", False, False),
    ],
)
def test_looks_secret_table(text, source_app, concealed, expected):
    assert mod.looks_secret(text, source_app=source_app, concealed=concealed) is expected


def test_list_and_find_emit_metadata_only_and_find_skips_secrets_by_default(isolated_stores, capsys):
    _, _, oc_id_plain, oc_id_secret, oc_id_concealed = isolated_stores
    rc = mod.main(["list", "--source", "auto", "--limit", "10"])
    assert rc == 0
    out = capsys.readouterr().out
    for forbidden in ("example.com/paper-notes", "ghp_1234567890", "Archived release checklist", "OPENSSH", "concealed phrase"):
        assert forbidden not in out
    data = json.loads(out)
    assert data["count"] == 5
    by_key = {(i["source"], i["id"]): i for i in data["items"]}
    assert by_key[("copyclip", "1")]["looks_secret"] is False
    assert by_key[("copyclip", "2")]["looks_secret"] is True
    assert by_key[("octoclip", oc_id_plain)]["looks_secret"] is False
    assert by_key[("octoclip", oc_id_secret)]["looks_secret"] is True
    assert by_key[("octoclip", oc_id_concealed)]["looks_secret"] is True

    # Default find matches non-secret entries via --contains and --regex, never printing text
    rc2 = mod.main(["find", "--source", "auto", "--contains", "checklist"])
    assert rc2 == 0
    out2 = capsys.readouterr().out
    assert "Archived release checklist" not in out2
    found = json.loads(out2)
    assert found["count"] == 1
    assert found["skipped_secret_count"] == 3
    assert found["items"][0]["id"] == oc_id_plain

    rc3 = mod.main(["find", "--source", "auto", "--regex", r"paper-notes$"])
    assert rc3 == 0
    found3 = json.loads(capsys.readouterr().out)
    assert found3["count"] == 1
    assert found3["items"][0]["id"] == "1"

    # F4: find MUST NOT act as a match oracle over secret entries by default
    rc4 = mod.main(["find", "--source", "copyclip", "--regex", r"^ghp_123"])
    assert rc4 == 0
    found4 = json.loads(capsys.readouterr().out)
    assert found4["count"] == 0
    assert found4["skipped_secret_count"] == 1

    # Explicit --include-secret opts in while still emitting metadata only
    rc5 = mod.main(["find", "--source", "copyclip", "--regex", r"^ghp_123", "--include-secret"])
    assert rc5 == 0
    out5 = capsys.readouterr().out
    assert "ghp_1234567890" not in out5
    found5 = json.loads(out5)
    assert found5["count"] == 1
    assert found5["items"][0]["id"] == "2"


def test_get_returns_nonsecret_refuses_secrets_and_enforces_max_bytes(isolated_stores, capsys):
    _, _, oc_id_plain, oc_id_secret, oc_id_concealed = isolated_stores
    assert mod.main(["get", "--source", "copyclip", "--id", "1"]) == 0
    assert capsys.readouterr().out == "https://example.com/paper-notes"

    assert mod.main(["get", "--source", "octoclip", "--id", oc_id_plain]) == 0
    assert capsys.readouterr().out == "Archived release checklist paragraph"

    # Secret and concealed entries MUST be refused with exit 3, ZERO stdout, and NO payload in stderr
    for src, cid in (("copyclip", "2"), ("octoclip", oc_id_secret), ("octoclip", oc_id_concealed)):
        rc_refused = mod.main(["get", "--source", src, "--id", cid])
        assert rc_refused == 3
        cap = capsys.readouterr()
        assert cap.out == ""
        assert "looks like a secret" in cap.err
        for secret_frag in ("ghp_", "OPENSSH", "concealed phrase"):
            assert secret_frag not in cap.err

    # --max-bytes refusal prints no payload to stdout or stderr
    rc_big = mod.main(["get", "--source", "octoclip", "--id", oc_id_plain, "--max-bytes", "5"])
    assert rc_big == 2
    cap_big = capsys.readouterr()
    assert cap_big.out == ""
    assert "--max-bytes" in cap_big.err
    assert "Archived" not in cap_big.err


def test_restore_clipboard_symlink_parent_clobber_guard_and_symlink_target(
    isolated_stores, tmp_path, monkeypatch, capsys
):
    _, _, _, oc_id_secret, _ = isolated_stores
    sink = tmp_path / "captured-clip.bin"
    fake_clip = tmp_path / "fake-clip.py"
    fake_clip.write_text(
        f"#!/usr/bin/env python3\nimport pathlib, sys\npathlib.Path({str(sink)!r}).write_bytes(sys.stdin.buffer.read())\n"
    )
    fake_clip.chmod(0o755)
    monkeypatch.setenv("CLIPBOARD_HISTORY_CLIP_BIN", str(fake_clip))

    # Restore secret entry to clipboard: zero value in stdout
    rc = mod.main(["restore", "--source", "copyclip", "--id", "2", "--to-clipboard"])
    assert rc == 0
    out = capsys.readouterr().out
    assert ("ghp" + "_1234567890") not in out
    assert json.loads(out)["action"] == "restored_to_clipboard"
    assert sink.read_text(encoding="utf-8") == ("ghp" + "_1234567890abcdefghijklmnopQRSTUV")

    # F2: restore --to-file works when parent directory is a symlink (e.g., macOS /tmp -> private/tmp)
    real_dir = tmp_path / "private_tmp"
    real_dir.mkdir()
    sym_dir = tmp_path / "tmp_link"
    sym_dir.symlink_to(real_dir, target_is_directory=True)
    target = sym_dir / "out-secret.txt"
    rc2 = mod.main(["restore", "--source", "octoclip", "--id", oc_id_secret, "--to-file", str(target)])
    assert rc2 == 0
    out2 = capsys.readouterr().out
    assert "OPENSSH" not in out2
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert "BEGIN OPENSSH PRIVATE KEY" in target.read_text(encoding="utf-8")

    # F5: existing regular file is NOT clobbered without --force
    rc_clobber = mod.main(["restore", "--source", "copyclip", "--id", "1", "--to-file", str(target)])
    assert rc_clobber == 2
    err_clobber = capsys.readouterr().err
    assert "--force" in err_clobber
    assert "example.com" not in err_clobber
    assert "BEGIN OPENSSH PRIVATE KEY" in target.read_text(encoding="utf-8")

    # --force overwrites an existing regular file atomically with 0600
    rc_force = mod.main(["restore", "--source", "copyclip", "--id", "1", "--to-file", str(target), "--force"])
    assert rc_force == 0
    capsys.readouterr()
    assert target.read_text(encoding="utf-8") == "https://example.com/paper-notes"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    # Symlink target is ALWAYS refused even with --force
    sym = tmp_path / "sym-target.txt"
    sym.symlink_to(target)
    rc_sym = mod.main(["restore", "--source", "copyclip", "--id", "1", "--to-file", str(sym), "--force"])
    assert rc_sym == 2
    assert "symlink" in capsys.readouterr().err


def test_octoclip_rejects_traversal_id_and_symlinked_items_dir(isolated_stores, tmp_path, capsys):
    _, oc_dir, oc_id_plain, _, _ = isolated_stores
    rc = mod.main(["get", "--source", "octoclip", "--id", "../../secrets/master"])
    assert rc == 2
    assert "invalid OctoClip id" in capsys.readouterr().err

    # F8: a symlinked `items/` directory inside a clipbundle pointing to secrets/ MUST be refused
    secrets_dir = oc_dir / "secrets"
    secrets_dir.mkdir(exist_ok=True)
    bundle = oc_dir / "assets" / "clips" / f"{oc_id_plain}.clipbundle"
    items_dir = bundle / "items"
    for f in items_dir.iterdir():
        (secrets_dir / f.name).write_bytes(f.read_bytes())
        f.unlink()
    items_dir.rmdir()
    items_dir.symlink_to(secrets_dir, target_is_directory=True)

    rc_esc = mod.main(["get", "--source", "octoclip", "--id", oc_id_plain])
    assert rc_esc == 4
    cap = capsys.readouterr()
    assert cap.out == ""
    assert "Archived" not in cap.err
