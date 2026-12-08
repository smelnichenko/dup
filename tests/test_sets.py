"""`report`: one folder to keep, the folders equal to it and its subsets, counting every copy."""

import hashlib
import os
import shutil
from collections import Counter
from pathlib import Path

import pytest

from conftest import blob, make_project, write
from dup import report


def collections(pipeline, min_size=0):
    conn = pipeline.conn()
    try:
        return report.build(conn, min_size=min_size)
    finally:
        conn.close()


def rel(path, base):
    return os.path.relpath(os.fsdecode(path), base)


def names(base, members):
    return sorted(rel(m.path, base) for m in members)


def content(folder):
    """The folder's non-empty files as a multiset of contents, read from the disk."""
    found = Counter()
    for root, _, files in os.walk(folder):
        for name in files:
            data = Path(root, name).read_bytes()
            if data:
                found[hashlib.sha256(data).digest()] += 1
    return found


def test_a_folder_is_equal_to_one_and_a_superset_of_another(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    for n in range(6):
        write(base / "keep" / f"f{n}", blob(n, 4000 + n))
        write(base / "same" / "moved" / f"renamed{n}", blob(n, 4000 + n))
    for n in range(4):
        write(base / "part" / f"g{n}", blob(n, 4000 + n))
    write(base / "other" / "x", blob(50, 9000))
    pipeline.all(str(base), hash_all=True)
    rep = collections(pipeline)
    (c,) = rep.collections
    assert os.fsdecode(c.path) == str(base / "keep") and c.files == 6
    assert names(base, c.equals) == ["same/moved"] and names(base, c.subsets) == ["part"]
    assert c.subsets[0].lacks == 2 and c.equals[0].lacks == 0
    assert c.freed == c.equals[0].alloc + c.subsets[0].alloc == rep.total_freed
    capsys.readouterr()
    assert pipeline.run("report", "--min-size", "0") == 0
    out = capsys.readouterr().out
    headers = [
        [cell.strip() for cell in line.split("│")[1:-1]]
        for line in out.splitlines()
        if "│" in line and "Size" in line
    ]
    assert headers == [list(report.IDENTICAL), list(report.CONTAINED)]
    assert out.index("same/moved") < out.index("Contained in") < out.index("part")
    assert " could be freed\n2 folders\n" in out
    assert [r.path for r in rep.rows] == [c.equals[0].path, c.subsets[0].path]
    assert all(r.also_in == c.path for r in rep.rows)


def test_limit_counts_rows(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    for n in range(4):
        write(base / "keep" / f"f{n}", blob(n, 4000 + n))
        write(base / "one" / f"f{n}", blob(n, 4000 + n))
    for n in range(3):
        write(base / "two" / f"f{n}", blob(n, 4000 + n))
    pipeline.all(str(base), hash_all=True)
    conn = pipeline.conn()
    try:
        rep = report.build(conn, min_size=0, limit=1)
    finally:
        conn.close()
    assert len(rep.rows) == 1 and rep.total_rows == 2
    capsys.readouterr()
    assert pipeline.run("report", "--min-size", "0", "--limit", "1") == 0
    assert "\ntop 1 of 2 folders\n" in capsys.readouterr().out


def test_every_copy_counts(tmp_path, pipeline):
    """`twice` holds one content two times, `once` a single time. With the copies collapsed
    they would be equal. They aren't: only `once` can go."""
    base = tmp_path / "pool"
    write(base / "twice" / "a", blob(1, 5000))
    write(base / "twice" / "a again", blob(1, 5000))
    write(base / "twice" / "b", blob(2, 6000))
    write(base / "once" / "a", blob(1, 5000))
    write(base / "once" / "b", blob(2, 6000))
    pipeline.all(str(base), hash_all=True)
    (c,) = collections(pipeline).collections
    assert names(base, [c]) == ["twice"] and c.equals == []
    assert names(base, c.subsets) == ["once"] and c.subsets[0].lacks == 1


def test_folders_that_each_hold_something_of_their_own_are_not_listed(tmp_path, pipeline):
    base = tmp_path / "pool"
    for n in range(3):
        write(base / "a" / f"f{n}", blob(n, 5000 + n))
        write(base / "b" / f"f{n}", blob(n, 5000 + n))
    write(base / "a" / "only here", blob(10, 7000))
    write(base / "b" / "only there", blob(11, 7001))
    pipeline.all(str(base), hash_all=True)
    rep = collections(pipeline)
    assert rep.collections == [] and rep.small_collections == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_a_folder_with_something_unreadable_is_never_a_subset(tmp_path, pipeline):
    base = tmp_path / "pool"
    for n in range(3):
        write(base / "big" / f"f{n}", blob(n, 5000 + n))
        write(base / "part" / f"f{n}", blob(n, 5000 + n))
    write(base / "big" / "more", blob(9, 8000))
    write(base / "part" / "locked" / "unknown", blob(1, 5001))
    os.chmod(base / "part" / "locked", 0)
    try:
        pipeline.all(str(base), hash_all=True)
    finally:
        os.chmod(base / "part" / "locked", 0o755)
    assert collections(pipeline).collections == []


def test_sub_folders_of_a_near_copy_are_listed_under_the_kept_folder(tmp_path, pipeline):
    """`near` has a file of its own and lacks another, so it is neither equal nor a subset,
    but its sub-folders are. They go under the folder that is kept anyway, not into three
    groups of their own."""
    base = tmp_path / "pool"
    for n, name in enumerate(("s1", "s2", "s3")):
        make_project(base / "main" / name, seed=10 * n)
    shutil.copytree(base / "main", base / "copy")
    shutil.copytree(base / "main", base / "near")
    write(base / "near" / "only here", blob(99, 12_345))
    os.remove(base / "near" / "s1" / "readme.txt")
    pipeline.all(str(base), hash_all=True)
    (c,) = collections(pipeline).collections
    assert names(base, [c]) == ["copy"] or names(base, [c]) == ["main"]
    assert len(c.equals) == 1
    assert names(base, c.subsets) == ["near/s1", "near/s2", "near/s3"]


def test_what_is_listed_is_true_on_disk_and_leaves_the_kept_folders_whole(tmp_path, pipeline):
    base = tmp_path / "pool"
    make_project(base / "A" / "p1", seed=1)
    make_project(base / "A" / "p2", seed=2)
    write(base / "A" / "extra", blob(7, 9000))
    shutil.copytree(base / "A", base / "B")
    os.remove(base / "B" / "extra")
    shutil.copytree(base / "A" / "p1", base / "C" / "deep" / "p1 again")
    write(base / "C" / "own", blob(8, 9100))
    shutil.copytree(base / "A", base / "D")
    write(base / "D" / "newest", blob(9, 9200))
    shutil.copytree(base / "A" / "p2", base / "E" / "p2")
    shutil.copytree(base / "A" / "p2", base / "E" / "p2 twice")
    pipeline.all(str(base), hash_all=True)
    rep = collections(pipeline)

    kept = {c.path for c in rep.collections}
    gone = [m.path for c in rep.collections for m in c.equals + c.subsets]
    assert len(gone) == len(set(gone))
    for g in gone:
        for other in [*kept, *(x for x in gone if x != g)]:
            assert g != other and not g.startswith(other + b"/")
        assert not any(k.startswith(g + b"/") for k in kept)
    for c in rep.collections:
        whole = content(os.fsdecode(c.path))
        for m in c.equals:
            assert content(os.fsdecode(m.path)) == whole and m.lacks == 0
        for m in c.subsets:
            part = content(os.fsdecode(m.path))
            assert not part - whole and m.lacks == sum((whole - part).values()) > 0

    listed = {os.path.relpath(os.fsdecode(g), base) for g in gone}
    assert {"A", "B", "C/deep/p1 again"} <= listed
    assert [os.path.relpath(os.fsdecode(c.path), base) for c in rep.collections][0] == "D"


def test_hardlinked_copies_are_counted_not_listed(tmp_path, pipeline):
    base = tmp_path / "pool"
    make_project(base / "a")
    shutil.copytree(base / "a", base / "b", copy_function=os.link)
    pipeline.all(str(base), hash_all=True)
    rep = collections(pipeline)
    assert rep.collections == [] and rep.small_collections >= 1


def test_without_hash_all_the_report_says_a_subset_can_be_missed(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    for n in range(3):
        write(base / "big" / f"f{n}", blob(n, 5000))
        write(base / "part" / f"f{n}", blob(n, 5000))
    write(base / "big" / "more", blob(9, 5000))
    pipeline.all(str(base))
    capsys.readouterr()
    assert pipeline.run("report", "--min-size", "0") == 0
    assert "`dup hash --all` reads them" in capsys.readouterr().out


def test_a_folder_under_the_size_limit_is_counted_not_listed(tmp_path, pipeline, capsys):
    """Twelve copies of a small folder free more than the limit together. Each is still
    smaller than the limit, so none is a row."""
    base = tmp_path / "pool"
    write(base / "big" / "data", blob(1, 600_000))
    write(base / "big copy" / "data", blob(1, 600_000))
    for n in range(13):
        write(base / f"small {n:02}" / "data", blob(2, 60_000))
    pipeline.all(str(base), hash_all=True)
    rep = collections(pipeline, min_size=300_000)
    assert names(base, [r for r in rep.rows]) == ["big copy"]
    assert rep.small_rows == 12 and rep.small_bytes == sum([61_440] * 12)
    assert rep.total_freed == rep.rows[0].alloc
    capsys.readouterr()
    assert pipeline.run("report", "--min-size", "300K") == 0
    out = capsys.readouterr().out
    assert "\n1 folder · 12 more under 300.0 KiB (720.0 KiB) not listed\n" in out
    assert "small" not in out


def almost_pool(base):
    """`main` and `copy` are identical. `near` is `main` less one file, with one small file
    of its own."""
    for n, name in enumerate(("s1", "s2", "s3")):
        make_project(base / "main" / name, seed=10 * n)
    shutil.copytree(base / "main", base / "copy")
    shutil.copytree(base / "main", base / "near")
    os.remove(base / "near" / "s1" / "readme.txt")
    write(base / "near" / "s2" / "only here.txt", blob(99, 900))


def test_a_folder_that_one_file_keeps_from_being_contained_is_almost(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    almost_pool(base)
    pipeline.all(str(base), hash_all=True)
    rep = collections(pipeline)
    (n,) = rep.almost
    assert rel(n.path, base) == "near" and rel(n.inside, base) in ("main", "copy")
    assert n.strays == 1 and n.stray_bytes == 900
    assert [rel(path, base) for path, _ in n.names] == ["near/s2/only here.txt"]

    whole, part = content(os.fsdecode(n.inside)), content(os.fsdecode(n.path))
    assert sum((part - whole).values()) == n.strays

    kept = {r.also_in for r in rep.rows} | {n.inside}
    gone = {r.path for r in rep.rows} | {n.path}
    for g in gone:
        assert g not in kept
        assert not any(g.startswith(k + b"/") or k.startswith(g + b"/") for k in kept)

    listed = sum(r.alloc for r in rep.rows if r.path.startswith(n.path + b"/"))
    assert n.extra == n.alloc - listed == rep.almost_extra

    capsys.readouterr()
    assert pipeline.run("report", "--min-size", "0") == 0
    out = capsys.readouterr().out
    header = [line for line in out.splitlines() if "Almost contained in" in line]
    assert [cell.strip() for cell in header[0].split("│")[1:5]] == list(report.ALMOST)
    assert "1 file (900 B):" in out and os.path.join("s2", "only here.txt") in out
    assert "1 more folder can go except the files named" in out


def test_too_many_or_too_big_files_in_the_way_is_not_almost(tmp_path, pipeline):
    """`near` now has 200 KB of its own, far more than 1% of it. Its sub-folder with the one
    small stray file still qualifies by itself."""
    base = tmp_path / "pool"
    almost_pool(base)
    write(base / "near" / "s1" / "big of its own.bin", blob(98, 200_000))
    pipeline.all(str(base), hash_all=True)
    assert [rel(n.path, base) for n in collections(pipeline).almost] == ["near/s2"]


def test_the_page_and_the_csv_list_almost_rows(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    almost_pool(base)
    pipeline.all(str(base), hash_all=True)
    conn = pipeline.conn()
    try:
        page = report.render_html(report.build(conn, min_size=0))
    finally:
        conn.close()
    assert "<th>Almost contained in</th><th>Except</th>" in page and "only here.txt" in page
    capsys.readouterr()
    assert pipeline.run("report", "--format", "csv", "--min-size", "0") == 0
    rows = [line.split(",") for line in capsys.readouterr().out.strip().splitlines()]
    assert [row[3] for row in rows[1:]].count("almost") == 1
    assert next(row for row in rows if row[3] == "almost")[-1] == "1"


def test_identical_folders_are_one_row(tmp_path, pipeline, capsys):
    """Three identical folders are one set with one size, not two rows that repeat the third."""
    base = tmp_path / "pool"
    make_project(base / "a")
    shutil.copytree(base / "a", base / "second copy")
    shutil.copytree(base / "a", base / "third copy")
    pipeline.all(str(base), hash_all=True)
    rep = collections(pipeline)
    assert names(base, rep.rows) == ["second copy", "third copy"]
    capsys.readouterr()
    assert pipeline.run("report", "--min-size", "0") == 0
    out = capsys.readouterr().out
    grid = [line for line in out.splitlines() if line.startswith("│")]
    cells = [[cell.strip() for cell in line.split("│")[1:3]] for line in grid[1:]]
    assert [c[0] for c in cells] == ["a", "second copy", "third copy"]
    assert cells[0][1].endswith("KiB") and [c[1] for c in cells[1:]] == ["", ""]
    assert sum(line.startswith("├") for line in out.splitlines()) == 1
    assert " could be freed\n2 folders\n" in out

    conn = pipeline.conn()
    try:
        page = report.render_html(report.build(conn, min_size=0))
    finally:
        conn.close()
    assert "<th>Identical folders</th>" in page and "rowspan" not in page
    assert page.count('<div class="path">') == 3


def test_an_identical_copy_wins_over_a_folder_that_wraps_another_copy(tmp_path, pipeline):
    """`pack` is the third copy plus one small file, so it holds everything the copies hold.
    The copies are still three identical folders; they aren't "contained in pack"."""
    base = tmp_path / "pool"
    make_project(base / "one")
    shutil.copytree(base / "one", base / "two")
    shutil.copytree(base / "one", base / "pack" / "three")
    write(base / "pack" / "note.txt", blob(77, 500))
    pipeline.all(str(base), hash_all=True)
    rep = collections(pipeline)
    assert [(rel(r.path, base), rel(r.also_in, base), r.lacks) for r in rep.rows] == [
        ("pack/three", "one", 0),
        ("two", "one", 0),
    ]
    (n,) = rep.almost
    assert (rel(n.path, base), rel(n.inside, base), n.strays) == ("pack", "one", 1)
