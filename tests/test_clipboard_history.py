"""Hermetic unit tests for skills/clipboard-history/scripts/clipboard_history.py.

Never touches the operator's real CopyClip/OctoClip databases or live clipboard.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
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


def _make_octoclip_store(base: Path, rows: list[tuple[str, int, str, str]]) -> Path:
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
        summary = {
            "id": cid,
            "content": {
                "items": [
                    {
                        "entries": [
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
                    }
                ]
            },
        }
        (bundle / "info.clipsummary").write_text(json.dumps(summary), encoding="utf-8")
    con.commit()
    con.close()
    return base


@pytest.fixture
def isolated_stores(tmp_path, monkeypatch):
    cc_db = _make_copyclip_db(
        tmp_path / "copyclip.sqlite",
        [
            (1, 1795970000.0, "Orion", "text", "https://example.com/paper-notes"),
            (2, 1795970100.0, "Terminal", "text", "ghp_1234567890abcdefghijklmnopQRSTUV"),
        ],
    )
    oc_id_plain = "a" * 64
    oc_id_secret = "b" * 64
    oc_dir = _make_octoclip_store(
        tmp_path / "octoclip",
        [
            (oc_id_plain, 1795969000_000, "Safari", "Archived release checklist paragraph"),
            (oc_id_secret, 1795970200_000, "1Password", "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----"),
        ],
    )
    monkeypatch.setenv("COPYCLIP_DB_PATH", str(cc_db))
    monkeypatch.setenv("OCTOCLIP_APP_SUPPORT_DIR", str(oc_dir))
    return cc_db, oc_dir, oc_id_plain, oc_id_secret


def test_list_and_find_emit_metadata_only_never_content(isolated_stores, capsys):
    _, _, oc_id_plain, oc_id_secret = isolated_stores
    rc = mod.main(["list", "--source", "auto", "--limit", "10"])
    assert rc == 0
    out = capsys.readouterr().out
    # Zero clipboard content leaked into list output
    assert "example.com/paper-notes" not in out
    assert "ghp_1234567890" not in out
    assert "Archived release checklist" not in out
    assert "OPENSSH PRIVATE KEY" not in out
    data = json.loads(out)
    assert data["count"] == 4
    by_key = {(i["source"], i["id"]): i for i in data["items"]}
    assert by_key[("copyclip", "1")]["looks_secret"] is False
    assert by_key[("copyclip", "2")]["looks_secret"] is True
    assert by_key[("octoclip", oc_id_plain)]["looks_secret"] is False
    assert by_key[("octoclip", oc_id_secret)]["looks_secret"] is True

    rc2 = mod.main(["find", "--source", "auto", "--contains", "checklist"])
    assert rc2 == 0
    out2 = capsys.readouterr().out
    assert "Archived release checklist" not in out2
    found = json.loads(out2)
    assert found["count"] == 1
    assert found["items"][0]["id"] == oc_id_plain


def test_get_returns_nonsecret_and_refuses_secret_fail_closed(isolated_stores, capsys):
    _, _, oc_id_plain, oc_id_secret = isolated_stores
    rc_ok = mod.main(["get", "--source", "copyclip", "--id", "1"])
    assert rc_ok == 0
    assert capsys.readouterr().out == "https://example.com/paper-notes"

    rc_oc = mod.main(["get", "--source", "octoclip", "--id", oc_id_plain])
    assert rc_oc == 0
    assert capsys.readouterr().out == "Archived release checklist paragraph"

    # Secret entries MUST be refused with exit 3 and ZERO stdout
    for src, cid in (("copyclip", "2"), ("octoclip", oc_id_secret)):
        rc_refused = mod.main(["get", "--source", src, "--id", cid])
        assert rc_refused == 3
        cap = capsys.readouterr()
        assert cap.out == ""
        assert "looks like a secret" in cap.err
        assert "ghp_" not in cap.err
        assert "OPENSSH" not in cap.err


def test_restore_to_clipboard_and_0600_file_without_echoing_value(isolated_stores, tmp_path, monkeypatch, capsys):
    _, _, _, oc_id_secret = isolated_stores
    sink = tmp_path / "captured-clip.bin"
    fake_clip = tmp_path / "fake-clip.py"
    fake_clip.write_text(
        f"#!/usr/bin/env python3\nimport pathlib, sys\npathlib.Path({str(sink)!r}).write_bytes(sys.stdin.buffer.read())\n"
    )
    fake_clip.chmod(0o755)
    monkeypatch.setenv("CLIPBOARD_HISTORY_CLIP_BIN", str(fake_clip))

    # Restore secret entry to clipboard: exact bytes delivered, ZERO value in stdout
    rc = mod.main(["restore", "--source", "copyclip", "--id", "2", "--to-clipboard"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "ghp_1234567890" not in out
    assert json.loads(out)["action"] == "restored_to_clipboard"
    assert sink.read_text(encoding="utf-8") == "ghp_1234567890abcdefghijklmnopQRSTUV"

    # Restore secret entry to file: atomic 0600 regular file, symlinks refused
    target = tmp_path / "out-secret.txt"
    rc2 = mod.main(["restore", "--source", "octoclip", "--id", oc_id_secret, "--to-file", str(target)])
    assert rc2 == 0
    out2 = capsys.readouterr().out
    assert "OPENSSH" not in out2
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert "BEGIN OPENSSH PRIVATE KEY" in target.read_text(encoding="utf-8")

    sym = tmp_path / "sym-target.txt"
    sym.symlink_to(target)
    rc_sym = mod.main(["restore", "--source", "copyclip", "--id", "1", "--to-file", str(sym)])
    assert rc_sym == 2
    assert "symlink" in capsys.readouterr().err


def test_octoclip_rejects_traversal_id(isolated_stores, capsys):
    rc = mod.main(["get", "--source", "octoclip", "--id", "../../secrets/master"])
    assert rc == 2
    assert "invalid OctoClip id" in capsys.readouterr().err
