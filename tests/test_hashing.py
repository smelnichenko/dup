import os
import shutil
from concurrent.futures import Future

import pytest

from conftest import blob, scan_dirs, write
from dup import DupError, hashing, inputs, scan, store, workers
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
    """The same files come back under new inode numbers."""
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


def test_a_file_swapped_for_a_link_to_its_twin_is_an_error_not_a_copy(tmp_path):
    """After the scan, `b` becomes a symlink to `a` (a dedupe tool does that). Reading through
    it would give `b` the hash of `a` and report a folder of links as a real copy."""
    tree = tmp_path / "t"
    write(tree / "a", blob(1, 5000))
    write(tree / "b", blob(1, 5000))
    conn = scan_dirs(tmp_path / "index.duckdb", tree)
    (tree / "b").unlink()
    (tree / "b").symlink_to(tree / "a")
    stats = hashing.hash_files(conn, cores=1, progress=0, all_files=True)
    assert stats.errors == 1 and hashes(conn, "b")[2] == "changed since scan"
    assert hashes(conn, "b")[1] is None


def test_a_folder_swapped_for_a_link_makes_its_files_errors(tmp_path):
    tree = tmp_path / "t"
    write(tree / "one" / "a", blob(1, 5000))
    write(tree / "two" / "b", blob(1, 5000))
    conn = scan_dirs(tmp_path / "index.duckdb", tree)
    shutil.rmtree(tree / "two")
    (tree / "two").symlink_to(tree / "one")
    (tree / "one" / "b").write_bytes(blob(1, 5000))
    os.utime(tree / "one" / "b", ns=(1, (tree / "one" / "a").stat().st_mtime_ns))
    hashing.hash_files(conn, cores=1, progress=0, all_files=True)
    assert hashes(conn, "b")[2] == "changed since scan"


def test_a_fifo_at_a_scanned_path_does_not_hang(tmp_path):
    tree = tmp_path / "t"
    write(tree / "a", blob(1, 5000))
    write(tree / "b", blob(1, 5000))
    conn = scan_dirs(tmp_path / "index.duckdb", tree)
    (tree / "b").unlink()
    os.mkfifo(tree / "b")
    stats = hashing.hash_files(conn, cores=1, progress=0, all_files=True)
    assert stats.errors == 1 and hashes(conn, "b")[2] == "changed since scan"


def test_dates_far_outside_the_index_range_are_scanned_and_hashed(tmp_path):
    """Old disks hold junk dates. They used to crash the scan."""
    tree = tmp_path / "t"
    write(tree / "a", blob(1, 5000))
    write(tree / "b", blob(1, 5000))
    os.utime(tree / "a", ns=(0, 2**63 + 10**15))  # past the year 2262
    if (tree / "a").stat().st_mtime_ns < 2**63:
        pytest.skip("this filesystem can't store a date that far out")
    conn, stats = scan_and_hash(tmp_path, tree)
    assert stats.errors == 0 and hashes(conn, "a")[1] == hashes(conn, "b")[1]


@pytest.mark.skipif(not hasattr(os, "O_NOATIME"), reason="no O_NOATIME on this system")
def test_scanning_and_hashing_leave_access_times_alone(tmp_path):
    tree = tmp_path / "t"
    write(tree / "sub" / "a", blob(1, 5000))
    write(tree / "sub" / "b", blob(1, 5000))
    old = 10**18  # 2001: access older than change, which is when relatime would update it
    paths = [tree / "sub" / "a", tree / "sub" / "b", tree / "sub", tree]
    for p in paths:
        os.utime(p, ns=(old, p.stat().st_mtime_ns))
    scan_and_hash(tmp_path, tree)
    assert [p.stat().st_atime_ns for p in paths] == [old] * 4


def test_hashing_works_without_posix_fadvise(tmp_path, monkeypatch):
    """macOS and Windows have no such call: the hint is skipped, the hashes are the same."""
    path = tmp_path / "f"
    write(path, blob(1, 300_000))
    st = path.stat()
    item = (1, st.st_ino, st.st_size, st.st_mtime_ns, os.fsencode(path))
    with_hint = workers.hash_batch("direct", [item])
    monkeypatch.delattr(os, "posix_fadvise", raising=False)
    assert workers.hash_batch("direct", [item]) == with_hint and with_hint[0][6] is None


def test_a_failed_batch_stops_the_run_instead_of_being_dropped(tmp_path):
    tree = tmp_path / "t"
    write(tree / "a", blob(1, 5000))
    write(tree / "b", blob(1, 5000))
    conn = scan_dirs(tmp_path / "index.duckdb", tree)

    class BrokenPool:
        def submit(self, fn, *args):
            future = Future()
            future.set_exception(RuntimeError("worker died"))
            return future

    with pytest.raises(DupError, match="a hash worker failed"):
        hashing._run_phase(conn, BrokenPool(), "partial", {1}, 1, 0, hashing.HashStats())


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_a_file_that_could_not_be_read_gets_another_try(tmp_path):
    """One run without the right access used to mark the file for good: later runs hashed
    nothing and `dirsig` no longer refused. A file that changed since the scan stays marked."""
    tree = tmp_path / "t"
    write(tree / "a", blob(1, 5000))
    write(tree / "b", blob(1, 5000))
    write(tree / "c", blob(1, 5000))
    conn = scan_dirs(tmp_path / "index.duckdb", tree)
    os.chmod(tree / "b", 0)
    write(tree / "c", blob(2, 6000))  # changed since the scan
    try:
        stats = hashing.hash_files(conn, cores=1, progress=0, all_files=True)
        assert stats.errors == 2 and "Permission denied" in hashes(conn, "b")[2]
    finally:
        os.chmod(tree / "b", 0o644)
    stats = hashing.hash_files(conn, cores=1, progress=0, all_files=True)
    assert stats.errors == 0 and hashes(conn, "b")[1] == hashes(conn, "a")[1]
    assert hashes(conn, "c")[2] == "changed since scan" and store.changed_count(conn) == 1
