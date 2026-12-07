import os
import shutil

from conftest import blob, group_paths, make_project, write


def test_renamed_copy_is_found(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "backup1" / "proj")
    shutil.copytree(base / "backup1" / "proj", base / "old" / "proj-copy")
    (base / "old" / "proj-copy" / "readme.txt").rename(base / "old" / "proj-copy" / "README")
    write(base / "old" / "todo.txt", b"only in old")
    pipeline.all(str(base))
    rep = pipeline.report(capsys)
    assert group_paths(rep, base) == [["backup1/proj", "old/proj-copy"]]
    g = rep["groups"][0]
    assert g["files"] == 5
    assert g["freed"] > 0


def test_only_the_topmost_duplicate_is_reported(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "a" / "proj")
    shutil.copytree(base / "a", base / "b")
    write(base / "a" / "unrelated", blob(99, 123))  # a and b differ; their proj dirs don't
    pipeline.all(str(base))
    rep = pipeline.report(capsys)
    assert group_paths(rep, base) == [["a/proj", "b/proj"]]


def test_one_differing_file_breaks_the_match(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "a")
    shutil.copytree(base / "a", base / "b")
    write(base / "b" / "src" / "main.c", blob(1000, 5000))  # same size, other content
    pipeline.all(str(base))
    rep = pipeline.report(capsys)
    # Only the untouched subtrees match.
    assert group_paths(rep, base) == [["a/assets", "b/assets"], ["a/src/lib", "b/src/lib"]] or (
        sorted(group_paths(rep, base)) == [["a/assets", "b/assets"], ["a/src/lib", "b/src/lib"]]
    )


def test_empty_files_and_dirs_are_ignored(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "a")
    shutil.copytree(base / "a", base / "b")
    write(base / "b" / "empty.log", b"")
    (base / "b" / "empty_dir").mkdir()
    pipeline.all(str(base))
    assert group_paths(pipeline.report(capsys), base) == [["a", "b"]]


def test_hardlinked_copies_are_counted_but_not_listed(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "a")
    shutil.copytree(base / "a", base / "b", copy_function=os.link)
    pipeline.all(str(base))
    rep = pipeline.report(capsys)
    assert rep["groups"] == []
    assert rep["hardlinked_groups"] == 1


def test_freed_bytes_count_shared_inodes_once(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "a")
    shutil.copytree(base / "a", base / "b", copy_function=os.link)  # shares all inodes with a
    shutil.copytree(base / "a", base / "c")  # an independent copy
    pipeline.all(str(base))
    rep = pipeline.report(capsys)
    assert group_paths(rep, base) == [["a", "b", "c"]]
    g = rep["groups"][0]
    assert g["freed"] == g["alloc"]  # deleting b and c frees only c's blocks


def test_two_copies_inside_a_duplicated_parent_are_still_reported(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "a" / "x")
    shutil.copytree(base / "a" / "x", base / "a" / "x_copy")
    shutil.copytree(base / "a", base / "b")
    pipeline.all(str(base))
    rep = pipeline.report(capsys)
    groups = group_paths(rep, base)
    assert ["a", "b"] in groups
    assert ["a/x", "a/x_copy"] in groups  # b/x and b/x_copy go away with b
    inner = next(g for g in rep["groups"] if g["paths"][0].endswith("a/x"))
    assert sorted(os.path.relpath(p, base) for p in inner["covered"]) == ["b/x", "b/x_copy"]


def test_nested_copies_are_not_counted_twice(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "photos" / "2019")
    write(base / "photos" / "2020" / "x.jpg", blob(5, 150_000))
    shutil.copytree(base / "photos", base / "backup" / "Pictures")
    shutil.copytree(base / "photos" / "2019", base / "old" / "deep" / "2019-copy")
    pipeline.all(str(base))
    rep = pipeline.report(capsys)
    assert group_paths(rep, base) == [
        ["backup/Pictures", "photos"],
        ["old/deep/2019-copy", "photos/2019"],  # backup/Pictures/2019 goes with Pictures
    ]
    photos, y2019 = rep["groups"]
    assert y2019["covered"][0].endswith("backup/Pictures/2019")
    assert y2019["freed"] == y2019["alloc"]  # one extra copy, not two


def test_with_names_renamed_copy_no_longer_matches(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "a")
    shutil.copytree(base / "a", base / "b")
    (base / "b" / "readme.txt").rename(base / "b" / "README")
    pipeline.all(str(base), names=True)
    groups = group_paths(pipeline.report(capsys), base)
    assert ["a", "b"] not in groups
    assert ["a/src", "b/src"] in groups


def test_min_size_hides_small_groups(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "a")
    shutil.copytree(base / "a", base / "b")
    pipeline.all(str(base))
    assert pipeline.report(capsys, "--min-size", "10M")["groups"] == []


def test_dirsig_refuses_to_run_before_hashing(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    make_project(base / "a")
    shutil.copytree(base / "a", base / "b")
    assert pipeline.run("scan", str(base), "--progress", "0") == 0
    assert pipeline.run("dirsig") == 2
    assert "hashing isn't finished" in capsys.readouterr().err


def test_hashing_more_files_outdates_the_signatures(tmp_path, pipeline, capsys):
    """Signatures are made from hashes: a later hash run that saves results makes them stale,
    and the reports say so instead of answering from the old ones."""
    base = tmp_path / "pool"
    make_project(base / "one")
    shutil.copytree(base / "one", base / "two")
    write(base / "x" / "a.bin", blob(1, 5000))  # the same size, in folders that can't be
    write(base / "y" / "b.bin", blob(2, 5000))  # duplicates: the default scope skips them
    write(base / "y" / "c.bin", blob(3, 123))
    pipeline.all(str(base))
    assert pipeline.run("report", "--min-size", "0") == 0

    assert pipeline.run("hash", "--progress", "0") == 0  # nothing left to read: still fine
    assert pipeline.run("report", "--min-size", "0") == 0

    assert pipeline.run("hash", "--all", "--progress", "0") == 0  # reads a.bin and b.bin
    capsys.readouterr()
    assert pipeline.run("report", "--min-size", "0") == 2
    assert "files were hashed since the last one" in capsys.readouterr().err
    assert pipeline.run("status") == 0
    assert "dirsig:   needs a run (files were hashed since the last one)" in capsys.readouterr().out

    assert pipeline.run("dirsig", "--progress", "0") == 0
    rep = pipeline.report(capsys)
    assert group_paths(rep, base) == [["one", "two"]]
    assert pipeline.run("status") == 0
    assert "dirsig:   up to date" in capsys.readouterr().out


def test_a_copy_that_is_also_hardlinked_from_outside_frees_nothing(tmp_path, pipeline, capsys):
    """`snap.2` is a hardlink snapshot of `snap.1` with one more file, so it is in no group,
    but every file of `snap.1` is still linked from it. Deleting `snap.1` frees no data."""
    base = tmp_path / "pool"
    make_project(base / "a")
    shutil.copytree(base / "a", base / "snap.1")
    shutil.copytree(base / "snap.1", base / "snap.2", copy_function=os.link)
    write(base / "snap.2" / "new.txt", b"only in the second snapshot")
    pipeline.all(str(base))
    rep = pipeline.report(capsys)
    # nothing is listed as freeing space: the whole trees, and their sub-folders the same way
    assert rep["groups"] == [] and rep["hardlinked_groups"] >= 1
