"""Stage 1: walk the input folders and record every entry's metadata.

Inputs accumulate in one index. Scanning a folder adds it, or replaces it if its path is
already there; the other inputs stay as they are, connected or not. Hashes live in `inodes`
and survive a rescan for every file whose path, size and mtime are unchanged.

A file is identified by (disk, inode number), where the disk is a number the index hands out
for each device number a running scan meets (inputs.py). That holds while the scan runs, which
is all a hardlink check needs; nothing is matched by those numbers from one scan to the next,
nor from before an interruption to after it.

A scan runs in two passes, both in a pool of worker processes (workers.py) while the main
process does all database work through store.py:

  list  walk the folders using only what readdir returns (each name's type and inode
        number); a file costs nothing here beyond its directory entry
  stat  lstat every non-folder in the order of the inode numbers readdir gave

A scan checkpoints about once a minute into its own tables (scans, scan_names, scan_stack,
scan_stats), invisible to every other stage. Interrupted, it resumes in the pass it was in
when the same folder is scanned again. Only when both passes are done does one short
transaction move its rows into `entries`, replacing the input's previous scan, which stays
intact until then.
"""

import contextlib
import datetime
import heapq
import logging
import multiprocessing
import os
import stat
import time
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from dataclasses import dataclass, replace

from dup import DupError, store, workers
from dup.inputs import Disks, Input, check_overlap, within
from dup.store import DEFAULT_CORES, transaction
from dup.util import Ticker, fmt_duration, show_path

logger = logging.getLogger(__name__)


BATCH = 100_000  # rows per insert into DuckDB
DIRS_PER_TASK = 32  # folders per listing task, so ~20 million folders don't mean 20M trips
STAT_CHUNK = workers.STAT_CHUNK
CHECKPOINT_EVERY = 60.0  # seconds


@contextlib.contextmanager
def worker_pool(workers_count: int) -> Iterator[ProcessPoolExecutor]:
    """Worker processes for one stage. They start from a fresh server process (forkserver), so
    they never inherit DuckDB's threads from this one.

    Leaving the block normally waits for the workers. Leaving it by an interrupt or an error
    kills them at once: they hold no state, and a big file or a filesystem call stuck in the
    kernel could otherwise hold the stop for minutes. Their tasks in flight are redone by the
    next run."""
    pool = ProcessPoolExecutor(
        max_workers=max(1, workers_count),
        mp_context=multiprocessing.get_context("forkserver"),
        initializer=workers.ignore_sigint,
    )
    try:
        yield pool
    except BaseException:
        kill = getattr(pool, "kill_workers", None)  # public from Python 3.14
        if kill is not None:
            kill()
        else:  # 3.13 has no public way; a test pins the attribute, so a rename fails loudly
            for proc in list(pool._processes.values()):
                with contextlib.suppress(OSError):
                    proc.kill()
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    pool.shutdown(wait=True)


def now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


@dataclass
class ScanStats:
    path: bytes = b""
    dirs: int = 0
    files: int = 0
    symlinks: int = 0
    other: int = 0
    errors: int = 0
    bytes: int = 0
    resumed: bool = False


def check_location(
    path: str | os.PathLike, input_paths: Iterable[bytes], what: str = "database"
) -> None:
    """Refuse to write a file of ours inside an input folder: inputs are only ever read."""
    real = os.path.realpath(os.fsencode(path))
    for p in input_paths:
        if within(real, os.path.realpath(p)):
            raise DupError(
                f"the {what} {show_path(real)} is inside the input {show_path(p)}; put it"
                " somewhere that isn't scanned (use --db or -o)"
            )


def check_output(conn, path, what: str = "database", new=()) -> None:
    """check_location against the inputs in the index plus any about to be scanned."""
    paths = [i.path for i in new]
    if conn is not None:
        paths += store.known_paths(conn)
    check_location(path, paths, what)


def input_online(path: bytes, mounted: bool | None, disks: Disks) -> bool:
    """Is this input readable now, with its disk where it was when scanned? `mounted` is
    whether its folder was a mount point then (None: not recorded)."""
    return (
        os.path.isdir(path)
        and os.path.realpath(path) == path
        and mounted in (None, disks.is_mount(path))
    )


def online_inputs(conn, disks: Disks) -> set[int]:
    return {
        input_id
        for input_id, path, mounted in store.input_mounts(conn)
        if input_online(path, mounted, disks)
    }


class FolderQueue:
    """Folders waiting to be listed, served in elevator order over (filesystem, inode number):
    sweep upward from the current position and wrap around when nothing is left ahead. A
    newly found folder behind the current position waits for the next sweep.

    Items: (id, parent, name, path, parent fs, depth, inode number from the parent's readdir).
    """

    def __init__(self, items=()):
        self.ahead: list[tuple] = []
        self.behind: list[tuple] = []
        self.pos: tuple = (-1, -1, -1)
        for item in items:
            self.push(item)

    @staticmethod
    def key(item: tuple) -> tuple:
        entry_id, _, _, _, fs, _, d_ino = item
        return (fs, d_ino or 0, entry_id)

    def push(self, item: tuple) -> None:
        k = self.key(item)
        heapq.heappush(self.ahead if k > self.pos else self.behind, (k, item))

    def pop(self) -> tuple:
        if not self.ahead:  # end of the sweep: start the next one from the beginning
            self.ahead, self.behind = self.behind, self.ahead
        k, item = heapq.heappop(self.ahead)
        self.pos = k
        return item

    def __len__(self) -> int:
        return len(self.ahead) + len(self.behind)

    def items(self) -> list[tuple]:
        return [item for _, item in self.ahead + self.behind]


class _Scanner:
    """One scan. Pass 1 takes folders from a FolderQueue; pass 2 stats the rest."""

    def __init__(self, conn, inp: Input, scan_id: int, disks: Disks, progress: float,
                 cores: int, stack: list[tuple], checkpoint: float | None = None):  # fmt: skip
        self.checkpoint_every = CHECKPOINT_EVERY if checkpoint is None else checkpoint
        self.conn = conn
        self.inp = inp
        self.scan_id = scan_id
        self.disks = disks
        self.cores = max(1, cores)
        self.queue = FolderQueue(stack)
        self.next_id = store.next_entry_id(conn)
        self.names: list[list] = [[] for _ in store.NAME_COLUMNS]
        self.stats_rows: list[list] = [[] for _ in store.STAT_COLUMNS]
        self.dev_ids: dict[int, int] = {}  # st_dev -> the index's number for the disk
        self.stats = ScanStats(path=inp.path)
        self.listed_names = 0
        self.ticker = Ticker(progress)

    # ---- disks -------------------------------------------------------------------------

    def fs_for_dev(self, st_dev: int) -> int:
        """The index's number for the disk a `st_dev` belongs to: a new one the first time
        this run of the scan meets that device. A resumed scan starts with no numbers, so the
        rest of each disk gets a new one."""
        fid = self.dev_ids.get(st_dev)
        if fid is None:
            fid = self.dev_ids[st_dev] = store.next_disk_id(self.conn)
        return fid

    def reserve(self) -> int:
        entry_id = self.next_id
        self.next_id += 1
        return entry_id

    # ---- buffered rows -----------------------------------------------------------------

    def _add(self, buffer: list[list], row: tuple) -> None:
        for col, value in zip(buffer, row, strict=True):
            col.append(value)
        if len(buffer[0]) >= BATCH:
            self.flush()

    def flush(self) -> None:
        if self.names[0]:
            store.append_scan_names(self.conn, self.names)
            for col in self.names:
                col.clear()
        if self.stats_rows[0]:
            store.append_scan_stats(self.conn, self.stats_rows)
            for col in self.stats_rows:
                col.clear()

    def add_name(self, entry_id, parent, name, path, kind, fs, ino, d_ino, depth, error) -> None:
        self._add(self.names, (self.scan_id, entry_id, parent, name, path, kind, fs, ino, d_ino,
                               depth, error))  # fmt: skip
        self.listed_names += 1

    def add_stat(self, entry_id, kind, fs, ino, size, alloc, mtime_ns, target, error,
                 nlink=None) -> None:  # fmt: skip
        self._add(self.stats_rows, (self.scan_id, entry_id, kind, fs, ino, size, alloc,
                                    mtime_ns, target, error, nlink))  # fmt: skip

    def commit_point(self) -> None:
        """Commit everything so far, plus the folders still to list."""
        self.flush()
        store.save_checkpoint(self.conn, self.scan_id, self.queue.items(), now())
        store.commit(self.conn)
        store.begin(self.conn)

    # ---- pass 1: list ------------------------------------------------------------------

    def start(self) -> None:
        """A new scan: the input folder is the first item on the stack."""
        top = self.inp.path
        try:
            st = os.lstat(top)
        except OSError as e:
            raise DupError(f"can't open {show_path(top)}: {e.strerror}") from None
        if not stat.S_ISDIR(st.st_mode):
            raise DupError(f"not a folder: {show_path(top)}")
        top_fs = self.fs_for_dev(st.st_dev)
        self.queue.push((self.reserve(), None, os.path.basename(top) or top, top, top_fs, 0, None))

    def listed(self, item: tuple, result: tuple) -> None:
        """A folder from the stack has been listed: write its row and its children's; push
        its sub-folders."""
        entry_id, parent, name, path, parent_fs, depth, _ = item
        dev, ino, error, children = result
        fs = self.fs_for_dev(dev) if dev is not None else parent_fs
        self.stats.dirs += 1
        if error is not None:
            self.stats.errors += 1
        self.add_name(entry_id, parent, name, path, "d", fs, ino, None, depth, error)
        for cname, d_ino, kind in children:
            cid = self.reserve()
            cpath = os.path.join(path, cname)
            if kind == "d":
                self.queue.push((cid, entry_id, cname, cpath, fs, depth + 1, d_ino))
            else:
                self.add_name(cid, entry_id, cname, cpath, kind, fs, None, d_ino, depth + 1,
                              None)  # fmt: skip

    def list_pass(self) -> None:
        # Each task lists up to DIRS_PER_TASK folders. Tasks are started only while few are
        # pending, which bounds memory. To checkpoint, no new tasks are started until the ones
        # in flight are done, so the saved stack is exactly what is left.
        pending: dict[Future, list[tuple]] = {}
        limit = self.cores * 3
        last_checkpoint = time.monotonic()
        draining = False
        dirty = False  # work started since the last checkpoint
        with worker_pool(self.cores) as pool:
            while self.queue or pending:
                due = time.monotonic() - last_checkpoint >= self.checkpoint_every
                if not draining and dirty and due:
                    draining = True
                if draining and not pending:
                    self.commit_point()
                    last_checkpoint = time.monotonic()
                    draining = dirty = False
                    continue
                while not draining and self.queue and len(pending) < limit:
                    take = min(DIRS_PER_TASK, max(1, len(self.queue) // self.cores))
                    batch = [self.queue.pop() for _ in range(take)]
                    paths = [item[3] for item in batch]
                    pending[pool.submit(workers.list_dirs, paths, self.inp.excludes)] = batch
                    dirty = True
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for fut in done:
                    batch = pending.pop(fut)
                    for item, result in zip(batch, fut.result(), strict=True):
                        self.listed(item, result)
                if self.ticker.due():
                    elapsed = self.ticker.elapsed()
                    rate = self.listed_names / elapsed if elapsed else 0
                    logger.info(
                        f"scan {show_path(self.inp.path)}: listing, {self.stats.dirs:,} folders,"
                        f" {self.listed_names:,} names, {len(self.queue):,} folders queued,"
                        f" {rate:,.0f} names/s"
                    )
        self.flush()

    # ---- pass 2: stat ------------------------------------------------------------------

    def stated(self, row: tuple) -> None:
        """Record one lstat result."""
        entry_id, mode, ino, size, blocks, mtime_ns, dev, target, error, nlink = row
        if mode is None:
            self.stats.errors += 1
            self.add_stat(entry_id, "x", None, None, None, None, None, None, error)
            return
        fs = self.fs_for_dev(dev)
        if stat.S_ISREG(mode):
            self.stats.files += 1
            self.stats.bytes += size
            self.add_stat(entry_id, "f", fs, ino, size, blocks * 512, mtime_ns, None, None, nlink)
        elif stat.S_ISLNK(mode):
            self.stats.symlinks += 1
            self.add_stat(entry_id, "l", fs, ino, None, None, None, target, error)
        elif stat.S_ISDIR(mode):  # listed as something else: only on a live filesystem
            self.stats.errors += 1
            self.add_stat(entry_id, "x", fs, ino, None, None, None, None,
                          "changed during scan (became a folder)")  # fmt: skip
        else:
            self.stats.other += 1
            self.add_stat(entry_id, "o", fs, ino, None, None, None, None, None)

    def stat_pass(self) -> None:
        """lstat every non-folder in inode-number order (store.prepare_stat_todo). Workers
        take consecutive chunks, so they read neighbouring metadata at the same time. Results
        are committed about once a minute; on resume, what's left is whatever has no result."""
        left, total = store.prepare_stat_todo(self.conn, self.scan_id)
        done_before = total - left
        if left:
            logger.info(f"scan {show_path(self.inp.path)}: examining {left:,} files in inode order")
        pending: set[Future] = set()
        last_checkpoint = time.monotonic()
        done = 0
        ticker = Ticker(self.ticker.interval)
        try:
            with worker_pool(self.cores) as pool:
                after = 0
                while True:
                    page = store.stat_todo_page(self.conn, after, STAT_CHUNK * 64)
                    if not page:
                        break
                    after = page[-1][0]
                    for i in range(0, len(page), STAT_CHUNK):
                        chunk = [(entry_id, path) for _, entry_id, path in page[i : i + STAT_CHUNK]]
                        while len(pending) >= self.cores * 3:
                            ready, pending = wait(pending, return_when=FIRST_COMPLETED)
                            done += self._collect(ready)
                        pending.add(pool.submit(workers.stat_paths, chunk))
                        if time.monotonic() - last_checkpoint >= self.checkpoint_every:
                            self.flush()
                            store.commit(self.conn)
                            store.begin(self.conn)
                            last_checkpoint = time.monotonic()
                        if ticker.due():
                            elapsed = ticker.elapsed()
                            rate = done / elapsed if elapsed else 0
                            eta = (left - done) / rate if rate else 0
                            logger.info(
                                f"scan {show_path(self.inp.path)}: examining,"
                                f" {done_before + done:,}/{total:,} files, {rate:,.0f}/s,"
                                f" ETA {fmt_duration(eta)}"
                            )
                while pending:
                    ready, pending = wait(pending, return_when=FIRST_COMPLETED)
                    done += self._collect(ready)
        finally:
            store.drop_stat_todo(self.conn)
        self.flush()

    def _collect(self, futures) -> int:
        n = 0
        for fut in futures:
            for row in fut.result():
                self.stated(row)
                n += 1
        return n


def changed_filesystem(conn, inp: Input, include_pending: bool = True) -> str | None:
    """Why this folder must not be (re)scanned or resumed now, or None if it may be: it was a
    mount point and isn't one now (its disk is gone), or the other way round."""
    for table, mounted in store.recorded_mount(conn, inp.path, include_pending):
        if mounted in (None, inp.mounted):
            continue
        what = "was scanned" if table == "inputs" else "was being scanned"
        undo = (
            f"`dup forget {show_path(inp.path)}` and scan it again"
            if table == "inputs"
            else f"`dup scan --restart {show_path(inp.path)}` to start over"
        )
        change = (
            f"had a disk mounted on it when it {what}, and now it's an ordinary folder. Is the"
            " disk mounted?"
            if mounted
            else f"was an ordinary folder when it {what}, and now a disk is mounted on it."
        )
        return (
            f"{show_path(inp.path)} {change} If this really is what should be scanned now,"
            f" run {undo}"
        )
    return None


def _finalize(conn, inp: Input, scan_id: int) -> ScanStats:
    """Move a finished scan into the index, in the caller's transaction."""
    store.fold_hashes(conn)
    totals = store.commit_scan(conn, scan_id, inp.path, inp.mounted, now(), inp.excludes)
    s = ScanStats(path=inp.path)
    s.dirs, s.files, s.symlinks, s.other, s.bytes, s.errors = totals
    return s


def scan_input(
    conn,
    inp: Input,
    disks: Disks,
    progress: float = 15.0,
    cores: int = DEFAULT_CORES,
    restart: bool = False,
    checkpoint: float | None = None,
    accept_missing: bool = False,
) -> ScanStats:
    inp = with_excludes(conn, inp, restart)
    pending = store.pending_scan(conn, inp.path)
    if pending and restart:
        with transaction(conn):
            store.discard_scan(conn, pending[0])
            store.prune(conn)
        pending = None
    reason = changed_filesystem(conn, inp)
    if reason:
        raise DupError(reason)
    store.begin(conn)
    try:
        if pending:
            scan_id, checkpoint_at, phase = pending
            rows = store.load_stack(conn, scan_id) if phase == "list" else []
            what = f"{len(rows):,} folders left to list" if phase == "list" else "examining files"
            logger.info(
                f"resuming the scan of {show_path(inp.path)} from its checkpoint of"
                f" {checkpoint_at} ({what})"
            )
        else:
            # Created inside the transaction: interrupted before its first checkpoint, the
            # scan leaves nothing behind and simply starts over next time.
            scan_id = store.create_scan(conn, inp.path, inp.mounted, now(), inp.excludes)
            phase, rows = "list", []
        scanner = _Scanner(conn, inp, scan_id, disks, progress, cores, list(rows), checkpoint)
        if pending:
            scanner.stats.resumed = True
        else:
            scanner.start()
        if phase == "list":
            scanner.list_pass()
            store.set_scan_phase(conn, scan_id, "stat")
            scanner.commit_point()  # pass 1 is safe from here on
        else:
            store.redo_linked(conn, scan_id)
        scanner.stat_pass()
        lost = [] if accept_missing else store.scan_losses(conn, scan_id, inp.path)
        if lost:
            store.discard_scan(conn, scan_id)
            store.commit(conn)
            raise DupError(_lost_message(inp.path, lost))
        stats = _finalize(conn, inp, scan_id)
        store.commit(conn)
    except BaseException:
        store.rollback(conn)  # back to the last checkpoint
        raise
    stats.resumed = scanner.stats.resumed
    return stats


def with_excludes(conn, inp: Input, restart: bool = False) -> Input:
    """The input with the patterns its scan will use: the ones given, else the ones saved. An
    interrupted scan keeps the patterns it started with."""
    saved, started = store.saved_excludes(conn, inp.path)
    given = None if inp.excludes is None else sorted(set(inp.excludes))
    if started is not None and not restart:
        if given is not None and given != started:
            was = ", ".join(show_path(p) for p in started) or "none"
            raise DupError(
                f"the interrupted scan of {show_path(inp.path)} was started with other exclude"
                f" patterns ({was}). Resume it without --exclude, or pass --restart to start"
                " over with the new ones"
            )
        given = started
    elif given is None:
        given = saved or []
    return replace(inp, excludes=tuple(given))


def _lost_message(path: bytes, lost: list[tuple[bytes, str]]) -> str:
    shown = "; ".join(f"{show_path(p)} {why}" for p, why in lost[:3])
    more = f"; and {len(lost) - 3:,} more" if len(lost) > 3 else ""
    return (
        f"this scan of {show_path(path)} read less than the last one ({shown}{more}). Replacing"
        " the input now would drop those files and their hashes, so the index is left as it"
        " was. Scan again with the access the last scan had (sudo? is everything mounted?),"
        " or pass --accept-missing if they are really gone"
    )


def scan(
    conn,
    inputs: Sequence[Input],
    *,
    disks: Disks | None = None,
    progress: float = 15.0,
    cores: int = DEFAULT_CORES,
    restart: bool = False,
    checkpoint: float | None = None,
    accept_missing: bool = False,
) -> list[ScanStats]:
    """Scan each input in turn, adding it to the index or replacing it there."""
    disks = disks or Disks()
    check_overlap(inputs, store.known_paths(conn))
    for inp in inputs:  # refuse before scanning anything, not halfway through
        reason = changed_filesystem(conn, inp, include_pending=not restart)
        if reason:
            raise DupError(reason)
        with_excludes(conn, inp, restart)
    return [
        scan_input(conn, inp, disks, progress, cores, restart, checkpoint, accept_missing)
        for inp in inputs
    ]


def _candidates(target: str) -> list[bytes]:
    """The paths an input named like this may be stored under: as typed, then where that
    leads."""
    typed = os.path.abspath(os.fsencode(target))
    real = os.path.realpath(os.fsencode(target))
    return [typed] if real == typed else [typed, real]


def find_input(conn, target: str) -> tuple[int, bytes] | None:
    return store.find_input(conn, _candidates(target))


def forget(conn, targets: Sequence[str]) -> list[bytes]:
    """Remove inputs from the index, with any unfinished scan of them. Nothing on the disks
    is touched."""
    input_ids, scan_ids, paths = [], [], []
    for t in targets:
        for candidate in _candidates(t):
            hit = store.find_input(conn, [candidate])
            pending = store.find_scan(conn, [candidate])
            if hit or pending:
                break
        if hit is None and pending is None:
            raise DupError(f"{t} isn't an input in the index (see `dup status`)")
        if hit:
            input_ids.append(hit[0])
        if pending:
            scan_ids.append(pending[0])
        paths.append(hit[1] if hit else pending[1])
    store.forget(conn, input_ids, scan_ids)
    return paths
