"""Stage 2: hash only what could be a duplicate.

By default (the folder is the unit of deduplication) only files inside a folder that could be
a duplicate are hashed, each fully and once, in inode order: inside that scope most files
really are copies, so a cheap partial hash would rarely rule one out. With --all every file
whose size is shared is hashed in two phases: a partial hash (first and last 64 KiB; files of
128 KiB or less are read whole, which also gives their full hash), then a full hash where
(size, partial hash) collides.

The scope (store.compute_hash_scope): a folder whose list of file sizes nobody else shares
can't be an exact duplicate, so its files' hashes can't change any result of `report`.

Files are hashed in a pool of worker processes (workers.hash_batch), so hashing runs on
several cores. Results are appended to `hash_results` every few seconds and merged into
`inodes` by fold_hashes() between phases and at the end. A stop doesn't wait for that merge:
an interrupted run's results stay in hash_results, and store.connect merges them next time.
An interrupted run loses at most the files being hashed at that moment.

Only connected inputs are read. A file whose every copy is on a disk that isn't connected is
skipped and counted; it waits for a later run.
"""

import logging
import time
from concurrent.futures import FIRST_COMPLETED, Future, wait
from dataclasses import dataclass, field

from dup import DupError, store, workers
from dup.inputs import Disks
from dup.scan import online_inputs, worker_pool
from dup.store import DEFAULT_CORES, transaction
from dup.util import Ticker, fmt_bytes, fmt_duration

logger = logging.getLogger(__name__)


PAGE = 20_000
COMMIT_EVERY = 5.0
# Batches several times the workers' lookahead, so it stays full for most of each batch.
BATCH_FILES = 4 * workers.AHEAD_FILES
BATCH_BYTES = 2 * workers.AHEAD_BYTES


@dataclass
class HashStats:
    partial_files: int = 0
    full_files: int = 0
    bytes_read: int = 0
    errors: int = 0
    offline: int = 0  # files skipped because no copy is on a connected input
    offline_inputs: list[bytes] = field(default_factory=list)


def _run_phase(conn, pool, phase: str, online: set[int], cores: int, progress: float,
               stats: HashStats) -> None:  # fmt: skip
    with transaction(conn):
        store.fold_hashes(conn)
    # Each candidate is read through one of its copies on a connected input.
    n_cand, total_files, total_bytes = store.prepare_hash_todo(
        conn, phase, sorted(online), workers.SMALL
    )
    stats.offline += n_cand - total_files
    if total_files == 0:
        store.drop_hash_todo(conn)
        return
    logger.info(f"hash {phase}: {total_files:,} files, {fmt_bytes(total_bytes)} to read")

    done_files = done_bytes = 0
    results: list[list] = [[] for _ in store.RESULT_COLUMNS]
    last_write = time.monotonic()
    ticker = Ticker(progress)

    def write() -> None:
        nonlocal last_write
        if results[0]:
            store.append_hash_results(conn, results)
            for col in results:
                col.clear()
        last_write = time.monotonic()

    def collect(futures, stopping: bool = False) -> None:
        nonlocal done_files, done_bytes
        for fut in futures:
            if fut.cancelled():
                continue
            failure = fut.exception()
            if failure is not None:
                if stopping:
                    continue
                raise DupError(
                    f"a hash worker failed ({type(failure).__name__}: {failure}); its files"
                    " aren't hashed. The hashes finished so far are saved: run `dup hash` again"
                ) from failure
            for fs, ino, size, mtime_ns, partial, full, error, read in fut.result():
                for col, value in zip(results, (fs, ino, size, mtime_ns, partial, full, error),
                                      strict=True):  # fmt: skip
                    col.append(value)
                done_files += 1
                done_bytes += read
                stats.bytes_read += read
                if error is not None:
                    stats.errors += 1
                elif phase == "partial":
                    stats.partial_files += 1
                else:
                    stats.full_files += 1
        if time.monotonic() - last_write >= COMMIT_EVERY:
            write()
        if ticker.due():
            elapsed = ticker.elapsed()
            rate = done_bytes / elapsed if elapsed else 0
            eta = (total_bytes - done_bytes) / rate if rate else 0
            logger.info(
                f"hash {phase}: {done_files:,}/{total_files:,} files, "
                f"{fmt_bytes(done_bytes)}/{fmt_bytes(total_bytes)}, "
                f"{fmt_bytes(rate)}/s, ETA {fmt_duration(eta)}"
            )

    pending: set[Future] = set()
    batch: list[tuple] = []
    batch_bytes = 0

    def submit() -> None:
        nonlocal batch, batch_bytes, pending
        while len(pending) >= cores * 2:
            finished, pending = wait(pending, return_when=FIRST_COMPLETED)
            collect(finished)
        pending.add(pool.submit(workers.hash_batch, phase, batch))
        batch, batch_bytes = [], 0

    try:
        last_n = 0
        while True:
            page = store.hash_todo_page(conn, last_n, PAGE)
            if not page:
                break
            last_n = page[-1][0]
            for _, *item in page:  # (fs, ino, size, mtime_ns, path)
                size = item[2]
                batch.append(tuple(item))
                batch_bytes += min(size, workers.SMALL) if phase == "partial" else size
                if len(batch) >= BATCH_FILES or batch_bytes >= BATCH_BYTES:
                    submit()
        if batch:
            submit()
        while pending:
            finished, pending = wait(pending, return_when=FIRST_COMPLETED)
            collect(finished)
    finally:
        # On an interrupt or an error, keep the batches already done; the workers are killed
        # (worker_pool) and the batches they were on are redone by the next run.
        collect([fut for fut in pending if fut.done()], stopping=True)
        write()
        store.drop_hash_todo(conn)


def hash_files(conn, *, cores: int = DEFAULT_CORES, progress: float = 15.0,
               disks: Disks | None = None, all_files: bool = False,
               everything: bool = False) -> HashStats:  # fmt: skip
    """Hash what the chosen mode asks for: by default the files in folders that could be
    duplicates (one `direct` phase), with `all_files` every file whose size is shared (a
    partial, then a full phase), with `everything` every file without a full hash (`every`)."""
    stats = HashStats()
    cores = max(1, cores)
    if not all_files and not everything:
        ticker = Ticker(progress)
        if store.ensure_hash_scope(
            conn, lambda d, m: ticker.due() and logger.info(f"hash scope: sizes, depth {d} of {m}")
        ):
            sc = store.scope_summary(conn)
            logger.info(
                f"hash scope: {sc.in_scope:,} files ({fmt_bytes(sc.in_scope_bytes)}) are in"
                f" folders that could be duplicates, out of {sc.shared:,}"
                f" ({fmt_bytes(sc.shared_bytes)}) with a shared size; only those are hashed"
                " (--all hashes every one)"
            )
    online = online_inputs(conn, disks or Disks())
    with transaction(conn):
        again = store.retry_failed(conn, sorted(online))
    if again:
        logger.info(f"hash: {again:,} files that couldn't be read before get another try")
    stats.offline_inputs = [
        path for input_id, path, _ in store.input_mounts(conn) if input_id not in online
    ]
    with worker_pool(cores) as pool:
        phases = ("every",) if everything else ("partial", "full") if all_files else ("direct",)
        for phase in phases:
            _run_phase(conn, pool, phase, online, cores, progress, stats)
    with transaction(conn):  # only after a finished run; see the module docstring
        store.fold_hashes(conn)
    return stats
