"""`diff` and `common`: what one set of folders has that another lacks, and what both have."""

import json
import os
import shutil

import pytest

from conftest import blob, write
from dup import DupError, diff


def files(base, seed, n, size=20_000):
    for i in range(n):
        write(base / f"f{seed}_{i}.bin", blob(seed * 100 + i, size + i))


def run(pipeline, a, b=None, **kw):
    conn = pipeline.conn()
    try:
        return diff.build(
            conn,
            [str(x) for x in a],
            [str(x) for x in b] if b else None,
            min_size=kw.pop("min_size", 0),
            progress=0,
            **kw,
        )
    finally:
        conn.close()


def items(rep, base):
    return [(i.what, os.path.relpath(os.fsdecode(i.path), base), i.files) for i in rep.items]


def test_a_renamed_and_rearranged_copy_counts_as_there(tmp_path, pipeline):
    a, b = tmp_path / "a", tmp_path / "b"
    files(a / "photos", 1, 5)
    files(a / "docs" / "old", 2, 5)
    for n, src in enumerate(sorted(a.rglob("*.bin"))):  # every file, flat, under another name
        write(b / f"renamed{n}", src.read_bytes())
    pipeline.all(str(a), str(b), hash_all=True)
    rep = run(pipeline, [a], [b])
    assert (rep.files, rep.missing_files, rep.items) == (10, 0, [])
    assert [diff._state(t) for t in rep.top] == ["all there"] * 3  # a, a/docs, a/photos


def test_a_missing_folder_is_listed_once_and_not_opened(tmp_path, pipeline):
    a, b = tmp_path / "a", tmp_path / "b"
    files(a / "kept", 1, 4)
    files(a / "gone" / "sub" / "deep", 2, 3)
    files(a / "gone" / "other", 3, 2)
    shutil.copytree(a / "kept", b / "kept")
    pipeline.all(str(a), str(b), hash_all=True)
    rep = run(pipeline, [a], [b])
    assert items(rep, a) == [("folder", "gone", 5)]
    assert rep.missing_files == 5 and rep.missing_bytes == rep.items[0].bytes
    states = {os.path.basename(t.path): diff._state(t) for t in rep.top}
    assert states[b"gone"] == "missing" and states[b"kept"] == "all there"


def test_a_partly_missing_folder_is_opened(tmp_path, pipeline):
    a, b = tmp_path / "a", tmp_path / "b"
    files(a / "mix" / "there", 1, 3)
    files(a / "mix" / "gone", 2, 3)
    write(a / "mix" / "here.bin", blob(50, 30_000))
    write(a / "mix" / "lost.bin", blob(51, 31_000))
    shutil.copytree(a / "mix" / "there", b / "x")
    write(b / "y.bin", blob(50, 30_000))
    pipeline.all(str(a), str(b), hash_all=True)
    rep = run(pipeline, [a], [b])
    assert sorted(items(rep, a)) == [("file", "mix/lost.bin", 1), ("folder", "mix/gone", 3)]
    assert sum(i.bytes for i in rep.items) == rep.missing_bytes  # each missing file once


def test_same_size_but_other_content_is_missing(tmp_path, pipeline):
    a, b = tmp_path / "a", tmp_path / "b"
    write(a / "same.bin", blob(1, 200_000))
    write(a / "other.bin", blob(2, 200_000))
    write(b / "copy.bin", blob(1, 200_000))
    write(b / "lookalike.bin", blob(3, 200_000))  # the size of both, the content of neither
    pipeline.all(str(a), str(b), hash_all=True)
    assert items(run(pipeline, [a], [b]), a) == [("file", "other.bin", 1)]


def test_small_missing_files_are_summed_per_folder(tmp_path, pipeline):
    a, b = tmp_path / "a", tmp_path / "b"
    files(a / "d", 1, 6, size=1_000)
    write(a / "d" / "big.bin", blob(9, 80_000))
    write(a / "d" / "there.bin", blob(8, 70_000))
    write(b / "there.bin", blob(8, 70_000))
    pipeline.all(str(a), str(b), hash_all=True)
    rep = run(pipeline, [a], [b], min_size=5_000)
    assert items(rep, a) == [("file", "d/big.bin", 1), ("files", "d", 6)]
    rep = run(pipeline, [a], [b], min_size=50_000)  # the six together are below this too
    assert items(rep, a) == [("file", "d/big.bin", 1)]
    assert (rep.smaller_items, rep.smaller_bytes) == (1, sum(1_000 + i for i in range(6)))


def test_duplicates_inside_either_side_change_nothing(tmp_path, pipeline):
    a, b = tmp_path / "a", tmp_path / "b"
    files(a / "one", 1, 3)
    shutil.copytree(a / "one", a / "one-again")  # missing twice, the same content
    files(a / "two", 2, 3)
    shutil.copytree(a / "two", b / "two")
    shutil.copytree(a / "two", b / "two-again")
    pipeline.all(str(a), str(b), hash_all=True)
    rep = run(pipeline, [a], [b])
    assert sorted(items(rep, a)) == [("folder", "one", 3), ("folder", "one-again", 3)]
    assert rep.missing_once * 2 == rep.missing_bytes


def test_without_against_it_lists_what_exists_nowhere_else(tmp_path, pipeline):
    a, c = tmp_path / "a", tmp_path / "c"
    files(a / "shared", 1, 3)
    files(a / "only-here", 2, 3)
    shutil.copytree(a / "shared", c / "elsewhere")
    pipeline.all(str(a), str(c), hash_all=True)
    rep = run(pipeline, [a])
    assert rep.b is None and items(rep, a) == [("folder", "only-here", 3)]


def test_sides_can_be_folders_inside_one_input_and_hardlinks_count(tmp_path, pipeline):
    base = tmp_path / "pool"
    files(base / "new" / "docs", 1, 3)
    write(base / "new" / "linked.bin", blob(7, 12_345))  # no other file has this size
    (base / "old").mkdir()
    os.link(base / "new" / "linked.bin", base / "old" / "linked.bin")
    pipeline.all(str(base), hash_all=True)
    rep = run(pipeline, [base / "new"], [base / "old"])
    assert items(rep, base) == [("folder", "new/docs", 3)]  # the hardlink is there


def test_depth_stops_the_opening_of_folders(tmp_path, pipeline):
    a, b = tmp_path / "a", tmp_path / "b"
    files(a / "p" / "q" / "there", 1, 2)
    files(a / "p" / "q" / "gone", 2, 2)
    shutil.copytree(a / "p" / "q" / "there", b / "t")
    pipeline.all(str(a), str(b), hash_all=True)
    assert items(run(pipeline, [a], [b]), a) == [("folder", "p/q/gone", 2)]
    assert items(run(pipeline, [a], [b], depth=1), a) == [("partly", "p", 2)]


def test_it_needs_hash_all_and_force_never_calls_a_missing_file_there(tmp_path, pipeline):
    a, b = tmp_path / "a", tmp_path / "b"
    files(a / "gone", 1, 3)
    write(a / "single.bin", blob(5, 40_000))
    write(b / "elsewhere" / "single-copy.bin", blob(5, 40_000))
    write(b / "lookalike.bin", blob(6, 20_000))  # the size of a file in a/gone
    pipeline.all(str(a), str(b))  # the default scope: no folder here could be a duplicate
    with pytest.raises(DupError, match="hash --all"):
        run(pipeline, [a], [b])
    rep = run(pipeline, [a], [b], force=True)
    assert rep.forced and rep.missing_files == 4  # single.bin too: undecided counts as missing
    assert pipeline.run("hash", "--all", "--progress", "0") == 0
    rep = run(pipeline, [a], [b])
    assert not rep.forced and items(rep, a) == [("folder", "gone", 3)]


def test_wrong_folders_are_refused(tmp_path, pipeline):
    a, b = tmp_path / "a", tmp_path / "b"
    files(a / "x", 1, 2)
    files(b, 2, 2)
    pipeline.all(str(a), str(b), hash_all=True)
    with pytest.raises(DupError, match="isn't a scanned folder"):
        run(pipeline, [tmp_path / "nowhere"], [b])
    with pytest.raises(DupError, match="overlap"):
        run(pipeline, [a], [a / "x"])
    with pytest.raises(DupError, match="is inside"):
        run(pipeline, [a, a / "x"], [b])


def test_cli_diff(tmp_path, pipeline, capsys):
    a, b = tmp_path / "a", tmp_path / "b"
    files(a / "kept", 1, 2)
    files(a / "gone", 2, 2)
    shutil.copytree(a / "kept", b / "k")
    pipeline.all(str(a), str(b), hash_all=True)
    capsys.readouterr()
    assert pipeline.run("diff", str(a), "--against", str(b), "--min-size", "0") == 0
    out = capsys.readouterr().out
    assert "Missing, biggest first" in out and f"folder  {a / 'gone'} (2 files)" in out
    assert pipeline.run("diff", str(b), "--against", str(a), "--progress", "0") == 0
    assert "Nothing is missing." in capsys.readouterr().out
    assert pipeline.run("diff", str(a), "--against", str(b), "--format", "json") == 0
    data = json.loads(capsys.readouterr().out)  # the default --min-size sums small parts up
    assert data["missing_files"] == 2 and data["items"] == [] and data["smaller_items"] == 1
    assert (
        pipeline.run("diff", str(a), "--against", str(b), "--format", "json", "--min-size", "0")
        == 0
    )
    assert json.loads(capsys.readouterr().out)["items"][0]["what"] == "folder"


def test_hash_everything_is_enough_for_diff(tmp_path, pipeline):
    a, b = tmp_path / "a", tmp_path / "b"
    files(a / "kept", 1, 2)
    files(a / "gone", 2, 2)
    shutil.copytree(a / "kept", b / "k")
    assert pipeline.run("scan", str(a), str(b), "--progress", "0") == 0
    assert pipeline.run("hash", "--everything", "--progress", "0") == 0
    assert items(run(pipeline, [a], [b]), a) == [("folder", "gone", 2)]


def test_common_lists_the_intersection_the_same_way(tmp_path, pipeline, capsys):
    """Missing and common split A: every file of A is in exactly one of the two answers."""
    a, b = tmp_path / "a", tmp_path / "b"
    files(a / "mix" / "there", 1, 3)
    files(a / "mix" / "gone", 2, 3)
    write(a / "mix" / "here.bin", blob(50, 30_000))
    write(a / "mix" / "lost.bin", blob(51, 31_000))
    files(a / "whole", 3, 4)
    shutil.copytree(a / "mix" / "there", b / "x")
    shutil.copytree(a / "whole", b / "deep" / "w")
    write(b / "y.bin", blob(50, 30_000))
    pipeline.all(str(a), str(b), hash_all=True)
    both = run(pipeline, [a], [b], show="common")
    assert sorted(items(both, a)) == [
        ("file", "mix/here.bin", 1),
        ("folder", "mix/there", 3),
        ("folder", "whole", 4),
    ]
    missing = run(pipeline, [a], [b])
    assert sum(i.bytes for i in both.items) == both.there_bytes
    assert both.there_bytes + missing.missing_bytes == both.bytes
    assert both.there_files + missing.missing_files == both.files == 12

    capsys.readouterr()
    assert pipeline.run("common", str(a), "--with", str(b), "--min-size", "0") == 0
    out = capsys.readouterr().out
    assert "In both, biggest first" in out and f"folder  {a / 'whole'} (4 files)" in out
    assert pipeline.run("common", str(a / "mix" / "gone"), "--against", str(b)) == 0
    assert "Nothing is there." in capsys.readouterr().out


def test_by_size_previews_what_is_certainly_missing_without_any_hash(tmp_path, pipeline, capsys):
    a, b = tmp_path / "a", tmp_path / "b"
    files(a / "kept", 1, 3)
    files(a / "gone", 2, 3, size=50_000)  # sizes nothing in b has
    write(a / "lookalike.bin", blob(8, 77_000))
    shutil.copytree(a / "kept", b / "k")
    write(b / "other.bin", blob(9, 77_000))  # the size of lookalike.bin, other content
    assert pipeline.run("scan", str(a), str(b), "--progress", "0") == 0  # no hash at all
    preview = run(pipeline, [a], [b], by_size=True)
    assert preview.by_size and items(preview, a) == [("folder", "gone", 3)]
    assert diff._state(preview.top[0], True).startswith("at least")

    assert pipeline.run("hash", "--all", "--progress", "0") == 0
    exact = run(pipeline, [a], [b])
    assert sorted(items(exact, a)) == [("file", "lookalike.bin", 1), ("folder", "gone", 3)]
    assert preview.missing_bytes < exact.missing_bytes  # the preview never claims too much

    capsys.readouterr()
    assert pipeline.run("diff", str(a), "--against", str(b), "--by-size", "--min-size", "0") == 0
    out = capsys.readouterr().out
    assert "PREVIEW BY SIZE" in out and "Certainly missing, biggest first" in out


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_what_could_not_be_read_is_never_called_there(tmp_path, pipeline, capsys):
    """A folder the scan couldn't list holds files nobody knows about. `diff` used to call it
    "empty", its parent "all there", and close with "Nothing is missing."."""
    a, b = tmp_path / "a", tmp_path / "b"
    files(a / "open", 1, 2)
    files(a / "locked", 2, 2)
    shutil.copytree(a / "open", b / "open")
    os.chmod(a / "locked", 0)
    try:
        pipeline.all(str(a), str(b), hash_all=True)
    finally:
        os.chmod(a / "locked", 0o755)
    rep = run(pipeline, [a], [b])
    assert rep.missing_files == 0 and rep.undecided == 1
    states = {os.path.basename(t.path): diff._state(t) for t in rep.top}
    assert states[b"locked"] == "1 unreadable" and states[b"open"] == "all there"
    assert states[b"a"] == "the rest is there, 1 unreadable"
    capsys.readouterr()
    assert pipeline.run("diff", str(a), "--against", str(b), "--min-size", "0") == 0
    out = capsys.readouterr().out
    assert "Nothing is missing." not in out and "couldn't be read" in out


def test_by_size_never_says_nothing_is_missing(tmp_path, pipeline, capsys):
    a, b = tmp_path / "a", tmp_path / "b"
    write(a / "x.bin", blob(1, 40_000))
    write(b / "y.bin", blob(2, 40_000))  # the same size, other content
    assert pipeline.run("scan", str(a), str(b), "--progress", "0") == 0
    capsys.readouterr()
    assert pipeline.run("diff", str(a), "--against", str(b), "--by-size") == 0
    out = capsys.readouterr().out
    assert "Nothing is certainly missing" in out and "Nothing is missing." not in out


def test_top_folders_stay_under_their_own_set_folder(tmp_path, pipeline):
    """`backup-2019` sorts between `backup` and `backup/x` byte by byte; the table must not."""
    base = tmp_path / "pool"
    files(base / "backup" / "x", 1, 2)
    files(base / "backup-2019" / "y", 2, 2)
    files(base / "other", 3, 2)
    pipeline.all(str(base), hash_all=True)
    rep = run(pipeline, [base / "backup", base / "backup-2019"], [base / "other"])
    assert [os.path.relpath(os.fsdecode(t.path), base) for t in rep.top] == [
        "backup", "backup/x", "backup-2019", "backup-2019/y",
    ]  # fmt: skip
