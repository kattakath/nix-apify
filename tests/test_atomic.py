"""nix_apify.atomic: the one atomic writer (temp + fsync + plain-write mode + os.replace)."""

import os
import re
from pathlib import Path

import pytest

from nix_apify import atomic
from nix_apify.atomic import atomic_writer, publish, write_atomic

SRC = Path(atomic.__file__).parent


def _mode(p: Path) -> int:
    return p.stat().st_mode & 0o777


@pytest.mark.parametrize("umask", [0o022, 0o077, 0o002])
def test_written_file_honours_the_umask_like_a_plain_write(tmp_path, umask):
    old = os.umask(umask)
    try:
        plain = tmp_path / "plain"
        plain.write_text("x")
        for i, write in enumerate(
            (
                lambda p: write_atomic(p, "x"),
                lambda p: write_atomic(p, b"x"),
                lambda p: _stream(p),
                lambda p: publish([(p, "x")]),
            )
        ):
            target = tmp_path / f"t{i}"
            write(target)
            assert _mode(target) == _mode(plain) == 0o666 & ~umask
    finally:
        os.umask(old)


def _stream(p: Path) -> None:
    with atomic_writer(p) as f:
        f.write("x")


def test_write_atomic_replaces_and_creates_the_parent(tmp_path):
    target = tmp_path / "a" / "b.json"
    write_atomic(target, "one\n")
    write_atomic(target, "two\n")
    assert target.read_text() == "two\n"
    assert sorted(p.name for p in target.parent.iterdir()) == ["b.json"]


def test_a_failed_replace_leaves_the_target_and_no_temp(tmp_path, monkeypatch):
    target = tmp_path / "t"
    target.write_text("old")

    def boom(*_):
        raise OSError("disk")

    monkeypatch.setattr("nix_apify.atomic.os.replace", boom)
    with pytest.raises(OSError):
        write_atomic(target, "new")
    assert target.read_text() == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["t"]


def test_an_error_inside_the_stream_leaves_the_target_and_no_temp(tmp_path):
    target = tmp_path / "rows.jsonl"
    target.write_text("old\n")
    with pytest.raises(ValueError), atomic_writer(target) as f:
        f.write("half\n")
        raise ValueError("bad row")
    assert target.read_text() == "old\n"
    assert [p.name for p in tmp_path.iterdir()] == ["rows.jsonl"]


def test_publish_check_sees_the_temps_and_can_abort_everything(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    seen = []

    def check(temps):
        seen.extend(t.read_text() for t in temps)
        raise RuntimeError("drafts disagree")

    with pytest.raises(RuntimeError):
        publish([(a, "A"), (b, "B")], check=check)
    assert seen == ["A", "B"]
    assert list(tmp_path.iterdir()) == []


def test_publish_replaces_in_order_so_the_last_is_the_commit_marker(tmp_path, monkeypatch):
    order = []
    real = os.replace
    monkeypatch.setattr("nix_apify.atomic.os.replace", lambda s, d: (order.append(Path(d).name), real(s, d)))
    publish([(tmp_path / "rows", "r"), (tmp_path / "marker", "m")])
    assert order == ["rows", "marker"]


def test_no_module_hand_rolls_an_atomic_write():
    """One source: os.replace and tempfile.mkstemp appear only in atomic.py (fleet canon review, 2026-12-29)."""
    pattern = re.compile(r"\bos\.replace\(|\bmkstemp\(")
    offenders = [
        f"{p.name}:{n}"
        for p in sorted(SRC.glob("*.py"))
        if p.name != "atomic.py"
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line)
    ]
    assert offenders == []
