"""Unit tests for the pure logic (no network). Run: pytest -q"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import radar  # noqa: E402


def test_parse_fenced_json():
    assert radar._parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert radar._parse_json('{"a": 2}') == {"a": 2}


def test_repair_truncated_json():
    # Simulates output cut off by maxOutputTokens mid-string.
    bad = '{"lead": "hi", "categories": [{"name": "x", "items": [{"title": "a'
    got = radar._parse_json(bad)
    assert got is not None
    assert "categories" in got


def test_dedup():
    items = [{"url": "u1"}, {"url": "u2"}, {"url": "u3"}]
    fresh, dup = radar.dedup(items, {"u1": "2026-01-01T00:00:00+00:00"})
    assert dup == 1
    assert [i["url"] for i in fresh] == ["u2", "u3"]


def test_balance_by_source_caps_and_keeps_top():
    items = [{"kind": "news", "source": "a", "score": i} for i in range(6)]
    out = radar.balance_by_source(items, 3)
    assert len(out) == 3
    assert sorted((o["score"] for o in out), reverse=True) == [5, 4, 3]


def test_build_system_prompt_includes_config():
    p = radar.build_system_prompt({"name": "MyRadar", "interests": ["alpha", "beta"]})
    assert "MyRadar" in p
    assert "- alpha" in p and "- beta" in p
