"""Code that runs in worker processes: listing folders, stat'ing files and hashing them.

Each worker is a separate process with its own interpreter, so Python code runs on several
cores at once (threads would share one interpreter lock). Workers never touch the database;
they return plain tuples to the main process. This module imports only the standard library,
so worker processes start fast.
"""

import hashlib
import os
import signal
import stat
from collections import deque

STAT_CHUNK = 512  # entries per stat task in pass 2

CHUNK = 64 * 1024
SMALL = 2 * CHUNK
READ_BUF = 1 << 20


def ignore_sigint() -> None:
    """Pool initializer: Ctrl-C reaches every process in the terminal's group; only the main
    process should react, so it can stop the pool and save what's finished."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)


# ---- two-pass walking ------------------------------------------------------------------
# Pass 1 lists folders using only what readdir returns (each name's type and inode number),
# so files cost no lstat there. Pass 2 lstats all non-folders sorted by inode number: on ZFS
# that sweeps the metadata (dnodes, 32 per 16 KB block) nearly sequentially.


def list_dirs(paths: list[bytes]) -> list[tuple]:
    """For each folder: (dev, ino, error, entries), entries being (name, inode number, type)
    with type d, f, l or o, or ? when even a stat couldn't tell. The folder itself is lstat'ed
    after listing it, which is cheap: listing just loaded its metadata."""
    out = []
    for path in paths:
        entries: list[tuple[bytes, int, str]] = []
        error = None
        try:
            with os.scandir(path) as it:
                for e in it:
                    if e.name == b".zfs":  # ZFS snapshots, not the folder's contents
                        continue
                    try:
                        if e.is_dir(follow_symlinks=False):
                            kind = "d"
                        elif e.is_file(follow_symlinks=False):
                            kind = "f"
                        elif e.is_symlink():
                            kind = "l"
                        else:
                            kind = "o"
                    except OSError:
                        kind = "?"
                    entries.append((e.name, e.inode(), kind))
        except OSError as e:
            error = str(e)
        try:
            st = os.lstat(path)
            dev, ino = st.st_dev, st.st_ino
        except OSError as e:
            dev = ino = None
            error = error or str(e)
        out.append((dev, ino, error, entries))
    return out


def stat_paths(items: list[tuple[int, bytes]]) -> list[tuple]:
    """(id, mode, ino, size, blocks, mtime_ns, dev, symlink target, error) per (id, path). A
    path that can't be stat'ed has mode None and the error."""
    rows = []
    for entry_id, path in items:
        try:
            st = os.lstat(path)
        except OSError as e:
            rows.append((entry_id, None, None, None, None, None, None, None, str(e)))
            continue
        target = error = None
        if stat.S_ISLNK(st.st_mode):
            try:
                target = os.readlink(path)
            except OSError as e:
                error = str(e)
        rows.append(
            (entry_id, st.st_mode, st.st_ino, st.st_size, st.st_blocks, st.st_mtime_ns,
             st.st_dev, target, error)
        )  # fmt: skip
    return rows


# ---- hashing ---------------------------------------------------------------------------


class Changed(Exception):
    pass


def _read_exact(f, n: int) -> bytes:
    parts = []
    while n > 0:
        data = f.read(n)
        if not data:
            raise Changed("file is shorter than when it was scanned")
        parts.append(data)
        n -= len(data)
    return b"".join(parts)


def _open_checked(path: bytes, size: int, mtime_ns: int):
    """Open a file, making sure it still has the size and mtime the scan saw. The inode number
    isn't compared: some filesystems (FAT, exFAT) hand out new ones as they go."""
    f = open(path, "rb", buffering=0)  # noqa: SIM115 - closed by the caller's with-block
    st = os.fstat(f.fileno())
    same = (st.st_size, st.st_mtime_ns) == (size, mtime_ns)
    if not stat.S_ISREG(st.st_mode) or not same:
        f.close()
        raise Changed("changed since scan")
    return f


def hash_partial(f, size: int) -> tuple[bytes, bytes | None]:
    """(partial, full) of an open file; full is set too when the file is small enough to be
    read whole."""
    if size <= SMALL:
        data = _read_exact(f, size)
        if f.read(1):
            raise Changed("file is longer than when it was scanned")
        return (
            hashlib.blake2b(data, digest_size=16).digest(),
            hashlib.blake2b(data, digest_size=32).digest(),
        )
    h = hashlib.blake2b(digest_size=16)
    h.update(_read_exact(f, CHUNK))
    f.seek(size - CHUNK)
    h.update(_read_exact(f, CHUNK))
    return h.digest(), None


_buf = bytearray(READ_BUF)  # one per worker process, reused: most files are a few KiB
_view = memoryview(_buf)


def hash_full(f, size: int) -> bytes:
    h = hashlib.blake2b(digest_size=32)
    total = 0
    while n := f.readinto(_buf):
        h.update(_view[:n])
        total += n
    if total != size:
        raise Changed("size changed while reading")
    return h.digest()


# Lookahead: while one file is hashed, the next files of the batch are already open and ZFS
# has been asked (POSIX_FADV_WILLNEED, an asynchronous prefetch in OpenZFS 2.2+) to read the
# parts that will be hashed. One synchronous reader per process otherwise leaves the disks
# mostly idle, waiting on one file at a time.
AHEAD_FILES = 64  # files opened ahead of the one being hashed
AHEAD_BYTES = 256 * 1024 * 1024  # prefetch requested ahead of it (ARC max is 30 GiB)
PREFETCH_PER_FILE = 8 * 1024 * 1024  # ZFS's own sequential prefetch handles the rest


def prefetch_ranges(phase: str, size: int) -> list[tuple[int, int]]:
    """(offset, length) of the parts of a file that a phase reads, as prefetch hints."""
    if phase == "partial" and size > SMALL:
        return [(0, CHUNK), (size - CHUNK, CHUNK)]
    return [(0, min(size, PREFETCH_PER_FILE))]


def _advise(f, ranges: list[tuple[int, int]]) -> None:
    for offset, length in ranges:
        try:
            os.posix_fadvise(f.fileno(), offset, length, os.POSIX_FADV_WILLNEED)
        except OSError:
            return  # only a hint


def hash_batch(phase: str, items: list[tuple]) -> list[tuple]:
    """Hash a batch of files. Items: (fs, ino, size, mtime_ns, path).
    Results, in no particular order: (fs, ino, size, mtime_ns, partial, full, error, bytes
    read)."""
    out = []
    ahead: deque = deque()  # (item, open file, prefetched bytes)
    ahead_bytes = 0
    todo = iter(items)
    try:
        while True:
            # Keep the window full: open the next files and ask for their data ahead.
            while len(ahead) <= AHEAD_FILES and ahead_bytes < AHEAD_BYTES:
                item = next(todo, None)
                if item is None:
                    break
                fs, ino, size, mtime_ns, path = item
                try:
                    f = _open_checked(path, size, mtime_ns)
                except (OSError, Changed) as e:
                    out.append((fs, ino, size, mtime_ns, None, None, str(e), 0))
                    continue
                ranges = prefetch_ranges(phase, size)
                _advise(f, ranges)
                n = sum(length for _, length in ranges)
                ahead.append((item, f, n))
                ahead_bytes += n
            if not ahead:
                return out
            (fs, ino, size, mtime_ns, _), f, n = ahead.popleft()
            ahead_bytes -= n
            try:
                with f:
                    if phase == "partial":
                        partial, full = hash_partial(f, size)
                        result = (partial, full, None, min(size, SMALL))
                    else:
                        result = (None, hash_full(f, size), None, size)
            except (OSError, Changed) as e:
                result = (None, None, str(e), 0)
            out.append((fs, ino, size, mtime_ns, *result))
    finally:
        for _, f, _ in ahead:
            f.close()
