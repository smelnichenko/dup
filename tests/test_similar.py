import json
import os
import random
import shutil

import pytest

from conftest import blob, write
from dup import similar


def files(base, seed, n, lo=10_000, hi=60_000):
    r = random.Random(seed)
    for i in range(n):
        write(base / f"f{seed}_{i:03d}.bin", blob(seed * 1000 + i, r.randint(lo, hi)))


def run(pipeline, base, **kw):
    pipeline.all(str(base), hash_all=True)  # similar is only exact about shares with --all
    conn = pipeline.conn()
    try:
        return similar.build(conn, min_size=kw.pop("min_size", 0), progress=0, **kw)
    finally:
        conn.close()


def rel(rep, base):
    b = os.fsencode(base)
    return [
        (os.fsdecode(os.path.relpath(p.a, b)), os.fsdecode(os.path.relpath(p.b, b)))
        for p in rep.pairs
    ]


def test_newer_backup_contains_the_older_one(tmp_path, pipeline):
    base = tmp_path / "pool"
    files(base / "backups" / "2019" / "docs", 1, 6)
    files(base / "backups" / "2019" / "photos", 2, 6)
    shutil.copytree(base / "backups" / "2019", base / "backups" / "2021")
    files(base / "backups" / "2021" / "photos", 3, 4, 100_000, 200_000)  # new in 2021
    rep = run(pipeline, base, min_share=0.8)
    assert rel(rep, base) == [("backups/2019", "backups/2021")]  # sub-folders not repeated
    p = rep.pairs[0]
    assert p.a_in_b == 1.0 and p.exact
    assert 0.2 < p.b_in_a < 0.8
    assert p.shared == p.frees > 0


def test_threshold_hides_and_shows_a_half_overlap(tmp_path, pipeline):
    base = tmp_path / "pool"
    for i in range(4):
        data = blob(100 + i, 20_000)
        write(base / "a" / f"s{i}", data)
        write(base / "b" / f"t{i}", data)  # renamed: names don't matter
        write(base / "a" / f"own{i}", blob(200 + i, 20_000))
        write(base / "b" / f"own{i}", blob(300 + i, 20_000))
    assert run(pipeline, base, min_share=0.8).pairs == []
    rep = run(pipeline, base, min_share=0.4)
    assert len(rep.pairs) == 1
    assert rep.pairs[0].a_in_b == rep.pairs[0].b_in_a == 0.5


def test_exact_duplicates_and_coarser_restatements_are_left_to_report(tmp_path, pipeline):
    base = tmp_path / "pool"
    files(base / "share" / "photos", 4, 8)
    shutil.copytree(base / "share" / "photos", base / "laptop" / "Pictures")
    files(base / "laptop" / "Music", 5, 8)
    files(base / "share" / "docs", 6, 3)
    assert run(pipeline, base, min_share=0.8).pairs == []  # not "photos is in laptop"


def test_the_most_specific_container_wins(tmp_path, pipeline):
    base = tmp_path / "pool"
    files(base / "share" / "photos", 7, 8)
    shutil.copytree(base / "share" / "photos", base / "laptop" / "Pictures")
    files(base / "laptop" / "Pictures", 8, 3)  # Pictures holds photos plus more
    files(base / "laptop" / "Music", 9, 8)
    files(base / "share" / "docs", 10, 3)
    rep = run(pipeline, base, min_share=0.8)
    assert rel(rep, base) == [("share/photos", "laptop/Pictures")]


def test_hardlinked_copies_free_little(tmp_path, pipeline):
    base = tmp_path / "pool"
    files(base / "snap.0", 11, 10)
    shutil.copytree(base / "snap.0", base / "snap.1", copy_function=os.link)
    files(base / "snap.1", 12, 2, 5_000, 6_000)  # a few new files
    files(base / "snap.0", 13, 2, 7_000, 8_000)
    rep = run(pipeline, base, min_share=0.8)
    assert len(rep.pairs) == 1
    p = rep.pairs[0]
    assert p.a_in_b > 0.8 and p.frees < 0.1 * p.shared


def test_big_folders_are_estimated_from_a_sample(tmp_path, pipeline):
    base = tmp_path / "pool"
    r = random.Random(42)
    sizes = [r.randint(1_000, 50_000) for _ in range(200)]
    in_b = 0
    for i, size in enumerate(sizes):
        data = blob(5000 + i, size)
        write(base / "a" / f"f{i}", data)
        if r.random() < 0.6:
            write(base / "b" / f"g{i}", data)
            in_b += size
    files(base / "b", 14, 20)
    truth = in_b / sum(sizes)
    rep = run(pipeline, base, min_share=0.3, k=64)
    # The pair leads with whichever direction shares more (estimated) bytes; here the two are
    # close, so read A's share from whichever side A is on.
    p = next(p for p in rep.pairs if {p.a[-2:], p.b[-2:]} == {b"/a", b"/b"})
    share, exact = (p.a_in_b, p.exact) if p.a.endswith(b"/a") else (p.b_in_a, p.b_exact)
    assert not exact
    assert abs(share - truth) < 0.15, (share, truth)


def test_cli_similar(tmp_path, pipeline, capsys):
    base = tmp_path / "pool"
    files(base / "old", 15, 6)
    shutil.copytree(base / "old", base / "new")
    files(base / "new", 16, 2)
    pipeline.all(str(base), hash_all=True)
    capsys.readouterr()
    assert pipeline.run("similar", "--min-size", "0", "--progress", "0") == 0
    out = capsys.readouterr().out
    assert "100% is in " + str(base / "new") in out
    assert pipeline.run("similar", "--min-size", "0", "--format", "json", "--progress", "0") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["pairs"][0]["a"].endswith("/old") and data["pairs"][0]["a_in_b"] == 1.0
    with pytest.raises(SystemExit):
        pipeline.run("similar", "--min-share", "150")


def test_reverse_of_a_covered_child_pair_is_not_listed(tmp_path, pipeline):
    """2019 is inside 2021, so 2021/photos-in-2019/photos adds nothing, either way round."""
    base = tmp_path / "pool"
    files(base / "2019" / "photos", 17, 8)
    files(base / "2019" / "docs", 18, 8)
    shutil.copytree(base / "2019", base / "2021")
    files(base / "2021" / "photos", 19, 2, 2_000, 4_000)  # photos grew a little
    rep = run(pipeline, base, min_share=0.8)
    assert rel(rep, base) == [("2019", "2021")]


@pytest.mark.parametrize("small, big", [("2019", "2021"), ("b", "a"), ("old", "new"),
                                        ("x", "y"), ("copy", "orig"), ("m", "n")])  # fmt: skip
def test_the_fuller_share_leads_whatever_order_the_folders_are_listed_in(
    tmp_path, pipeline, small, big
):
    """Both directions qualify and share the same bytes. Which folder a filesystem lists
    first depends on the names and the filesystem, so several names are tried."""
    base = tmp_path / "pool"
    files(base / small, 21, 12)
    shutil.copytree(base / small, base / big)
    files(base / big, 22, 2, 2_000, 4_000)
    rep = run(pipeline, base, min_share=0.8)
    assert rel(rep, base) == [(small, big)]
    assert rep.pairs[0].a_in_b == 1.0 and rep.pairs[0].b_in_a < 1.0


def test_exact_copies_are_not_restated_through_their_parts(tmp_path, pipeline):
    """FTP and arch/FTP are exact copies (that's `report`'s). FTP is 99% its sub-folder XP,
    and arch is arch/FTP plus a little. Neither "FTP is in arch/FTP/XP" nor "arch is in
    FTP/XP" (nor in FTP) says anything beyond that; a real overlap next to them stays."""
    base = tmp_path / "pool"
    files(base / "FTP" / "XP", 7, 10, 150_000, 200_000)
    files(base / "FTP", 8, 1, 10_000, 10_000)
    shutil.copytree(base / "FTP", base / "arch" / "FTP")
    files(base / "arch", 9, 1, 30_000, 30_000)
    files(base / "backups" / "2019", 1, 6)
    shutil.copytree(base / "backups" / "2019", base / "backups" / "2021")
    files(base / "backups" / "2021", 3, 4, 100_000, 200_000)
    rep = run(pipeline, base, min_share=0.8)
    assert rel(rep, base) == [("backups/2019", "backups/2021")]


def test_a_folder_holding_an_exact_copy_is_not_listed_twice(tmp_path, pipeline):
    """W/Important is an exact copy of Important, and both are almost all in Archive (which
    has one file less). That's one fact: listed once, for the bigger folder. And two exact
    copies don't cancel each other out."""
    base = tmp_path / "pool"
    files(base / "Important", 4, 10, 100_000, 150_000)
    shutil.copytree(base / "Important", base / "W" / "Important")
    shutil.copytree(base / "Important", base / "Archive")
    os.remove(next((base / "Archive").iterdir()))  # Archive is only nearly the same
    write(base / "Important" / "own.bin", blob(4999, 5_000))  # ...and holds most of Important
    write(base / "W" / "Important" / "own.bin", blob(4999, 5_000))
    rep = run(pipeline, base, min_share=0.8)
    assert rel(rep, base) == [("W", "Archive")]


def test_a_fact_inside_copied_trees_is_listed_once_not_dropped(tmp_path, pipeline):
    """T and T2 are exact copies. Inside each, r is all in its sibling r640: a real finding
    (r can go), stated once rather than once per copy, and not swallowed by T ≡ T2."""
    base = tmp_path / "pool"
    files(base / "T" / "r", 5, 8, 100_000, 150_000)
    shutil.copytree(base / "T" / "r", base / "T" / "r640")
    files(base / "T" / "r640", 6, 6, 100_000, 150_000)  # r640 holds r plus more
    shutil.copytree(base / "T", base / "T2")
    rep = run(pipeline, base, min_share=0.8)
    assert rel(rep, base) == [("T/r", "T/r640")]
