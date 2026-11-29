"""Unit tests for skills/arxiv-search/scripts/arxiv_search.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "skills" / "arxiv-search" / "scripts" / "arxiv_search.py"
SPEC = importlib.util.spec_from_file_location("arxiv_search", SCRIPT)
assert SPEC and SPEC.loader
mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mod)


ERROR_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>ArXiv Query: max_results=-1</title>
  <entry>
    <id>https://arxiv.org/api/errors#max_results_negative</id>
    <title>Error</title>
    <summary>max_results must be &gt;= 0</summary>
  </entry>
</feed>
"""

VALID_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>https://arxiv.org/abs/2601.01234v1</id>
    <title>Sample Paper</title>
    <summary>Short abstract.</summary>
    <published>2026-01-05T00:00:00Z</published>
    <updated>2026-01-05T00:00:00Z</updated>
    <author><name>Ada Lovelace</name></author>
    <link title="pdf" href="https://arxiv.org/pdf/2601.01234v1"/>
    <arxiv:primary_category term="cs.SE"/>
    <category term="cs.SE"/>
  </entry>
</feed>
"""


def test_parse_rejects_arxiv_error_entry():
    with pytest.raises(mod.ArxivApiError, match="max_results must be >= 0"):
        mod.parse(ERROR_FEED)


def test_main_exits_nonzero_on_arxiv_error_entry(monkeypatch, capsys):
    monkeypatch.setattr(mod, "fetch", lambda *_a, **_kw: ERROR_FEED)
    monkeypatch.setattr(sys, "argv", ["arxiv_search.py", "tendcf"])
    rc = mod.main()
    assert rc == 6
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "arXiv API error" in captured.err


def test_main_rejects_invalid_max_without_fetching(monkeypatch):
    called = []
    monkeypatch.setattr(mod, "fetch", lambda *a, **kw: called.append((a, kw)) or VALID_FEED)
    for bad in ("-1", "0", "2001"):
        monkeypatch.setattr(sys, "argv", ["arxiv_search.py", "tendcf", "--max", bad])
        with pytest.raises(SystemExit) as exc:
            mod.main()
        assert exc.value.code == 2
    assert called == []


def test_main_parses_valid_paper_feed(monkeypatch, capsys):
    monkeypatch.setattr(mod, "fetch", lambda *_a, **_kw: VALID_FEED)
    monkeypatch.setattr(sys, "argv", ["arxiv_search.py", "tendcf", "--max", "5"])
    assert mod.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 1
    assert payload["results"][0]["id"] == "2601.01234v1"
    assert payload["results"][0]["primary_category"] == "cs.SE"
