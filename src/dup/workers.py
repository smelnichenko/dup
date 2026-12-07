"""Code that runs in worker processes: listing folders, stat'ing files and hashing them.

Each worker is a separate process with its own interpreter, so Python code runs on several
cores at once (threads would share one interpreter lock). Workers never touch the database;
they return plain tuples to the main process. This module imports only the standard library,
so worker processes start fast.
"""

import errno
import fnmatch
import hashlib
import os
import signal
import stat
import sys
from collections import deque
from collections.abc import Sequence

STAT_CHUNK = 512  # entries per stat task in pass 2

CHUNK = 64 * 1024
SMALL = 2 * CHUNK
READ_BUF = 1 << 20


def ignore_sigint() -> None:
    """Pool initializer: Ctrl-C reaches every process in the terminal's group; only the main
    process should react, so it can stop the pool and save what's finished. And a worker must
    not outlive a main process that was killed outright: on Linux the kernel is asked to kill
    it when the process that started it goes away."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if sys.platform.startswith("linux"):
        try:
            import ctypes

            ctypes.CDLL(None).prctl(1, signal.SIGKILL)
        except (OSError, AttributeError):
            pass


# ---- two-pass walking ------------------------------------------------------------------


INT64 = (-(2**63), 2**63 - 1)
_NOATIME = getattr(os, "O_NOATIME", 0)
_SCANDIR_FD = os.scandir in os.supports_fd


def clamp_ns(value: int) -> int:
    """A timestamp as the index can hold it: int64 nanoseconds, the years 1677 to 2262."""
    return max(INT64[0], min(INT64[1], value))


def _open(path: bytes, flags: int) -> int:
    """os.open that leaves the access time alone where the system lets it: reading must
    not write to the disk. O_NOATIME is refused unless the file is ours or we are root."""
    if _NOATIME:
        try:
            return os.open(path, flags | _NOATIME)
        except PermissionError:
            pass
    return os.open(path, flags)


def list_dirs(paths: list[bytes], excludes: Sequence[bytes] = ()) -> list[tuple]:
    """For each folder: (dev, ino, error, entries), entries being (name, inode number, type)
    with type d, f, l or o, or ? when even a stat couldn't tell. The folder is opened as a
    folder and never through a symlink, so one that was swapped for a link since its parent
    was listed is an error, not a walk into somewhere else."""
    out = []
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    wild = [p for p in excludes if set(p) & set(b"*?[")]
    exact = set(excludes) - set(wild)
    for path in paths:
        entries: list[tuple[bytes, int, str]] = []
        error = None
        dev = ino = None
        fd = None
        try:
            if _SCANDIR_FD:
                fd = _open(path, flags)
                st = os.fstat(fd)
            else:
                st = os.lstat(path)
                if not stat.S_ISDIR(st.st_mode):
                    raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), path)
            dev, ino = st.st_dev, st.st_ino
            with os.scandir(fd if fd is not None else path) as it:
                for e in it:
                    name = os.fsencode(e.name)
                    if name in exact or any(fnmatch.fnmatchcase(name, p) for p in wild):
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
                    entries.append((name, e.inode(), kind))
        except OSError as e:
            error = str(e)
            if dev is None:
                try:
                    st = os.lstat(path)
                    dev, ino = st.st_dev, st.st_ino
                except OSError:
                    pass
        finally:
            if fd is not None:
                os.close(fd)
        out.append((dev, ino, error, entries))
    return out


def stat_paths(items: list[tuple[int, bytes]]) -> list[tuple]:
    """(id, mode, ino, size, blocks, mtime_ns, dev, symlink target, error, link count) per
    (id, path). A path that can't be stat'ed has mode None and the error."""
    rows = []
    for entry_id, path in items:
        try:
            st = os.lstat(path)
        except OSError as e:
            rows.append((entry_id, None, None, None, None, None, None, None, str(e), None))
            continue
        target = error = None
        if stat.S_ISLNK(st.st_mode):
            try:
                target = os.readlink(path)
            except OSError as e:
                error = str(e)
        rows.append(
            (entry_id, st.st_mode, st.st_ino, st.st_size, st.st_blocks, clamp_ns(st.st_mtime_ns),
             st.st_dev, target, error, st.st_nlink)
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


def _open_checked(path: bytes, size: int, mtime_ns: int, plain_dirs: set[bytes]):
    """Open a file, making sure it is still the one the scan saw: a regular file at that
    path with the same size and mtime. The inode number isn't compared: it may change
    between mounts.

    A scanned path holds no symlink (the input is a real path and the walk follows none), so
    one that does now was changed since, and reading through it would hash another file.
    `plain_dirs` remembers the folders already checked for that. O_NONBLOCK keeps a FIFO that
    appeared at the path from hanging the open."""
    parent = os.path.dirname(path)
    if parent not in plain_dirs:
        if os.path.realpath(parent) != parent:
            raise Changed("changed since scan")
        plain_dirs.add(parent)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = _open(path, flags)
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.EMLINK):
            raise Changed("changed since scan") from None
        raise
    f = open(fd, "rb", buffering=0)  # noqa: SIM115 - closed by the caller's with-block
    st = os.fstat(f.fileno())
    same = (st.st_size, clamp_ns(st.st_mtime_ns)) == (size, mtime_ns)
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


AHEAD_FILES = 64
AHEAD_BYTES = 256 * 1024 * 1024
PREFETCH_PER_FILE = 8 * 1024 * 1024


def prefetch_ranges(phase: str, size: int) -> list[tuple[int, int]]:
    """(offset, length) of the parts of a file that a phase reads, as prefetch hints."""
    if phase == "partial" and size > SMALL:
        return [(0, CHUNK), (size - CHUNK, CHUNK)]
    return [(0, min(size, PREFETCH_PER_FILE))]


def _advise(f, ranges: list[tuple[int, int]]) -> None:
    if not hasattr(os, "posix_fadvise"):
        return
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
    plain_dirs: set[bytes] = set()
    try:
        while True:
            # Keep the window full: open the next files and ask for their data ahead.
            while len(ahead) <= AHEAD_FILES and ahead_bytes < AHEAD_BYTES:
                item = next(todo, None)
                if item is None:
                    break
                fs, ino, size, mtime_ns, path = item
                try:
                    f = _open_checked(path, size, mtime_ns, plain_dirs)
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
