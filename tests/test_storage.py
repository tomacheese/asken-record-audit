"""JSON の原子的な書き込みと読み込みのテスト。"""
import json
import os
from pathlib import Path
from unittest import mock

import pytest

import storage


def test_write_json_atomic_creates_parent_and_file(tmp_path):
    path = tmp_path / "a" / "b" / "x.json"

    storage.write_json_atomic(path, {"k": 1})

    assert json.loads(path.read_text(encoding="utf-8")) == {"k": 1}
    assert list(path.parent.iterdir()) == [path]


def test_write_json_atomic_overwrites(tmp_path):
    path = tmp_path / "x.json"
    storage.write_json_atomic(path, {"k": 1})

    storage.write_json_atomic(path, {"k": 2})

    assert json.loads(path.read_text(encoding="utf-8")) == {"k": 2}


def test_write_json_atomic_keeps_existing_file_when_replace_fails(tmp_path):
    path = tmp_path / "x.json"
    storage.write_json_atomic(path, {"k": 1})

    with mock.patch.object(Path, "replace", side_effect=OSError("boom")):
        with pytest.raises(OSError):
            storage.write_json_atomic(path, {"k": 2})

    assert json.loads(path.read_text(encoding="utf-8")) == {"k": 1}


def test_write_json_atomic_keeps_japanese_unescaped(tmp_path):
    path = tmp_path / "x.json"

    storage.write_json_atomic(path, {"name": "ご飯"})

    assert "ご飯" in path.read_text(encoding="utf-8")


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def test_write_json_atomic_applies_requested_mode(tmp_path):
    path = tmp_path / "secret.json"

    storage.write_json_atomic(path, {"k": 1}, mode=0o600)

    assert _mode(path) == 0o600


def test_write_json_atomic_resets_mode_of_leftover_tmp_file(tmp_path):
    path = tmp_path / "secret.json"
    leftover = tmp_path / "secret.json.tmp"
    leftover.write_text("stale", encoding="utf-8")
    leftover.chmod(0o644)

    storage.write_json_atomic(path, {"k": 1}, mode=0o600)

    assert _mode(path) == 0o600
    assert json.loads(path.read_text(encoding="utf-8")) == {"k": 1}


def test_write_json_atomic_default_mode_ignores_umask(tmp_path):
    path = tmp_path / "x.json"
    old = os.umask(0o077)
    try:
        storage.write_json_atomic(path, {"k": 1})
    finally:
        os.umask(old)

    assert _mode(path) == 0o644


def test_read_json_returns_none_when_missing(tmp_path):
    assert storage.read_json(tmp_path / "missing.json") is None


def test_read_json_returns_none_when_corrupt(tmp_path):
    path = tmp_path / "x.json"
    path.write_text("{not json", encoding="utf-8")

    assert storage.read_json(path) is None


def test_read_json_returns_data(tmp_path):
    path = tmp_path / "x.json"
    storage.write_json_atomic(path, [1, 2])

    assert storage.read_json(path) == [1, 2]
