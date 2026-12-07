"""`scan --exclude`: names left out of a scan, saved with the input."""

import os

import pytest

from conftest import blob, write
from dup import DupError, inputs, scan, store
from dup.inputs import Disks


def tree(base):
    write(base / "keep" / "a.txt", blob(1, 3000))
    write(base / "keep" / "notes.tmp", blob(2, 3000))
    write(base / "keep" / "cache" / "deep" / "x", blob(3, 3000))
    write(base / "cache" / "y", blob(4, 3000))
    write(base / "other" / "sub" / "cache", blob(5, 3000))
    write(base / "cached" / "z", blob(6, 3000))
    return base


def paths(db, base):
    conn = store.connect(db)
    try:
        rows = conn.execute("SELECT path FROM entries WHERE kind = 'f'").fetchall()
    finally:
        conn.close()
    return sorted(os.path.relpath(os.fsdecode(p), base) for (p,) in rows)


def test_a_name_is_left_out_at_any_depth_with_everything_below(tmp_path, pipeline):
    base = tree(tmp_path / "pool")
    assert pipeline.run("scan", str(base), "--exclude", "cache", "--progress", "0") == 0
    assert paths(pipeline.db, base) == ["cached/z", "keep/a.txt", "keep/notes.tmp"]


def test_wildcards_and_several_patterns(tmp_path, pipeline):
    base = tree(tmp_path / "pool")
    args = ["--exclude", "*.tmp", "--exclude", "cache*", "--progress", "0"]
    assert pipeline.run("scan", str(base), *args) == 0
    assert paths(pipeline.db, base) == ["keep/a.txt"]


def test_the_folder_scanned_is_never_excluded_itself(tmp_path, pipeline):
    base = tree(tmp_path / "pool")
    assert pipeline.run("scan", str(base / "cache"), "--exclude", "cache", "--progress", "0") == 0
    assert paths(pipeline.db, base) == ["cache/y"]


def test_patterns_are_saved_with_the_input(tmp_path, pipeline, capsys):
    base = tree(tmp_path / "pool")
    assert pipeline.run("scan", str(base), "--exclude", "cache", "--progress", "0") == 0
    write(base / "new" / "cache" / "late", blob(7, 3000))
    write(base / "new" / "file", blob(8, 3000))

    assert pipeline.run("scan", str(base), "--progress", "0") == 0
    assert "new/cache/late" not in paths(pipeline.db, base)
    assert pipeline.run("scan", "--all", "--progress", "0") == 0
    assert "new/cache/late" not in paths(pipeline.db, base)
    capsys.readouterr()
    assert pipeline.run("status") == 0
    assert "excluding cache" in capsys.readouterr().out

    assert pipeline.run("scan", str(base), "--exclude", "*.tmp", "--progress", "0") == 0
    found = paths(pipeline.db, base)
    assert "new/cache/late" in found and "keep/notes.tmp" not in found

    assert pipeline.run("scan", str(base), "--no-exclude", "--progress", "0") == 0
    assert "keep/notes.tmp" in paths(pipeline.db, base)
    capsys.readouterr()
    assert pipeline.run("status") == 0
    assert "excluding" not in capsys.readouterr().out


def test_an_interrupted_scan_keeps_its_patterns(tmp_path, monkeypatch):
    base = tree(tmp_path / "pool")
    db = tmp_path / "index.duckdb"
    monkeypatch.setattr(scan, "CHECKPOINT_EVERY", 0.0)
    original = scan._Scanner.listed
    calls = []

    def listed(self, item, error):
        calls.append(item)
        if len(calls) > 2:
            raise KeyboardInterrupt
        return original(self, item, error)

    def run(excludes, **kw):
        conn = store.connect(db, create=True)
        try:
            inp = inputs.plain(base, Disks())
            inp = inputs.Input(inp.path, inp.mounted, excludes)
            return scan.scan(conn, [inp], progress=0, cores=1, **kw)
        finally:
            conn.close()

    monkeypatch.setattr(scan._Scanner, "listed", listed)
    with pytest.raises(KeyboardInterrupt):
        run((b"cache",))
    monkeypatch.setattr(scan._Scanner, "listed", original)

    with pytest.raises(DupError, match="started with other exclude patterns"):
        run((b"*.tmp",))
    (stats,) = run(None)
    assert stats.resumed
    assert paths(db, base) == ["cached/z", "keep/a.txt", "keep/notes.tmp"]

    (stats,) = run((b"*.tmp",), restart=True)
    assert "keep/notes.tmp" not in paths(db, base) and "cache/y" in paths(db, base)


def test_patterns_that_cannot_match_a_name_are_refused(tmp_path, pipeline, capsys):
    base = tree(tmp_path / "pool")
    assert pipeline.run("scan", str(base), "--exclude", "keep/cache", "--progress", "0") == 2
    assert "can't be empty or contain '/'" in capsys.readouterr().err
    assert pipeline.run("scan", str(base), "--progress", "0") == 0
    assert pipeline.run("scan", "--all", "--exclude", "cache", "--progress", "0") == 2
    assert "apply to the folders named" in capsys.readouterr().err
