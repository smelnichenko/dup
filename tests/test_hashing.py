import os
import shutil

from conftest import blob, scan_dirs, write
from dup import hashing, inputs, scan, store
from dup.inputs import Disks


def scan_and_hash(tmp_path, tree):
    conn = scan_dirs(tmp_path / "index.duckdb", tree)
    stats = hashing.hash_files(conn, cores=2, progress=0, all_files=True)
    return conn, stats


def hashes(conn, name: str):
    return conn.execute(
        "SELECT i.partial, i.full_hash, i.error FROM entries e"
        " JOIN inodes i ON i.fs = e.fs AND i.ino = e.ino WHERE e.name = ?",
        (name.encode(),),
    ).fetchone()


def test_unique_sizes_are_never_read(tmp_path):
    write(tmp_path / "t" / "a", blob(1, 1000))
    write(tmp_path / "t" / "b", blob(2, 2000))
    conn, stats = scan_and_hash(tmp_path, tmp_path / "t")
    assert hashes(conn, "a") == (None, None, None)
    assert stats.bytes_read == 0


def test_small_files_get_full_hash_in_one_read(tmp_path):
    write(tmp_path / "t" / "a", b"x" * 5000)
    write(tmp_path / "t" / "b", b"x" * 5000)
    conn, stats = scan_and_hash(tmp_path, tmp_path / "t")
    pa, fa, _ = hashes(conn, "a")
    assert fa is not None and fa == hashes(conn, "b")[1]
    assert stats.bytes_read == 10_000
    assert stats.full_files == 0  # no phase 2 needed


def test_large_files_with_different_heads_skip_full_hash(tmp_path):
    write(tmp_path / "t" / "a", blob(1, 300_000))
    write(tmp_path / "t" / "b", blob(2, 300_000))
    conn, stats = scan_and_hash(tmp_path, tmp_path / "t")
    assert hashes(conn, "a")[0] != hashes(conn, "b")[0]
    assert hashes(conn, "a")[1] is None
    assert stats.full_files == 0


def test_same_head_and_tail_different_middle_gets_full_hash(tmp_path):
    head, tail = blob(1, 64 * 1024), blob(2, 64 * 1024)
    write(tmp_path / "t" / "a", head + blob(3, 100_000) + tail)
    write(tmp_path / "t" / "b", head + blob(4, 100_000) + tail)
    write(tmp_path / "t" / "c", head + blob(3, 100_000) + tail)
    conn, stats = scan_and_hash(tmp_path, tmp_path / "t")
    a, b, c = hashes(conn, "a"), hashes(conn, "b"), hashes(conn, "c")
    assert a[0] == b[0] == c[0]
    assert a[1] is not None and a[1] == c[1] != b[1]
    assert stats.full_files == 3


def test_hardlinks_are_one_inode(tmp_path):
    write(tmp_path / "t" / "a", blob(1, 1000))
    os.link(tmp_path / "t" / "a", tmp_path / "t" / "a2")
    conn, stats = scan_and_hash(tmp_path, tmp_path / "t")
    assert conn.execute("SELECT COUNT(*) FROM inodes").fetchone()[0] == 1
    assert stats.bytes_read == 0  # one inode of that size: nothing to compare


def test_rescan_keeps_hashes_of_unchanged_files_only(tmp_path):
    tree = tmp_path / "t"
    write(tree / "a", b"x" * 5000)
    write(tree / "b", b"x" * 5000)
    write(tree / "c", b"x" * 5000)
    conn, _ = scan_and_hash(tmp_path, tree)
    write(tree / "b", b"y" * 5000)
    os.utime(tree / "b", ns=(1, 1))
    scan.scan(conn, [inputs.plain(tree, Disks())], progress=0)
    assert hashes(conn, "a")[1] is not None
    assert hashes(conn, "b") == (None, None, None)
    stats = hashing.hash_files(conn, cores=1, progress=0, all_files=True)
    assert stats.partial_files == 1  # only b is read again
    assert hashes(conn, "b")[1] != hashes(conn, "a")[1]


def test_a_moved_file_is_hashed_again_and_the_others_are_not(tmp_path):
    """Hashes follow the path: nothing is matched by inode number from one scan to the next."""
    tree = tmp_path / "t"
    for name in "abc":
        write(tree / name, b"x" * 5000)
    conn, _ = scan_and_hash(tmp_path, tree)
    os.rename(tree / "c", tree / "moved")
    scan.scan(conn, [inputs.plain(tree, Disks())], progress=0)
    assert hashes(conn, "a")[1] is not None and hashes(conn, "b")[1] is not None
    assert hashes(conn, "moved") == (None, None, None)
    stats = hashing.hash_files(conn, cores=1, progress=0, all_files=True)
    assert stats.partial_files == 1  # only the moved file is read
    assert hashes(conn, "moved")[1] == hashes(conn, "a")[1]


def test_hashes_survive_new_inode_numbers(tmp_path):
    """What a FAT disk does at every mount: the same files come back under new numbers."""
    tree = tmp_path / "t"
    for name in "abc":
        write(tree / name, b"x" * 5000)
    conn, _ = scan_and_hash(tmp_path, tree)
    before = {n: (tree / n).stat().st_ino for n in "abc"}
    for name in "abc":  # same path, content, size and mtime; another inode
        shutil.copy2(tree / name, tree / "tmp")
        os.replace(tree / "tmp", tree / name)
    assert all((tree / n).stat().st_ino != before[n] for n in "abc")
    scan.scan(conn, [inputs.plain(tree, Disks())], progress=0)
    assert all(hashes(conn, n)[1] is not None for n in "abc")
    stats = hashing.hash_files(conn, cores=1, progress=0, all_files=True)
    assert stats.bytes_read == 0


def test_a_hardlinked_file_keeps_its_hash_and_stays_one_file(tmp_path):
    tree = tmp_path / "t"
    write(tree / "a", b"x" * 5000)
    write(tree / "b", b"x" * 5000)
    os.link(tree / "a", tree / "a2")
    conn, _ = scan_and_hash(tmp_path, tree)
    os.link(tree / "a", tree / "a3")  # a new name for the same file
    scan.scan(conn, [inputs.plain(tree, Disks())], progress=0)
    assert conn.execute("SELECT COUNT(*) FROM inodes").fetchone()[0] == 2
    assert hashes(conn, "a3")[1] is not None and hashes(conn, "a3") == hashes(conn, "a")
    assert hashing.hash_files(conn, cores=1, progress=0, all_files=True).bytes_read == 0


def test_file_changed_after_scan_is_an_error_not_a_wrong_hash(tmp_path):
    tree = tmp_path / "t"
    write(tree / "a", b"x" * 5000)
    write(tree / "b", b"x" * 5000)
    conn = scan_dirs(tmp_path / "index.duckdb", tree)
    write(tree / "b", b"z" * 5000)
    os.utime(tree / "b", ns=(1, 1))
    stats = hashing.hash_files(conn, cores=1, progress=0, all_files=True)
    assert stats.errors == 1
    assert hashes(conn, "b")[2] == "changed since scan"
    assert store.remaining(conn, all_files=True) == 0


def test_everything_reads_each_unhashed_file_once_whatever_its_size(tmp_path):
    """`hash --everything` is for a copy that isn't in the index yet. Afterwards nothing is
    left for `hash` or `hash --all`, and a disk scanned later needs only its own files read."""
    tree, later = tmp_path / "t", tmp_path / "later"
    write(tree / "a", blob(1, 5000))
    write(tree / "b", blob(2, 5000))
    write(tree / "alone", blob(3, 7777))  # nothing shares its size
    write(tree / "big", blob(4, 300_000))
    conn = scan_dirs(tmp_path / "index.duckdb", tree)
    assert hashing.hash_files(conn, cores=1, progress=0).full_files == 0  # no duplicate folder
    stats = hashing.hash_files(conn, cores=2, progress=0, everything=True)
    assert stats.full_files == 4 and stats.bytes_read == 5000 + 5000 + 7777 + 300_000
    assert all(hashes(conn, n)[1] is not None for n in ("a", "b", "alone", "big"))
    assert hashing.hash_files(conn, cores=1, progress=0, everything=True).bytes_read == 0
    assert store.remaining(conn, all_files=True) == 0

    write(later / "copy-of-alone", blob(3, 7777))
    write(later / "new", blob(9, 4321))
    scan.scan(conn, [inputs.plain(later, Disks())], progress=0)
    stats = hashing.hash_files(conn, cores=1, progress=0, all_files=True)
    assert stats.bytes_read == 7777  # only the copy: its size is known, the other's isn't
    assert hashes(conn, "copy-of-alone")[1] == hashes(conn, "alone")[1]
