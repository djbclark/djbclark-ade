#!/usr/bin/env python3
"""Search retained session history without launching a client or pruning data.

Normal searches use SQLite read-only. Explicit --update-only refreshes restored
data adapters; absence of a client, adapter or log never deletes indexed history.
"""
from __future__ import annotations

import argparse
import errno
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import time
import unicodedata

HERE = Path(__file__).resolve().parent
DEFAULT_READERS = ("omp", "opencode", "crush", "pi")
READERS = (*DEFAULT_READERS, "claude")
SCHEMA = """
CREATE TABLE IF NOT EXISTS files(key TEXT PRIMARY KEY, agent TEXT, sid TEXT, fp TEXT, cwd TEXT, title TEXT, mtime REAL);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v REAL);
CREATE VIRTUAL TABLE IF NOT EXISTS msgs USING fts5(key UNINDEXED, role UNINDEXED, text, tokenize='porter unicode61');
"""


def database_path() -> Path:
    root = Path(os.environ.get("SESSION_INDEX_DIR") or Path.home() / ".local/state/session-index")
    return root.expanduser().resolve() / "history.v2.sqlite"


def connect(path: Path, *, writable: bool = False) -> sqlite3.Connection:
    mode = "rw" if writable else "ro"
    return sqlite3.connect(path.as_uri() + f"?mode={mode}", uri=True, timeout=30)


def darwin_acl_grants_access(fd: int) -> bool:
    import ctypes as c

    libc = c.CDLL(None, use_errno=True)
    pointer = c.c_void_p
    libc.acl_get_fd_np.argtypes = [c.c_int, c.c_int]
    libc.acl_get_fd_np.restype = pointer
    libc.acl_get_entry.argtypes = [pointer, c.c_int, c.POINTER(pointer)]
    libc.acl_get_tag_type.argtypes = [pointer, c.POINTER(c.c_int)]
    libc.acl_free.argtypes = [pointer]
    # Darwin sys/acl.h. A deny entry cannot grant access.
    acl_type_extended = 0x100
    acl_first_entry, acl_next_entry = 0, -1
    acl_extended_deny = 2
    acl = libc.acl_get_fd_np(fd, acl_type_extended)
    if not acl:
        if c.get_errno() == errno.ENOENT:
            return False
        raise PermissionError("could not inspect macOS index ACL")
    try:
        entry = pointer()
        selector = acl_first_entry
        while libc.acl_get_entry(acl, selector, c.byref(entry)) == 0:
            tag = c.c_int()
            if libc.acl_get_tag_type(entry, c.byref(tag)) != 0 or tag.value != acl_extended_deny:
                return True
            selector = acl_next_entry
        if c.get_errno() != errno.EINVAL:  # no more entries
            raise PermissionError("could not iterate macOS index ACL")
        return False
    finally:
        libc.acl_free(acl)


def require_no_acl_grant(fd: int) -> None:
    if sys.platform == "darwin":
        if darwin_acl_grants_access(fd):
            raise PermissionError("macOS index ACL grants access")
    elif sys.platform.startswith("linux"):
        for attribute in ("system.posix_acl_access", "system.posix_acl_default"):
            try:
                os.getxattr(fd, attribute)
            except OSError as error:
                if error.errno not in (errno.ENODATA, errno.ENOTSUP):
                    raise
            else:
                raise PermissionError("index has a POSIX ACL")
    else:
        raise PermissionError("Claude index ACL checks require macOS or Linux")


def require_private_index(path: Path) -> None:
    """Establish a stable pathname for SQLite and check its existing files."""
    uid = os.geteuid()
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", dir_flags)
    try:
        for name in (*path.parent.parts[1:], None):
            info = os.fstat(fd)
            if (info.st_uid not in (0, uid)
                    or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
                raise PermissionError("Claude index has an untrusted ancestor")
            require_no_acl_grant(fd)
            if name is None:
                if info.st_uid != uid or info.st_mode & 0o077:
                    raise PermissionError("Claude index directory must be private and owned by the caller")
                break
            try:
                child = os.open(name, dir_flags, dir_fd=fd)
            except FileNotFoundError:
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(name, dir_flags, dir_fd=fd)
            os.close(fd)
            fd = child
        require_private_index_files(fd, path.name, uid)
    finally:
        os.close(fd)


def require_private_index_files(directory: int, filename: str, uid: int) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            fd = os.open(filename + suffix, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=directory)
        except FileNotFoundError:
            continue
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
                raise PermissionError("Claude index files must be private and owned by the caller")
            require_no_acl_grant(fd)
        finally:
            os.close(fd)


def terminal_text(value: str) -> str:
    return "".join(ascii(char)[1:-1] if unicodedata.category(char) in
                   ("Cc", "Cf", "Cs", "Zl", "Zp") else char for char in value)


def status(db: sqlite3.Connection) -> dict:
    return {
        "sessions": dict(db.execute("SELECT agent,count(*) FROM files GROUP BY agent ORDER BY agent")),
        "messages": db.execute("SELECT count(*) FROM msgs").fetchone()[0],
        "refresh": dict(db.execute("SELECT k,v FROM meta WHERE k LIKE 'updated:%'")),
        "legacy_refresh": next(iter(db.execute("SELECT v FROM meta WHERE k='updated'")), (None,))[0],
    }


def search(db: sqlite3.Connection, words: list[str], agents: list[str], limit: int,
           *, literal: bool = False) -> list[dict]:
    params: list = []
    where = []
    if agents:
        where.append("f.agent IN (" + ",".join("?" for _ in agents) + ")")
        params.extend(agents)
    if literal:
        where.append("instr(lower(m.text),lower(?)) > 0")
        params.append(" ".join(words))
        text = "substr(m.text,1,500)"
        order = "f.mtime DESC"
    else:
        where.append("msgs MATCH ?")
        params.append(" AND ".join('"' + w.replace('"', '""') + '"' for w in words))
        text = "snippet(msgs,2,'[',']',' … ',30)"
        order = "bm25(msgs),f.mtime DESC"
    sql = ("SELECT f.key,f.agent,f.sid,f.cwd,f.title,f.mtime," + text +
           " FROM msgs m JOIN files f ON f.key=m.key WHERE " + " AND ".join(where) +
           " ORDER BY " + order)
    # Stream until enough distinct sessions have matched. An arbitrary message
    # cutoff can hide every other session behind one long conversation.
    results, seen = [], set()
    for key, agent, sid, cwd, title, mtime, excerpt in db.execute(sql, params):
        if key in seen:
            continue
        seen.add(key)
        row = dict(key=key, agent=agent, sid=sid, cwd=cwd, title=title,
                   mtime=mtime, excerpt=excerpt)
        if agent == "claude" and key.startswith("claude:/"):
            row["log_path"] = key[len("claude:"):]
            try:
                source = db.execute("SELECT paseo_id FROM session_sources WHERE key=?", (key,)).fetchone()
                if source and source[0]:
                    row["paseo_agent_id"] = source[0]
            except sqlite3.OperationalError:
                pass  # legacy database before its first explicit refresh
        results.append(row)
        if len(results) == limit:
            break
    return results


def load_reader(name: str):
    # Isolated Python omits the script directory from sys.path. Load the owned
    # helper explicitly, then the selected fixed-name reader; never import a CLI.
    if name not in READERS:
        raise ValueError("No refresh reader for " + name)
    if "jsonl_session" not in sys.modules:
        spec = importlib.util.spec_from_file_location("jsonl_session", HERE / "jsonl_session.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["jsonl_session"] = module
        spec.loader.exec_module(module)
    spec = importlib.util.spec_from_file_location("archive_reader_" + name,
                                                 HERE / "adapters" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def refresh(db: sqlite3.Connection, readers) -> dict:
    """Upsert successfully parsed sources; never prune an absent agent/source."""
    stats = {}
    for reader in readers:
        seen = updated = skipped = 0
        if reader.AGENT == "claude":
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS session_sources("
                           "key TEXT PRIMARY KEY, paseo_id TEXT, paseo_updated TEXT)")
                if "paseo_updated" not in {column[1] for column in
                                           db.execute("PRAGMA table_info(session_sources)")}:
                    db.execute("ALTER TABLE session_sources ADD COLUMN paseo_updated TEXT")
        if reader.AGENT == "crush":
            retained = []
            for key, cwd in db.execute("SELECT key,cwd FROM files WHERE agent='crush'"):
                if key.startswith("crush:/") and ".db#" in key:
                    retained.append((cwd, Path(key[len("crush:"):].rsplit("#", 1)[0])))
            enumerate_entries = lambda reader=reader, retained=retained: reader.sessions(retained_databases=retained)
        else:
            enumerate_entries = reader.sessions
        try:
            entries = iter(enumerate_entries())
        except Exception:  # noqa: BLE001 - reader boundary: a reader that cannot enumerate is counted skipped and the others continue
            stats[reader.AGENT] = dict(seen=0, updated=0, skipped=1)
            continue
        while True:
            try:
                entry = next(entries)
            except StopIteration:
                break
            except Exception:  # noqa: BLE001 - a malformed source can end a reader's generator: keep existing records and continue
                # A malformed source can end a reader's generator. Keep every
                # existing record and continue with the other client readers.
                skipped += 1
                break
            seen += 1
            try:
                entry["key"].encode("utf-8")
            except UnicodeError:
                skipped += 1
                continue
            old = db.execute("SELECT fp FROM files WHERE key=?", (entry["key"],)).fetchone()
            if old and old[0] == entry["fp"]:
                continue
            try:
                cwd, title, messages = entry["load"]()
                messages = [(role, text if reader.AGENT == "claude" else text[:4000 if role == "user" else 2000])
                            for role, text in messages
                            if role in ("user", "assistant") and isinstance(text, str) and len(text) > 3]
                if reader.AGENT == "claude":
                    for value in (cwd, title, entry.get("paseo_id", "")):
                        value.encode("utf-8")
                    for _, text in messages:
                        text.encode("utf-8")
            except Exception:  # noqa: BLE001 - a session that fails to load or encode is counted skipped
                skipped += 1
                continue
            if not messages:
                skipped += 1
                continue
            with db:
                if reader.AGENT == "claude":
                    db.execute("BEGIN IMMEDIATE")
                    old = db.execute(
                        "SELECT f.fp,f.cwd,f.title,s.paseo_id,s.paseo_updated FROM files f "
                        "LEFT JOIN session_sources s ON s.key=f.key WHERE f.key=?",
                        (entry["key"],)).fetchone()
                    if old and old[0] == entry["fp"]:
                        continue
                    paseo_id, paseo_updated = entry.get("paseo_id", ""), entry.get("paseo_updated", "")
                    if old and old[3]:
                        saved_id, saved_updated = old[3:]
                        # The writer lock protects both the rank and its display
                        # fields against a concurrent refresh while parsing.
                        if ((saved_updated is None and paseo_id != saved_id)
                                or (paseo_updated, paseo_id) < (saved_updated or "", saved_id)):
                            paseo_id, paseo_updated = saved_id, saved_updated
                            cwd, title = old[1:3]
                db.execute("DELETE FROM msgs WHERE key=?", (entry["key"],))
                db.executemany("INSERT INTO msgs(key,role,text) VALUES(?,?,?)",
                               [(entry["key"], role, text) for role, text in messages])
                db.execute("INSERT OR REPLACE INTO files(key,agent,sid,fp,cwd,title,mtime) VALUES(?,?,?,?,?,?,?)",
                           (entry["key"], reader.AGENT, entry["sid"], entry["fp"],
                            cwd or "", title or "", entry["mtime"]))
                if reader.AGENT == "claude":
                    db.execute("INSERT OR REPLACE INTO session_sources VALUES(?,?,?)",
                               (entry["key"], paseo_id, paseo_updated))
            updated += 1
        with db:
            db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)",
                       ("updated:" + reader.AGENT, time.time()))
        stats[reader.AGENT] = dict(seen=seen, updated=updated, skipped=skipped)
    return stats


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("words", nargs="*")
    parser.add_argument("--agent", action="append", default=[])
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--literal", action="store_true")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--status", action="store_true")
    modes.add_argument("--check", action="store_true")
    modes.add_argument("--update-only", action="store_true")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 200:
        parser.error("--limit must be between 1 and 200")
    if not args.words and not (args.status or args.check or args.update_only):
        parser.error("supply query words or --status/--check/--update-only")
    path = database_path()
    try:
        if args.update_only:
            # Resolve all readers BEFORE any DB mutation; a missing reader is an
            # error, never a reason to delete the histories belonging to it.
            readers = [load_reader(n) for n in (args.agent or DEFAULT_READERS)]
            if any(reader.AGENT == "claude" for reader in readers):
                require_private_index(path)
            else:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not path.exists():
                try:
                    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                except FileExistsError:
                    pass
                else:
                    os.close(fd)
            with connect(path, writable=True) as db:
                db.executescript(SCHEMA)
                result = refresh(db, readers)
        else:
            with connect(path) as db:
                if args.status:
                    result = status(db)
                elif args.check:
                    check = db.execute("PRAGMA quick_check").fetchone()[0]
                    db.execute("SELECT rowid FROM msgs WHERE msgs MATCH ? LIMIT 1", ("agent",)).fetchone()
                    result = {"integrity": check, "fts": "ok"}
                    if check != "ok":
                        print(json.dumps(result))
                        return 2
                else:
                    result = search(db, args.words, args.agent, args.limit, literal=args.literal)
                    if not result:
                        print("[]" if args.json else "No indexed session matched.")
                        return 1
        if args.json or not isinstance(result, list):
            print(json.dumps(result, indent=2))
        else:
            for row in result:
                print(terminal_text(f"{row['agent']} {row['sid']} — {row['title']}"))
                if row.get("paseo_agent_id"):
                    print(terminal_text(f"Paseo agent: {row['paseo_agent_id']}"))
                if row.get("log_path"):
                    print(terminal_text(f"Log: {row['log_path']}"))
                print(terminal_text(row["excerpt"] or "") + "\n")
        return 0
    except (OSError, ValueError, sqlite3.Error, ImportError) as error:
        print("session-history: " + type(error).__name__ +
              "; retained index unchanged except completed explicit refreshes", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
