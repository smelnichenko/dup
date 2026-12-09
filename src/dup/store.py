"""The index, and every SQL statement dup runs. No other module talks to the database.

The index is one DuckDB file. DuckDB is an embedded analytical database: every stage works on
whole tables with joins and grouped queries, never one row at a time, which is what lets it
handle hundreds of millions of entries. So the big tables have no indexes or constraints; ids
come from the scanner or from sequences.

Values are always passed as bound parameters (`?` or `$name`), never pasted into SQL text; the
only SQL assembled in Python is from fixed constants (table and column names, query
fragments). Paths and names are BLOBs (raw bytes from the filesystem), because old backups can
hold names that aren't valid UTF-8.

Tables:
  inputs        the folders the user asked to scan; each is scanned, rescanned and forgotten
                on its own, and its identity is its path
  entries       one row per filesystem entry; depth is 0 at the input folder. `fs` is the
                disk: a number of the index's own (next_disk_id), new for each device number
                a running scan meets, because device numbers mean nothing across scans
  inodes        one row per (disk, inode number): size, mtime and hashes. Hardlinks share one
                row. A rescan gives its files new rows; commit_scan copies the hashes of the
                files whose path, size and mtime are unchanged.
  hash_results  hashes appended while `hash` runs, merged into inodes by fold_hashes()
  scans         scans in progress (or interrupted), in two passes: `list` walks the folders
                into scan_names (scan_stack holds folders still to list), then `stat`
                lstats every non-folder in inode order into scan_stats. Only on completion
                do they replace their input's rows in entries.
  dirs          one row per directory: signature and totals, written by sign_dirs()
  meta          key/value facts (schema version, generation counters, dirsig options)
"""

import contextlib
import os
import stat
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import NamedTuple

import duckdb

from dup import DupError

DEFAULT_CORES = max(1, (os.cpu_count() or 2) // 2)
DEFAULT_MEMORY = "50%"

ENTRY_COLUMNS = (
    "id", "parent", "name", "path", "kind", "input", "fs", "ino", "size", "alloc", "mtime_ns",
    "depth", "target", "error",
)  # fmt: skip
STACK_COLUMNS = ("scan", "id", "parent", "name", "path", "fs", "depth", "d_ino")
NAME_COLUMNS = ("scan", "id", "parent", "name", "path", "kind", "fs", "ino", "d_ino", "depth",
                "error")  # fmt: skip
STAT_COLUMNS = ("scan", "id", "kind", "fs", "ino", "size", "alloc", "mtime_ns", "target", "error",
                "nlink")  # fmt: skip
RESULT_COLUMNS = ("fs", "ino", "size", "mtime_ns", "partial", "full_hash", "error")

# The schema lives in Alembic revisions: migrations/versions/ (0001_initial.py is the base).
MIGRATIONS = Path(__file__).parent / "migrations"


def connect(
    path: str | os.PathLike,
    *,
    create: bool = False,
    cores: int = DEFAULT_CORES,
    memory: str = DEFAULT_MEMORY,
) -> duckdb.DuckDBPyConnection:
    """Open the index. Transactions are explicit: use `transaction()`."""
    path = Path(path).absolute()
    if path.is_dir():
        raise DupError(f"{path} is a folder; --db names the index file")
    if "?" in str(path):
        raise DupError(f"the index path can't contain '?': {path}")
    if not create and not path.exists():
        raise DupError(f"no index at {path}: run `dup scan` first")
    if path.exists() and path.open("rb").read(16) == b"SQLite format 3\x00":
        raise DupError(f"{path} is an index from an older dup (SQLite); delete it and scan again")
    _upgrade_schema(path)
    config = {
        "threads": max(1, cores),
        "memory_limit": memory,
        # Spill files go next to the index, on the same disk, never into /tmp, which is often
        # a RAM disk.
        "temp_directory": f"{path}.tmp",
        "preserve_insertion_order": False,
    }
    try:
        conn = duckdb.connect(str(path), config=config)
    except duckdb.IOException as e:
        if _held_by_another(e):
            raise DupError(
                f"{path} is in use by another dup process (probably a scan or hash still running);"
                " try again when it has finished"
            ) from None
        raise DupError(f"can't open {path}: {e}") from None
    # An interrupted `hash` leaves its last results in hash_results (a stop doesn't wait for
    # the merge): merge them here, once, so every command sees every hash.
    if conn.execute("SELECT count(*) FROM hash_results").fetchone()[0]:
        with transaction(conn):
            fold_hashes(conn)
    return conn


def _upgrade_schema(path: Path) -> None:
    """Apply the Alembic revisions (migrations/versions) the index lacks, all of them to a new
    file. Runs before duckdb.connect; Alembic's connection is closed by then."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy.engine import URL

    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    cfg.set_main_option("path_separator", "os")
    url = URL.create("duckdb", database=str(path)).render_as_string(hide_password=False)
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    try:
        command.upgrade(cfg, "head")
    except Exception as e:
        if not _held_by_another(e):
            raise
        raise DupError(
            f"{path} is in use by another dup process (probably a scan or hash still running);"
            " try again when it has finished"
        ) from None


def _held_by_another(error: Exception) -> bool:
    """Is this DuckDB's "another process holds the lock"? Other open errors, such as a damaged
    file, mention blocks, so the word alone doesn't tell."""
    text = str(error).lower()
    return "could not set lock" in text or "conflicting lock" in text


@contextlib.contextmanager
def transaction(conn: duckdb.DuckDBPyConnection) -> Iterator[duckdb.DuckDBPyConnection]:
    """DuckDB has no nested transactions: only the outermost caller opens one."""
    conn.execute("BEGIN")
    try:
        yield conn
    except BaseException:
        rollback(conn)
        raise
    conn.execute("COMMIT")


def get_meta(conn, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", [key]).fetchone()
    return row[0] if row else default


def set_meta(conn, key: str, value: object) -> None:
    conn.execute("DELETE FROM meta WHERE key = ?", [key])
    conn.execute("INSERT INTO meta VALUES (?, ?)", [key, str(value)])


def append(conn, table: str, columns: Sequence[str], values: Sequence[list]) -> None:
    """Insert rows given as one Python list per column, in a single statement. DuckDB's
    executemany manages only about 160 rows a second; this manages about 100,000."""
    if not values or not values[0]:
        return
    picks = ", ".join(f"unnest(${i + 1})" for i in range(len(columns)))
    conn.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) SELECT {picks}", [list(v) for v in values]
    )


def fix_owner(path: str | os.PathLike, suffixes: tuple[str, ...] = ("", ".wal", ".tmp")) -> None:
    """Under sudo, hand files we wrote back to the invoking user, so they can use them
    without root. Only ever our own: the file itself (never a folder, never through a link)
    and, for the ".tmp" suffix, DuckDB's spill folder with what is in it."""
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if not hasattr(os, "geteuid") or os.geteuid() != 0 or not uid or not gid:
        return
    for suffix in suffixes:
        target = f"{os.fspath(path)}{suffix}"
        with contextlib.suppress(OSError):
            mode = os.lstat(target).st_mode
            if stat.S_ISREG(mode):
                os.lchown(target, int(uid), int(gid))
            elif suffix == ".tmp" and stat.S_ISDIR(mode):
                os.lchown(target, int(uid), int(gid))
                for root, dirs, files in os.walk(target):
                    for name in dirs + files:
                        with contextlib.suppress(OSError):
                            os.lchown(os.path.join(root, name), int(uid), int(gid))


def begin(conn) -> None:
    conn.execute("BEGIN")


def commit(conn) -> None:
    conn.execute("COMMIT")


def rollback(conn) -> None:
    """Back to the last commit. DuckDB ends a transaction itself after some errors and on an
    interrupt, and a second error here would hide the first."""
    with contextlib.suppress(duckdb.Error):
        conn.execute("ROLLBACK")


def next_gen(conn) -> int:
    """The inputs changed: bump the generation, which marks directory signatures stale."""
    gen = int(get_meta(conn, "scan_gen", "0")) + 1
    set_meta(conn, "scan_gen", gen)
    conn.execute("DELETE FROM dirs")
    conn.execute("DELETE FROM meta WHERE key IN ('dirsig_gen', 'dirsig_names', 'dirsig_hash_gen')")
    return gen


def signatures_stale(conn) -> str | None:
    """Why the directory signatures need a `dirsig` run, or None if they are up to date. They
    are made from the files' hashes, so both a scan and a hash run that saved results outdate
    them."""
    if get_meta(conn, "dirsig_gen") != get_meta(conn, "scan_gen"):
        return "the inputs changed since the last one"
    if get_meta(conn, "dirsig_hash_gen", "0") != get_meta(conn, "hash_gen", "0"):
        return "files were hashed since the last one"
    return None


def require_signatures(conn) -> None:
    """Reports need a scan and up-to-date directory signatures."""
    scan_gen = get_meta(conn, "scan_gen")
    has_inputs = conn.execute("SELECT count(*) FROM inputs").fetchone()[0]
    if scan_gen is None or not has_inputs:
        raise DupError("nothing scanned yet: run `dup scan` first")
    why = signatures_stale(conn)
    if why:
        raise DupError(f"directory signatures are missing or stale ({why}): run `dup dirsig`")


# ---- inputs, disks and scans -------------------------------------------------------------


def known_paths(conn) -> list[bytes]:
    """Folders in the index, plus those with an interrupted scan."""
    rows = conn.execute("SELECT path FROM inputs UNION SELECT path FROM scans").fetchall()
    return [p for (p,) in rows]


def input_mounts(conn) -> list[tuple[int, bytes, bool | None]]:
    """(id, path, was a mount point when scanned) of every input, by path. The last is None
    for an input scanned before that was recorded."""
    return conn.execute("SELECT id, path, mounted FROM inputs ORDER BY path").fetchall()


def list_inputs(conn) -> list[tuple]:
    """(id, path, scanned at, files, bytes, errors) of every input, by path."""
    return conn.execute(
        "SELECT id, path, scanned_at, files, bytes, errors FROM inputs ORDER BY path"
    ).fetchall()


def load_inputs(conn) -> list[tuple]:
    """(path, scanned at, files, bytes) of every input, by path."""
    return conn.execute(
        "SELECT path, scanned_at, files, bytes FROM inputs ORDER BY path"
    ).fetchall()


def recorded_mount(conn, path: bytes, include_pending: bool = True):
    """[(table, was a mount point)] recorded for this folder by a finished input and by an
    unfinished scan."""
    found = []
    tables = ("inputs", "scans") if include_pending else ("inputs",)
    for table in tables:
        row = conn.execute(f"SELECT mounted FROM {table} WHERE path = ?", [path]).fetchone()
        if row is not None:
            found.append((table, row[0]))
    return found


def find_input(conn, candidates: Sequence[bytes]) -> tuple[int, bytes] | None:
    """The first of `candidates` that is stored, with its id."""
    stored = {p: i for i, p in conn.execute("SELECT id, path FROM inputs").fetchall()}
    for path in candidates:
        if path in stored:
            return stored[path], path
    return None


def find_scan(conn, candidates: Sequence[bytes]) -> tuple[int, bytes] | None:
    """The first of `candidates` that is stored, with its id."""
    stored = {p: i for i, p in conn.execute("SELECT id, path FROM scans").fetchall()}
    for path in candidates:
        if path in stored:
            return stored[path], path
    return None


def next_disk_id(conn) -> int:
    """A number for a disk a running scan has just met (`fs` in entries and inodes)."""
    return conn.execute("SELECT nextval('filesystems_id')").fetchone()[0]


def pending_scan(conn, path: bytes) -> tuple[int, str | None, str] | None:
    """(id, last checkpoint, phase) of an unfinished scan of this folder."""
    return conn.execute(
        "SELECT id, checkpoint_at, phase FROM scans WHERE path = ?", [path]
    ).fetchone()


def set_scan_phase(conn, scan_id: int, phase: str) -> None:
    conn.execute("UPDATE scans SET phase = ? WHERE id = ?", [phase, scan_id])


def pending_scans(conn) -> list[tuple]:
    """(path, phase, names listed, folders left to list, entries stat'ed, started, last
    checkpoint) of unfinished scans."""
    return conn.execute(
        "SELECT s.path, s.phase, (SELECT count(*) FROM scan_names n WHERE n.scan = s.id),"
        " (SELECT count(*) FROM scan_stack k WHERE k.scan = s.id),"
        " (SELECT count(*) FROM scan_stats t WHERE t.scan = s.id), s.started_at,"
        " s.checkpoint_at FROM scans s ORDER BY s.path"
    ).fetchall()


def create_scan(
    conn, path: bytes, mounted: bool, started_at: str, excludes: Sequence[bytes] = ()
) -> int:
    return conn.execute(
        "INSERT INTO scans (path, mounted, started_at, excludes)"
        " VALUES (?, ?, ?, CAST(? AS BLOB[])) RETURNING id",
        [path, mounted, started_at, list(excludes)],
    ).fetchone()[0]


def saved_excludes(conn, path: bytes) -> tuple[list[bytes] | None, list[bytes] | None]:
    """The exclude patterns saved for this folder by its input and by its unfinished scan;
    None where there is no such input or scan."""
    found = []
    for table in ("inputs", "scans"):
        row = conn.execute(f"SELECT excludes FROM {table} WHERE path = ?", [path]).fetchone()
        found.append(None if row is None else sorted(row[0] or []))
    return found[0], found[1]


def input_excludes(conn) -> dict[bytes, list[bytes]]:
    rows = conn.execute("SELECT path, excludes FROM inputs").fetchall()
    return {path: sorted(excludes or []) for path, excludes in rows}


def load_stack(conn, scan_id: int) -> list[tuple]:
    """Folders an unfinished scan still has to list: (id, parent, name, path, fs, depth,
    d_ino)."""
    columns = ", ".join(STACK_COLUMNS[1:])  # the same order save_checkpoint writes
    return conn.execute(f"SELECT {columns} FROM scan_stack WHERE scan = ?", [scan_id]).fetchall()


def next_entry_id(conn) -> int:
    return conn.execute(
        "SELECT COALESCE(max(m), 0) + 1 FROM (SELECT max(id) AS m FROM entries"
        " UNION ALL SELECT max(id) FROM scan_names UNION ALL SELECT max(id) FROM scan_stack)"
    ).fetchone()[0]


def append_scan_names(conn, columns: Sequence[list]) -> None:
    append(conn, "scan_names", NAME_COLUMNS, columns)


def append_scan_stats(conn, columns: Sequence[list]) -> None:
    append(conn, "scan_stats", STAT_COLUMNS, columns)


def prepare_stat_todo(conn, scan_id: int) -> tuple[int, int]:
    """Build temp table `stat_todo`: the non-folders of a scan not stat'ed yet, numbered by
    disk and then by the inode number readdir gave. Returns (left to stat, total
    non-folders)."""
    conn.execute(
        "CREATE OR REPLACE TEMP TABLE stat_todo AS"
        " SELECT row_number() OVER (ORDER BY n.fs, n.d_ino, n.parent, n.id) AS k, n.id, n.path"
        " FROM scan_names n"
        " WHERE n.scan = $scan AND n.kind <> 'd'"
        " AND NOT EXISTS (SELECT 1 FROM scan_stats s WHERE s.scan = n.scan AND s.id = n.id)",
        {"scan": scan_id},
    )
    left = conn.execute("SELECT count(*) FROM stat_todo").fetchone()[0]
    total = conn.execute(
        "SELECT count(*) FROM scan_names WHERE scan = ? AND kind <> 'd'", [scan_id]
    ).fetchone()[0]
    return left, total


def redo_linked(conn, scan_id: int) -> int:
    """Forget what pass 2 recorded about files with more than one name, so that a resumed
    pass 2 examines them again. Each run of a scan numbers the disks anew, and the names of
    one file must all carry the same number or they would count as separate files."""
    n = conn.execute(
        "SELECT count(*) FROM scan_stats WHERE scan = ? AND nlink > 1", [scan_id]
    ).fetchone()[0]
    if n:
        conn.execute("DELETE FROM scan_stats WHERE scan = ? AND nlink > 1", [scan_id])
    return n


SCAN_LOSSES = """
SELECT n.path, 'could be read last time and can''t be now: ' || n.error
FROM scan_names n JOIN entries o ON o.path = n.path AND o.input = $input AND o.kind = 'd'
WHERE n.scan = $scan AND n.kind = 'd' AND n.error IS NOT NULL AND o.error IS NULL
UNION ALL
SELECT n.path, 'held another disk last time and is empty now'
FROM scan_names n JOIN scan_names pn ON pn.scan = n.scan AND pn.id = n.parent
JOIN entries o ON o.path = n.path AND o.input = $input AND o.kind = 'd'
JOIN entries po ON po.id = o.parent
WHERE n.scan = $scan AND n.kind = 'd' AND n.error IS NULL
  AND o.fs <> po.fs AND n.fs = pn.fs
  AND EXISTS (SELECT 1 FROM entries c WHERE c.parent = o.id)
  AND NOT EXISTS (SELECT 1 FROM scan_names c WHERE c.scan = n.scan AND c.parent = n.id)
ORDER BY 1
"""


def scan_losses(conn, scan_id: int, path: bytes) -> list[tuple[bytes, str]]:
    """What a finished scan could read less of than the input's last scan: (folder, why).
    Replacing the input then would drop the entries and the hashes of everything below."""
    row = conn.execute("SELECT id FROM inputs WHERE path = ?", [path]).fetchone()
    if row is None:
        return []
    params = {"input": row[0], "scan": scan_id}
    found = conn.execute(SCAN_LOSSES, params).fetchall()
    had, has = conn.execute(
        "SELECT (SELECT count(*) FROM entries WHERE input = $input AND kind = 'f'),"
        " (SELECT count(*) FROM scan_stats WHERE scan = $scan AND kind = 'f')",
        params,
    ).fetchone()
    if had and not has and not found:
        found = [(path, f"had {had:,} files last time and has none now")]
    return found


def stat_todo_page(conn, after: int, limit: int) -> list[tuple[int, int, bytes]]:
    """The next `limit` items of `stat_todo`: (k, id, path)."""
    return conn.execute(
        "SELECT k, id, path FROM stat_todo WHERE k > ? ORDER BY k LIMIT ?", [after, limit]
    ).fetchall()


def drop_stat_todo(conn) -> None:
    with contextlib.suppress(duckdb.Error):
        conn.execute("DROP TABLE IF EXISTS stat_todo")


def save_checkpoint(conn, scan_id: int, stack: Sequence[tuple], at: str) -> None:
    """Replace the scan's stack of folders to list and note the time; the caller commits."""
    conn.execute("DELETE FROM scan_stack WHERE scan = ?", [scan_id])
    if stack:
        cols = [list(c) for c in zip(*stack, strict=True)]
        append(conn, "scan_stack", STACK_COLUMNS, [[scan_id] * len(stack)] + cols)
    conn.execute("UPDATE scans SET checkpoint_at = ? WHERE id = ?", [at, scan_id])


def discard_scan(conn, scan_id: int) -> None:
    conn.execute("DELETE FROM scan_names WHERE scan = ?", [scan_id])
    conn.execute("DELETE FROM scan_stats WHERE scan = ?", [scan_id])
    conn.execute("DELETE FROM scan_stack WHERE scan = ?", [scan_id])
    conn.execute("DELETE FROM scans WHERE id = ?", [scan_id])


def input_totals(conn, input_id: int) -> tuple[int, int, int, int, int, int]:
    """(dirs, files, symlinks, other, bytes, errors) of an input's entries."""
    return conn.execute(
        "SELECT count(*) FILTER (kind = 'd'), count(*) FILTER (kind = 'f'),"
        " count(*) FILTER (kind = 'l'), count(*) FILTER (kind IN ('o', 'x')),"
        " COALESCE(sum(size) FILTER (kind = 'f'), 0), count(*) FILTER (error IS NOT NULL)"
        " FROM entries WHERE input = ?",
        [input_id],
    ).fetchone()


def remember_hashes(conn, input_id: int) -> None:
    """Temp table `old_hashes`: the hashes of an input's files by path, each with the size and
    mtime it was taken at. Built before a rescan replaces the input's rows."""
    conn.execute(
        "CREATE OR REPLACE TEMP TABLE old_hashes AS"
        " SELECT e.path, i.size, i.mtime_ns, i.partial, i.full_hash"
        " FROM entries e JOIN inodes i ON i.fs = e.fs AND i.ino = e.ino"
        " WHERE e.input = ? AND e.kind = 'f'"
        " AND (i.partial IS NOT NULL OR i.full_hash IS NOT NULL)",
        [input_id],
    )


def merge_inodes(conn, input_id: int) -> None:
    """Give an input's files, just scanned, their rows in `inodes`. A file keeps the hashes
    it had (`old_hashes`) when it is at the same path with the same size and mtime as before.
    Nothing is matched by disk or inode number: those mean nothing from one scan to the next.
    A hardlinked file keeps a hash only if every one of its paths that had one agrees."""
    conn.execute(
        "CREATE OR REPLACE TEMP TABLE new_inodes AS SELECT fs, ino, any_value(size) AS size,"
        " any_value(mtime_ns) AS mtime_ns, any_value(alloc) AS alloc FROM entries"
        " WHERE input = ? AND kind = 'f' GROUP BY fs, ino",
        [input_id],
    )
    conn.execute(
        "CREATE OR REPLACE TEMP TABLE kept AS SELECT e.fs, e.ino,"
        " CASE WHEN count(o.partial) = count(*) AND min(o.partial) = max(o.partial)"
        "      THEN min(o.partial) END AS partial,"
        " CASE WHEN count(o.full_hash) = count(*) AND min(o.full_hash) = max(o.full_hash)"
        "      THEN min(o.full_hash) END AS full_hash"
        " FROM entries e JOIN old_hashes o"
        "   ON o.path = e.path AND o.size = e.size AND o.mtime_ns = e.mtime_ns"
        " WHERE e.input = ? AND e.kind = 'f' GROUP BY e.fs, e.ino",
        [input_id],
    )
    conn.execute(
        "INSERT INTO inodes (fs, ino, size, mtime_ns, alloc, partial, full_hash, error)"
        " SELECT n.fs, n.ino, n.size, n.mtime_ns, n.alloc, k.partial, k.full_hash, NULL"
        " FROM new_inodes n LEFT JOIN kept k ON k.fs = n.fs AND k.ino = n.ino"
    )
    for table in ("new_inodes", "kept", "old_hashes"):
        conn.execute(f"DROP TABLE {table}")


def prune(conn) -> None:
    """Drop inodes no entry uses."""
    conn.execute(
        "DELETE FROM inodes WHERE NOT EXISTS (SELECT 1 FROM entries e"
        " WHERE e.fs = inodes.fs AND e.ino = inodes.ino AND e.kind = 'f')"
    )


# A finished scan's entries: folders as listed in pass 1, everything else with its pass 2
# stat (a name pass 2 never reached can't happen in a finished scan, but is marked unreadable).
FINISHED_ENTRIES = """
SELECT n.id, n.parent, n.name, n.path,
    CASE WHEN n.kind = 'd' THEN 'd' ELSE COALESCE(s.kind, 'x') END,
    $input::INTEGER,
    CASE WHEN n.kind = 'd' THEN n.fs ELSE COALESCE(s.fs, n.fs) END,
    CASE WHEN n.kind = 'd' THEN n.ino ELSE s.ino END,
    s.size, s.alloc, s.mtime_ns, n.depth, s.target,
    CASE WHEN n.kind = 'd' THEN n.error
         WHEN s.id IS NULL THEN 'never examined' ELSE s.error END
FROM scan_names n LEFT JOIN scan_stats s ON s.scan = n.scan AND s.id = n.id
WHERE n.scan = $scan
"""


def commit_scan(
    conn,
    scan_id: int,
    path: bytes,
    mounted: bool,
    scanned_at: str,
    excludes: Sequence[bytes] = (),
) -> tuple:
    """Make a finished scan the input for its folder: replace the input's previous rows with
    the scan's, carry the hashes of unchanged files over, prune, mark signatures stale.
    Returns the input's totals (dirs, files, symlinks, other, bytes, errors). The caller
    commits."""
    row = conn.execute("SELECT id FROM inputs WHERE path = ?", [path]).fetchone()
    if row:
        input_id = row[0]
    else:
        input_id = conn.execute(
            "INSERT INTO inputs (path, scanned_at, dirs, files, bytes, errors)"
            " VALUES (?, '', 0, 0, 0, 0) RETURNING id",
            [path],
        ).fetchone()[0]
    remember_hashes(conn, input_id)
    conn.execute("DELETE FROM entries WHERE input = ?", [input_id])
    conn.execute(f"INSERT INTO entries {FINISHED_ENTRIES}", {"input": input_id, "scan": scan_id})
    discard_scan(conn, scan_id)
    merge_inodes(conn, input_id)
    prune(conn)
    next_gen(conn)
    totals = input_totals(conn, input_id)
    dirs, files, _, _, size, errors = totals
    conn.execute(
        "UPDATE inputs SET mounted = ?, scanned_at = ?, dirs = ?, files = ?, bytes = ?,"
        " errors = ?, excludes = CAST(? AS BLOB[]) WHERE id = ?",
        [mounted, scanned_at, dirs, files, size, errors, list(excludes), input_id],
    )
    return totals


def forget(conn, input_ids: Sequence[int], scan_ids: Sequence[int]) -> None:
    """Remove inputs and unfinished scans from the index (one transaction)."""
    with transaction(conn):
        fold_hashes(conn)
        for input_id in input_ids:
            conn.execute("DELETE FROM entries WHERE input = ?", [input_id])
            conn.execute("DELETE FROM inputs WHERE id = ?", [input_id])
        for scan_id in scan_ids:
            discard_scan(conn, scan_id)
        prune(conn)
        next_gen(conn)


# ---- hashes ------------------------------------------------------------------------------

# What still needs a hash.
#
# Scope mode (the default): the folder is the unit of deduplication, so only files inside a
# folder that could be a duplicate are hashed (see compute_hash_scope), and in one "direct"
# phase: inside the scope most files really are identical copies, so a partial hash would
# almost never rule one out and would only add random reads.
#
# --all: every file whose size is shared, in two phases: partial (first and last 64 KiB),
# then full where (size, partial) collides, or where the size matches a file that already has
# a full hash but no partial one (hashed directly in scope mode).
# A file that `--all` gave a partial hash needs no direct hash when that already rules it out:
# no other file has its size and partial hash, and no file of its size is, or is about to be,
# hashed directly (such a file has no partial hash to compare with).
DIRECT_TODO = """
SELECT i.fs, i.ino, i.size, i.mtime_ns FROM inodes i
LEFT JOIN (SELECT size, partial FROM inodes WHERE partial IS NOT NULL
           GROUP BY size, partial HAVING count(*) > 1) g
  ON g.size = i.size AND g.partial = i.partial
LEFT JOIN (SELECT DISTINCT size FROM inodes
           WHERE partial IS NULL AND error IS NULL AND (full_hash IS NOT NULL OR scope)) d
  ON d.size = i.size
WHERE i.size > 0 AND i.full_hash IS NULL AND i.error IS NULL AND i.scope
  AND i.size IN (SELECT size FROM inodes WHERE size > 0 AND scope GROUP BY size HAVING count(*) > 1)
  AND (i.partial IS NULL OR g.size IS NOT NULL OR d.size IS NOT NULL)
"""

PARTIAL_TODO = """
SELECT fs, ino, size, mtime_ns FROM inodes
WHERE size > 0 AND partial IS NULL AND full_hash IS NULL AND error IS NULL
  AND size IN (SELECT size FROM inodes WHERE size > 0 GROUP BY size HAVING count(*) > 1)
"""

FULL_TODO = """
SELECT i.fs, i.ino, i.size, i.mtime_ns FROM inodes i
LEFT JOIN (SELECT size, partial FROM inodes WHERE partial IS NOT NULL
           GROUP BY size, partial HAVING count(*) > 1) g
  ON g.size = i.size AND g.partial = i.partial
LEFT JOIN (SELECT DISTINCT size FROM inodes WHERE partial IS NULL AND full_hash IS NOT NULL) d
  ON d.size = i.size
WHERE i.full_hash IS NULL AND i.error IS NULL AND i.partial IS NOT NULL
  AND (g.size IS NOT NULL OR d.size IS NOT NULL)
"""

# --everything: every file that has no full hash yet, whatever its size, read once in full. For
# when the other copy isn't in the index yet (a disk about to be added and compared with
# `diff`): afterwards each new file whose size is already here needs only its own read.
EVERY_TODO = """
SELECT fs, ino, size, mtime_ns FROM inodes
WHERE size > 0 AND full_hash IS NULL AND error IS NULL
"""

TODO = {"direct": DIRECT_TODO, "partial": PARTIAL_TODO, "full": FULL_TODO, "every": EVERY_TODO}


def fold_hashes(conn) -> int:
    """Merge appended hash results into `inodes`, which outdates the directory signatures
    (`hash_gen`). Results for a file that changed since (another size or mtime) are dropped.
    Opens no transaction: callers decide."""
    n = conn.execute("SELECT count(*) FROM hash_results").fetchone()[0]
    if n:
        conn.execute(
            "UPDATE inodes SET partial = COALESCE(r.partial, inodes.partial),"
            " full_hash = COALESCE(r.full_hash, inodes.full_hash), error = r.error"
            " FROM (SELECT fs, ino, size, mtime_ns, max(partial) AS partial,"
            "       max(full_hash) AS full_hash, max(error) AS error"
            "       FROM hash_results GROUP BY fs, ino, size, mtime_ns) r"
            " WHERE inodes.fs = r.fs AND inodes.ino = r.ino AND inodes.size = r.size"
            " AND inodes.mtime_ns = r.mtime_ns"
        )
        conn.execute("DELETE FROM hash_results")
        set_meta(conn, "hash_gen", int(get_meta(conn, "hash_gen", "0")) + 1)
    return n


def remaining(conn, all_files: bool = False) -> int:
    """Files still to hash: in scope mode, those left for the direct phase; with all_files,
    those left for the partial phase plus the full phase (that part is only final once the
    partial phase is done). Call ensure_hash_scope() first."""
    if not all_files:
        return conn.execute(f"SELECT count(*) FROM ({DIRECT_TODO})").fetchone()[0]
    return sum(
        conn.execute(f"SELECT count(*) FROM ({q})").fetchone()[0] for q in (PARTIAL_TODO, FULL_TODO)
    )


CHANGED_SINCE_SCAN = (
    "changed since scan",
    "file is shorter than when it was scanned",
    "file is longer than when it was scanned",
    "size changed while reading",
)


def hash_error_count(conn) -> int:
    return conn.execute("SELECT count(*) FROM inodes WHERE error IS NOT NULL").fetchone()[0]


def changed_count(conn) -> int:
    """Files `hash` found changed since the scan: they stay unhashed until a rescan."""
    return conn.execute(
        "SELECT count(*) FROM inodes WHERE list_contains(?, error)", [list(CHANGED_SINCE_SCAN)]
    ).fetchone()[0]


def retry_failed(conn, online: Sequence[int]) -> int:
    """Clear the error of every file that failed in an earlier `hash` and has a path on a
    connected input, so this run reads it again. Files that changed since the scan keep
    theirs. Returns how many get another try. Opens no transaction."""
    conn.execute("CREATE OR REPLACE TEMP TABLE online (input INTEGER)")
    append(conn, "online", ("input",), [list(online)])
    where = (
        "error IS NOT NULL AND NOT list_contains($keep, error) AND EXISTS (SELECT 1 FROM entries e"
        " JOIN online o ON o.input = e.input WHERE e.fs = inodes.fs AND e.ino = inodes.ino"
        " AND e.kind = 'f')"
    )
    params = {"keep": list(CHANGED_SINCE_SCAN)}
    n = conn.execute(f"SELECT count(*) FROM inodes WHERE {where}", params).fetchone()[0]
    if n:
        conn.execute(f"UPDATE inodes SET error = NULL WHERE {where}", params)
    conn.execute("DROP TABLE online")
    return n


def prepare_hash_todo(conn, phase: str, online: Sequence[int],
                      small: int) -> tuple[int, int, int]:  # fmt: skip
    """Build temp table `todo` for a hash phase: each candidate inode with one readable path
    on a connected input, numbered for paging. Returns (candidates, files to read, bytes to
    read); candidates minus files are those whose copies are all offline."""
    conn.execute("CREATE OR REPLACE TEMP TABLE online (input INTEGER)")
    append(conn, "online", ("input",), [list(online)])
    conn.execute(f"CREATE OR REPLACE TEMP TABLE cand AS {TODO[phase]}")
    conn.execute(
        "CREATE OR REPLACE TEMP TABLE todo AS"
        " SELECT row_number() OVER (ORDER BY c.fs, c.ino) AS n, c.fs, c.ino, c.size,"
        "  c.mtime_ns, arg_min(e.path, e.id) AS path"
        " FROM cand c"
        " JOIN entries e ON e.fs = c.fs AND e.ino = c.ino AND e.kind = 'f'"
        " JOIN online o ON o.input = e.input"
        " GROUP BY c.fs, c.ino, c.size, c.mtime_ns"
    )
    n_cand = conn.execute("SELECT count(*) FROM cand").fetchone()[0]
    per_file = "least(size, $small)" if phase == "partial" else "size"
    files, size = conn.execute(
        f"SELECT count(*), COALESCE(sum({per_file}), 0) FROM todo",
        {"small": small} if phase == "partial" else {},
    ).fetchone()
    conn.execute("DROP TABLE cand")
    conn.execute("DROP TABLE online")
    return n_cand, files, size


def hash_todo_page(conn, after: int, limit: int) -> list[tuple]:
    """The next `limit` items of `todo`: (n, fs, ino, size, mtime_ns, path)."""
    return conn.execute(
        "SELECT n, fs, ino, size, mtime_ns, path FROM todo WHERE n > ? ORDER BY n LIMIT ?",
        [after, limit],
    ).fetchall()


def drop_hash_todo(conn) -> None:
    conn.execute("DROP TABLE IF EXISTS todo")


def append_hash_results(conn, columns: Sequence[list]) -> None:
    append(conn, "hash_results", RESULT_COLUMNS, columns)


# ---- directory signatures ----------------------------------------------------------------
# A directory's signature is sha256 of its children's tokens, sorted and joined with commas
# (tokens never contain commas, so the joined string is unambiguous):
#
#   F<full hash, hex>   a file with a full hash
#   U<fs>:<inode>       a file with a unique size or partial hash: it can't match anything, so
#                       neither can its directory. Hardlinks share the token.
#   E<entry id>         something unreadable: unique, so it never matches
#   L<md5 of target>    a symlink
#   D<signature>        a subdirectory
#
# Empty files, empty directories, fifos, sockets and devices are left out. Names are left out
# too, unless asked for (then each token is prefixed with the hex of its name and "/").
#
# The hash scope uses size signatures: the same template with S<size> as every readable file's
# token. Everything else is shared, so equal content always implies equal size signatures,
# which is what makes skipping files outside the scope safe.

TOKEN = """
CASE
    WHEN e.kind = 'f' THEN CASE
        WHEN e.error IS NOT NULL OR i.error IS NOT NULL THEN 'E' || CAST(e.id AS VARCHAR)
        ELSE {file} END
    WHEN e.kind = 'd' THEN 'D' || c.sig
    WHEN e.kind = 'l' THEN CASE
        WHEN e.error IS NOT NULL OR e.target IS NULL THEN 'E' || CAST(e.id AS VARCHAR)
        ELSE 'L' || md5(e.target) END
    ELSE 'E' || CAST(e.id AS VARCHAR)
END
"""
CONTENT_FILE = """CASE WHEN i.full_hash IS NOT NULL THEN 'F' || hex(i.full_hash)
             ELSE 'U' || CAST(e.fs AS VARCHAR) || ':' || CAST(e.ino AS VARCHAR) END"""
SIZE_FILE = "'S' || CAST(e.size AS VARCHAR)"
SIZE_INODES = (
    "(SELECT fs, ino, error FROM inodes WHERE error IS NOT NULL)"  # all a size token reads
)

SIGN_LEVEL = """
INSERT INTO {table}
WITH kids AS (
    SELECT e.parent AS id,
        {token} AS tok,
        CASE WHEN e.kind = 'f' THEN 1 WHEN e.kind = 'd' THEN c.files ELSE 0 END AS files,
        CASE WHEN e.kind = 'f' THEN e.size WHEN e.kind = 'd' THEN c.bytes ELSE 0 END AS bytes,
        CASE WHEN e.kind = 'f' THEN e.alloc WHEN e.kind = 'd' THEN c.alloc ELSE 0 END AS alloc
    FROM entries e
    LEFT JOIN {inodes} i ON e.kind = 'f' AND i.fs = e.fs AND i.ino = e.ino
    LEFT JOIN {table} c ON e.kind = 'd' AND c.id = e.id
    WHERE e.depth = $depth + 1
      AND ((e.kind = 'f' AND e.size > 0) OR (e.kind = 'd' AND c.sig IS NOT NULL)
           OR e.kind IN ('l', 'x'))
)
SELECT p.id,
    CASE WHEN p.error IS NOT NULL THEN sha256('E' || CAST(p.id AS VARCHAR))
         WHEN count(k.tok) = 0 THEN NULL
         ELSE sha256(string_agg(k.tok, ',' ORDER BY k.tok)) END,
    CASE WHEN p.error IS NOT NULL THEN 0 ELSE COALESCE(sum(k.files), 0) END,
    CASE WHEN p.error IS NOT NULL THEN 0 ELSE COALESCE(sum(k.bytes), 0) END,
    CASE WHEN p.error IS NOT NULL THEN 0 ELSE COALESCE(sum(k.alloc), 0) END
FROM entries p
LEFT JOIN kids k ON k.id = p.id
WHERE p.kind = 'd' AND p.depth = $depth
GROUP BY p.id, p.error
"""


def _sign_levels(conn, table: str, token: str, inodes: str,
                 on_level: Callable[[int, int], None] | None) -> None:  # fmt: skip
    """Fill `table` (shaped like dirs) with every directory's signature, one depth level at a
    time from the deepest."""
    sql = SIGN_LEVEL.format(table=table, token=token, inodes=inodes)
    max_depth = conn.execute("SELECT max(depth) FROM entries WHERE kind = 'd'").fetchone()[0]
    if max_depth is None:
        return
    for depth in range(max_depth, -1, -1):
        conn.execute(sql, {"depth": depth})
        if on_level:
            on_level(depth, max_depth)


def sign_dirs(conn, with_names: bool, on_level: Callable[[int, int], None] | None = None) -> int:
    """Recompute every directory's signature in one transaction. Returns the number of
    directories."""
    token = TOKEN.format(file=CONTENT_FILE)
    if with_names:
        token = f"hex(e.name) || '/' || ({token})"
    with transaction(conn):
        conn.execute("DELETE FROM dirs")
        _sign_levels(conn, "dirs", token, "inodes", on_level)
        set_meta(conn, "dirsig_gen", get_meta(conn, "scan_gen", "0"))
        set_meta(conn, "dirsig_hash_gen", get_meta(conn, "hash_gen", "0"))
        set_meta(conn, "dirsig_names", int(with_names))
    return conn.execute("SELECT count(*) FROM dirs").fetchone()[0]


# ---- hash scope ------------------------------------------------------------------------
# Files are worth hashing only inside a folder whose size signature (see above) another folder
# shares: a "candidate", at any depth. A folder whose size signature nobody else shares can't
# be an exact duplicate, whatever its files' hashes.


def compute_hash_scope(conn, on_level: Callable[[int, int], None] | None = None) -> None:
    """Recompute inodes.scope from size signatures, in one transaction."""
    max_depth = conn.execute("SELECT max(depth) FROM entries WHERE kind = 'd'").fetchone()[0]
    with transaction(conn):
        conn.execute(
            "CREATE OR REPLACE TEMP TABLE ssigs"
            " (id BIGINT, sig VARCHAR, files BIGINT, bytes BIGINT, alloc BIGINT)"
        )
        conn.execute("CREATE OR REPLACE TEMP TABLE under (id BIGINT)")
        _sign_levels(conn, "ssigs", TOKEN.format(file=SIZE_FILE), SIZE_INODES, on_level)
        if max_depth is not None:
            conn.execute(
                "CREATE OR REPLACE TEMP TABLE cand AS SELECT id FROM ssigs WHERE sig IN"
                " (SELECT sig FROM ssigs WHERE sig IS NOT NULL GROUP BY sig HAVING count(*) > 1)"
            )
            for depth in range(max_depth + 1):  # top-down: inside a candidate, at any depth
                conn.execute(
                    "INSERT INTO under SELECT e.id FROM entries e"
                    " LEFT JOIN cand c ON c.id = e.id LEFT JOIN under u ON u.id = e.parent"
                    " WHERE e.kind = 'd' AND e.depth = ?"
                    " AND (c.id IS NOT NULL OR u.id IS NOT NULL)",
                    [depth],
                )
            conn.execute("DROP TABLE cand")
        conn.execute("UPDATE inodes SET scope = FALSE")
        conn.execute(
            "UPDATE inodes SET scope = TRUE FROM (SELECT DISTINCT e.fs, e.ino FROM entries e"
            " JOIN under u ON u.id = e.parent WHERE e.kind = 'f' AND e.size > 0) s"
            " WHERE inodes.fs = s.fs AND inodes.ino = s.ino"
        )
        conn.execute("DROP TABLE ssigs")
        conn.execute("DROP TABLE under")
        set_meta(conn, "scope_gen", get_meta(conn, "scan_gen", "0"))


def scope_is_fresh(conn) -> bool:
    """Was the hash scope computed for the inputs as they are now?"""
    return get_meta(conn, "scope_gen") == get_meta(conn, "scan_gen", "0")


def ensure_hash_scope(conn, on_level: Callable[[int, int], None] | None = None) -> bool:
    """Compute the hash scope if the inputs changed since it was computed. True if it was."""
    if scope_is_fresh(conn):
        return False
    compute_hash_scope(conn, on_level)
    return True


class ScopeSummary(NamedTuple):
    in_scope: int  # inodes inside folders that could be duplicates
    in_scope_bytes: int
    shared: int  # inodes whose size another inode shares
    shared_bytes: int
    unhashed: int  # of those, neither hashed nor ruled out: `hash --all` would read them


def scope_summary(conn) -> ScopeSummary:
    return ScopeSummary(
        *conn.execute(
            "WITH shared AS (SELECT size FROM inodes WHERE size > 0 GROUP BY size"
            "  HAVING count(*) > 1)"
            " SELECT count(*) FILTER (i.scope), COALESCE(sum(i.size) FILTER (i.scope), 0),"
            "  count(s.size), COALESCE(sum(i.size) FILTER (s.size IS NOT NULL), 0),"
            "  count(s.size) FILTER (i.full_hash IS NULL AND i.partial IS NULL"
            "   AND i.error IS NULL)"
            " FROM inodes i LEFT JOIN shared s ON s.size = i.size WHERE i.size > 0"
        ).fetchone()
    )


# ---- report: exact duplicate groups ------------------------------------------------------


def duplicate_candidates(conn, threshold: int) -> list[tuple]:
    """(path, sig, id, files, bytes, alloc) of every directory in a signature group that
    could free at least `threshold` bytes."""
    return conn.execute(
        "WITH cand AS (SELECT sig FROM dirs WHERE sig IS NOT NULL GROUP BY sig"
        "  HAVING count(*) > 1 AND max(alloc) * (count(*) - 1) >= ?)"
        " SELECT e.path, d.sig, d.id, d.files, d.bytes, d.alloc"
        " FROM dirs d JOIN cand USING (sig) JOIN entries e ON e.id = d.id",
        [threshold],
    ).fetchall()


FREED = """
WITH RECURSIVE sub(grp, id) AS (
    SELECT grp, top FROM copies WHERE NOT keep
    UNION ALL
    SELECT s.grp, e.id FROM sub s JOIN entries e ON e.parent = s.id AND e.kind = 'd'
),
inside AS (  -- the files under each group's copies to delete, by inode
    SELECT s.grp, e.fs, e.ino, any_value(e.alloc) AS alloc, count(*) AS links
    FROM sub s JOIN entries e ON e.parent = s.id AND e.kind = 'f' AND e.size > 0
    GROUP BY s.grp, e.fs, e.ino
),
everywhere AS (  -- every name those inodes have in the index
    SELECT e.fs, e.ino, count(*) AS links FROM entries e
    WHERE e.kind = 'f' AND EXISTS (SELECT 1 FROM inside i WHERE i.fs = e.fs AND i.ino = e.ino)
    GROUP BY e.fs, e.ino
)
SELECT i.grp, sum(i.alloc) FROM inside i
JOIN everywhere t ON t.fs = i.fs AND t.ino = i.ino AND t.links = i.links
GROUP BY i.grp
"""


def freed_by_groups(conn, groups: list[list[int]]) -> dict[int, int]:
    """Bytes freed by deleting every copy of each group but its first (a list of directory
    ids, the kept one first). A file's storage is freed only when every name it has in the
    index is inside the copies to delete: one that is also hardlinked from the kept copy, or
    from a folder outside the group (the next snapshot of an rsnapshot-style backup), stays."""
    conn.execute("CREATE OR REPLACE TEMP TABLE copies (grp INTEGER, top BIGINT, keep BOOLEAN)")
    grp = [g for g, ids in enumerate(groups) for _ in ids]
    top = [i for ids in groups for i in ids]
    keep = [n == 0 for ids in groups for n in range(len(ids))]
    append(conn, "copies", ("grp", "top", "keep"), [grp, top, keep])
    freed = {g: 0 for g in range(len(groups))}
    freed.update(dict(conn.execute(FREED).fetchall()))
    conn.execute("DROP TABLE copies")
    return freed


# ---- similar: bottom-k samples of big folders --------------------------------------------

CONTENT_KEY = """
CASE WHEN e.error IS NOT NULL OR i.error IS NOT NULL THEN 'E' || CAST(e.id AS VARCHAR)
     WHEN i.full_hash IS NOT NULL THEN 'F' || hex(i.full_hash)
     ELSE 'I' || CAST(e.fs AS VARCHAR) || ':' || CAST(e.ino AS VARCHAR) END
"""

# One level: the files directly in each folder at $depth, plus its sub-folders' samples
# (`level`, one level down); keep the $keep smallest ranks of distinct keys per folder.
# rank = -ln(u) / size, u from hashing the key.
SAMPLE_LEVEL = f"""
CREATE OR REPLACE TEMP TABLE cur AS
WITH files AS (
    SELECT e.parent AS dir, {CONTENT_KEY} AS key, e.size AS size
    FROM entries e LEFT JOIN inodes i ON i.fs = e.fs AND i.ino = e.ino
    WHERE e.kind = 'f' AND e.size > 0 AND e.depth = $depth + 1
),
items AS (
    SELECT dir, key, -ln((hash(key)::DOUBLE + 0.5) / 18446744073709551616.0) / size AS rank,
           size FROM files
    UNION ALL
    SELECT p.parent AS dir, l.key, l.rank, l.size FROM level l JOIN dparent p ON p.id = l.dir
),
uniq AS (SELECT dir, key, min(rank) AS rank, any_value(size) AS size FROM items GROUP BY dir, key),
ranked AS (
    SELECT *, row_number() OVER (PARTITION BY dir ORDER BY rank, key) AS rn FROM uniq
)
SELECT dir, key, rank, size, rn FROM ranked WHERE rn <= $keep
"""

SIMILAR_TEMP_TABLES = ("dparent", "big", "kept", "bigup", "skeys", "level", "cur")


def big_dirs(conn, min_size: int) -> dict[int, tuple[bytes, int, str]]:
    """{id: (path, bytes, sig)} of directories with signatures and at least min_size bytes
    allocated."""
    rows = conn.execute(
        "SELECT d.id, e.path, d.bytes, d.sig FROM dirs d JOIN entries e ON e.id = d.id"
        " WHERE d.sig IS NOT NULL AND d.alloc >= ?",
        [max(min_size, 1)],
    ).fetchall()
    return {dir_id: (path, size, sig) for dir_id, path, size, sig in rows}


def prepare_similar(conn, big: Sequence[int]) -> int:
    """Temp tables for similar: folder parents and depths, and the big folders. Returns the
    deepest folder depth."""
    conn.execute(
        "CREATE OR REPLACE TEMP TABLE dparent AS"
        " SELECT id, parent, depth FROM entries WHERE kind = 'd'"
    )
    conn.execute("CREATE OR REPLACE TEMP TABLE big (id BIGINT)")
    append(conn, "big", ("id",), [list(big)])
    conn.execute(
        "CREATE OR REPLACE TEMP TABLE level (dir BIGINT, key VARCHAR, rank DOUBLE,"
        " size BIGINT, rn BIGINT)"
    )
    conn.execute("CREATE OR REPLACE TEMP TABLE kept AS SELECT * FROM level")
    return conn.execute("SELECT COALESCE(max(depth), 0) FROM dparent").fetchone()[0]


def sample_level(conn, depth: int, keep: int) -> None:
    """Samples of the folders at `depth`; those of big folders are kept."""
    conn.execute(SAMPLE_LEVEL, {"depth": depth, "keep": keep})
    conn.execute("INSERT INTO kept SELECT c.* FROM cur c JOIN big b ON b.id = c.dir")
    conn.execute("DROP TABLE level")
    conn.execute("ALTER TABLE cur RENAME TO level")


def collect_samples(conn) -> list[tuple]:
    """(dir, key, rank, size) of the big folders' samples, smallest rank first per folder."""
    return conn.execute("SELECT dir, key, rank, size FROM kept ORDER BY dir, rn").fetchall()


def nearest_big_ancestors(conn, max_depth: int) -> dict[int, int | None]:
    """Fill temp table bigup (every folder's nearest big folder at or above it) top-down, and
    return each big folder's nearest big ancestor."""
    conn.execute("CREATE OR REPLACE TEMP TABLE bigup (dir BIGINT, big BIGINT)")
    for depth in range(max_depth + 1):
        conn.execute(
            "INSERT INTO bigup SELECT p.id, CASE WHEN b.id IS NOT NULL THEN p.id ELSE u.big END"
            " FROM dparent p LEFT JOIN big b ON b.id = p.id LEFT JOIN bigup u ON u.dir = p.parent"
            " WHERE p.depth = ? AND (b.id IS NOT NULL OR u.big IS NOT NULL)",
            [depth],
        )
    return dict(
        conn.execute(
            "SELECT b.id, u.big FROM big b JOIN dparent p ON p.id = b.id"
            " LEFT JOIN bigup u ON u.dir = p.parent"
        ).fetchall()
    )


def sampled_copies(conn, k: int) -> list[tuple[str, int, int, int | None]]:
    """(key, fs, ino, nearest big folder) for every copy of every sampled content key."""
    conn.execute(
        "CREATE OR REPLACE TEMP TABLE skeys AS SELECT DISTINCT key FROM kept"
        " WHERE rn <= ? AND key NOT LIKE 'E%'",
        [k],
    )
    rows = conn.execute(
        "SELECT s.key, i.fs, i.ino, u.big FROM skeys s"
        " JOIN inodes i ON i.full_hash = unhex(substr(s.key, 2))"
        " JOIN entries e ON e.fs = i.fs AND e.ino = i.ino AND e.kind = 'f'"
        " LEFT JOIN bigup u ON u.dir = e.parent WHERE s.key LIKE 'F%'"
    ).fetchall()
    rows += conn.execute(
        "WITH k AS (SELECT key, CAST(split_part(substr(key, 2), ':', 1) AS INTEGER) AS fs,"
        "  CAST(split_part(substr(key, 2), ':', 2) AS UBIGINT) AS ino FROM skeys"
        "  WHERE key LIKE 'I%')"
        " SELECT k.key, e.fs, e.ino, u.big FROM k"
        " JOIN entries e ON e.fs = k.fs AND e.ino = k.ino AND e.kind = 'f'"
        " LEFT JOIN bigup u ON u.dir = e.parent"
    ).fetchall()
    return rows


def drop_similar(conn) -> None:
    for table in SIMILAR_TEMP_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")


# ---- diff and common ----------------------------------------------------------------------
# Folders as sets of content: what set A has that set B lacks (A minus B), and what of A is
# also in B (the intersection). Each set is a list of scanned folders. A file of A is "in B"
# when B holds a file with the same full hash, or the same inode (a hardlink). After a
# complete `hash --all`, two files are identical exactly when they have the same full hash, so
# a file without one has no copy anywhere.

DIFF_TEMP_TABLES = ("diff_roots", "diff_a", "diff_b", "diff_files", "diff_dirs", "diff_items")
DIFF_INSIDE = """EXISTS (SELECT 1 FROM diff_roots r WHERE r.side = '{side}'
                 AND (e.path = r.path OR (e.path >= r.lo AND e.path < r.hi)))"""

DIFF_LEVEL = """
INSERT INTO diff_dirs
SELECT p.id, COALESCE(sum(k.files), 0), COALESCE(sum(k.bytes), 0),
    COALESCE(sum(k.m_files), 0), COALESCE(sum(k.m_bytes), 0),
    COALESCE(sum(k.p_files), 0), COALESCE(sum(k.p_bytes), 0),
    COALESCE(sum(k.unread), 0) + CASE WHEN p.bad THEN 1 ELSE 0 END
FROM diff_a p
LEFT JOIN (
    SELECT f.parent AS id, 1 AS files, f.size AS bytes,
        CASE WHEN f.state = 'm' THEN 1 ELSE 0 END AS m_files,
        CASE WHEN f.state = 'm' THEN f.size ELSE 0 END AS m_bytes,
        CASE WHEN f.state = 'p' THEN 1 ELSE 0 END AS p_files,
        CASE WHEN f.state = 'p' THEN f.size ELSE 0 END AS p_bytes,
        CASE WHEN f.state = 'u' THEN 1 ELSE 0 END AS unread
    FROM diff_files f WHERE f.depth = $depth + 1
    UNION ALL  -- an entry the scan couldn't even examine: nothing is known about it
    SELECT x.parent, 0, 0, 0, 0, 0, 0, 1 FROM diff_a x
    WHERE x.kind = 'x' AND x.depth = $depth + 1
    UNION ALL
    SELECT c.parent, d.files, d.bytes, d.m_files, d.m_bytes, d.p_files, d.p_bytes, d.unread
    FROM diff_a c JOIN diff_dirs d ON d.id = c.id
    WHERE c.kind = 'd' AND c.depth = $depth + 1
) k ON k.id = p.id
WHERE p.kind = 'd' AND p.depth = $depth
GROUP BY p.id, p.bad
"""


def find_folders(conn, paths: Sequence[bytes]) -> list[tuple[int, bytes, int]]:
    """(entry id, path, depth) of the scanned folders among `paths`."""
    return conn.execute(
        "SELECT id, path, depth FROM entries WHERE kind = 'd' AND list_contains(?, path)"
        " ORDER BY path",
        [list(paths)],
    ).fetchall()


def _below(folder: bytes) -> tuple[bytes, bytes]:
    """The range [lo, hi) holding every path below a folder ('0' is the byte after '/')."""
    lo = folder if folder.endswith(b"/") else folder + b"/"
    return lo, lo[:-1] + b"0"


def prepare_diff(conn, a: Sequence[tuple[bytes, int]], b: Sequence[tuple[bytes, int]] | None,
                 on_level: Callable[[int, int], None] | None = None,
                 by_size: bool = False) -> None:  # fmt: skip
    """Build the diff's temp tables for set A against set B, each a list of (folder path, its
    depth). With `b` None, B is everything in the index outside A.

    With `by_size`, no hash is looked at: a file of A is missing when no file of B has its
    size, which is certain, and state p then only means that it may be in B.

      diff_files  every non-empty file of A: state p (in B), m (missing) or u (undecided: it
                  couldn't be read), and `rel`, its depth below its set folder
      diff_dirs   every folder of A: files and bytes in all, missing (m_) and in B (p_), and
                  `unread`: the files, folders and other entries below it that couldn't be
                  read, about which nothing can be said
    """
    conn.execute(
        "CREATE OR REPLACE TEMP TABLE diff_roots"
        " (side VARCHAR, path BLOB, lo BLOB, hi BLOB, depth SMALLINT)"
    )
    rows = [(side, path, *_below(path), depth)
            for side, roots in (("a", a), ("b", b or ())) for path, depth in roots]  # fmt: skip
    append(conn, "diff_roots", ("side", "path", "lo", "hi", "depth"),
           [list(col) for col in zip(*rows, strict=True)])  # fmt: skip
    in_a = DIFF_INSIDE.format(side="a")
    in_b = DIFF_INSIDE.format(side="b") if b else f"NOT {in_a}"
    conn.execute(
        "CREATE OR REPLACE TEMP TABLE diff_a AS"
        " SELECT e.id, e.parent, e.kind, e.depth, e.fs, e.ino, e.size,"
        "  e.error IS NOT NULL AS bad, (SELECT r.path FROM diff_roots r WHERE r.side = 'a'"
        "   AND (e.path = r.path OR (e.path >= r.lo AND e.path < r.hi))) AS root,"
        "  e.depth - (SELECT r.depth FROM diff_roots r WHERE r.side = 'a'"
        "   AND (e.path = r.path OR (e.path >= r.lo AND e.path < r.hi))) AS rel"
        f" FROM entries e WHERE {in_a}"
    )
    conn.execute(
        "CREATE OR REPLACE TEMP TABLE diff_b AS SELECT DISTINCT e.fs, e.ino, i.full_hash"
        " FROM entries e JOIN inodes i ON i.fs = e.fs AND i.ino = e.ino"
        f" WHERE e.kind = 'f' AND {in_b}"
    )
    if by_size:
        conn.execute(
            "CREATE OR REPLACE TEMP TABLE diff_files AS"
            " SELECT a.id, a.parent, a.depth, a.rel, a.size, a.fs, a.ino, i.full_hash,"
            "  CASE WHEN bs.size IS NOT NULL THEN 'p' ELSE 'm' END AS state"
            " FROM diff_a a JOIN inodes i ON i.fs = a.fs AND i.ino = a.ino"
            " LEFT JOIN (SELECT DISTINCT i2.size FROM diff_b b"
            "            JOIN inodes i2 ON i2.fs = b.fs AND i2.ino = b.ino) bs ON bs.size = a.size"
            " WHERE a.kind = 'f' AND a.size > 0"
        )
    else:
        conn.execute(
            "CREATE OR REPLACE TEMP TABLE diff_files AS"
            " SELECT a.id, a.parent, a.depth, a.rel, a.size, a.fs, a.ino, i.full_hash,"
            "  CASE WHEN bi.ino IS NOT NULL THEN 'p'"  # the very same file, through a hardlink
            "       WHEN i.error IS NOT NULL THEN 'u'"
            "       WHEN bh.full_hash IS NOT NULL THEN 'p'"
            "       ELSE 'm' END AS state"
            " FROM diff_a a JOIN inodes i ON i.fs = a.fs AND i.ino = a.ino"
            " LEFT JOIN (SELECT DISTINCT fs, ino FROM diff_b) bi"
            "   ON bi.fs = a.fs AND bi.ino = a.ino"
            " LEFT JOIN (SELECT DISTINCT full_hash FROM diff_b WHERE full_hash IS NOT NULL) bh"
            "   ON bh.full_hash = i.full_hash"
            " WHERE a.kind = 'f' AND a.size > 0"
        )
    conn.execute(
        "CREATE OR REPLACE TEMP TABLE diff_dirs (id BIGINT, files BIGINT, bytes BIGINT,"
        " m_files BIGINT, m_bytes BIGINT, p_files BIGINT, p_bytes BIGINT, unread BIGINT)"
    )
    lo, hi = conn.execute("SELECT min(depth), max(depth) FROM diff_a WHERE kind = 'd'").fetchone()
    for depth in range(hi, lo - 1, -1):
        conn.execute(DIFF_LEVEL, {"depth": depth})
        if on_level:
            on_level(depth - lo, hi - lo)


def diff_totals(conn) -> tuple[int, int, int, int, int, int, int, int]:
    """(files, bytes, missing files, missing bytes, files in B, their bytes, missing bytes
    counting each content once, unreadable files, folders and other entries) of set A."""
    files, size, missing, missing_bytes, there, there_bytes, undecided = conn.execute(
        "SELECT count(*), COALESCE(sum(size), 0), count(*) FILTER (state = 'm'),"
        " COALESCE(sum(size) FILTER (state = 'm'), 0), count(*) FILTER (state = 'p'),"
        " COALESCE(sum(size) FILTER (state = 'p'), 0), count(*) FILTER (state = 'u')"
        " FROM diff_files"
    ).fetchone()
    undecided += conn.execute(
        "SELECT count(*) FROM diff_a WHERE kind = 'x' OR (kind = 'd' AND bad)"
    ).fetchone()[0]
    once = conn.execute(
        "SELECT COALESCE(sum(size), 0) FROM (SELECT any_value(size) AS size FROM diff_files"
        " WHERE state = 'm' GROUP BY COALESCE(hex(full_hash),"
        "  CAST(fs AS VARCHAR) || ':' || CAST(ino AS VARCHAR)))"
    ).fetchone()[0]
    return files, size, missing, missing_bytes, there, there_bytes, once, undecided


def diff_top_folders(conn) -> list[tuple[bytes, int, int, int, int, int]]:
    """(path, files, bytes, missing files, missing bytes, unreadable entries) of each set
    folder of A, each followed by the folders right inside it."""
    return conn.execute(
        "SELECT e.path, d.files, d.bytes, d.m_files, d.m_bytes, d.unread"
        " FROM diff_a a JOIN diff_dirs d ON d.id = a.id JOIN entries e ON e.id = a.id"
        " WHERE a.kind = 'd' AND a.rel <= 1 ORDER BY a.root, a.rel, e.path"
    ).fetchall()


def prepare_diff_items(conn, state: str, max_depth: int | None, min_size: int) -> None:
    """Temp table `diff_items`: the parts of A in one state, `m` (missing from B) or `p` (also
    in B), each file counted in exactly one item.

      folder   all of it is in that state, and its parent isn't (or isn't in A)
      partly   a folder at the depth limit with some of its files in that state: not opened
      file     such a file of at least `min_size` in a folder that is only partly so
      files    the smaller such files right inside that folder, summed up
    """
    if state not in ("m", "p"):
        raise ValueError(state)
    files, size = f"{state}_files", f"{state}_bytes"  # fixed column names, not user input
    conn.execute(
        "CREATE OR REPLACE TEMP TABLE diff_items AS"
        f" SELECT 'folder' AS what, d.id, d.files, d.bytes FROM diff_dirs d"
        " JOIN diff_a a ON a.id = d.id LEFT JOIN diff_dirs pd ON pd.id = a.parent"
        f" WHERE d.files > 0 AND d.{files} = d.files AND a.rel <= $depth"
        f"  AND (pd.id IS NULL OR pd.{files} < pd.files)"
        " UNION ALL"
        f" SELECT 'partly', d.id, d.{files}, d.{size} FROM diff_dirs d"
        " JOIN diff_a a ON a.id = d.id"
        f" WHERE a.rel = $depth AND d.{files} > 0 AND d.{files} < d.files"
        " UNION ALL"
        " SELECT 'file', f.id, 1, f.size FROM diff_files f JOIN diff_dirs pd ON pd.id = f.parent"
        f" WHERE f.state = $state AND pd.{files} < pd.files AND f.rel <= $depth"
        "  AND f.size >= $min"
        " UNION ALL"
        " SELECT 'files', f.parent, count(*), sum(f.size) FROM diff_files f"
        " JOIN diff_dirs pd ON pd.id = f.parent"
        f" WHERE f.state = $state AND pd.{files} < pd.files AND f.rel <= $depth"
        "  AND f.size < $min GROUP BY f.parent",
        {"depth": 32767 if max_depth is None else max_depth, "min": min_size, "state": state},
    )


def diff_items(conn, min_size: int, limit: int | None) -> list[tuple[str, bytes, int, int]]:
    """(what, path, files, bytes) of the items of at least `min_size`, biggest first."""
    return conn.execute(
        "SELECT t.what, e.path, t.files, t.bytes FROM diff_items t JOIN entries e ON e.id = t.id"
        " WHERE t.bytes >= ? ORDER BY t.bytes DESC, e.path LIMIT ?",
        [min_size, limit if limit is not None else 2**62],
    ).fetchall()


def diff_items_summary(conn, min_size: int) -> tuple[int, int, int]:
    """(items of at least `min_size`, smaller items, bytes in the smaller ones)."""
    return conn.execute(
        "SELECT count(*) FILTER (bytes >= $min), count(*) FILTER (bytes < $min),"
        " COALESCE(sum(bytes) FILTER (bytes < $min), 0) FROM diff_items",
        {"min": min_size},
    ).fetchone()


def diff_undecided(conn, limit: int) -> list[tuple[bytes, str]]:
    """(path, error) of some of what couldn't be read in A: files, folders, other entries."""
    return conn.execute(
        "SELECT * FROM (SELECT e.path, i.error FROM diff_files f JOIN entries e ON e.id = f.id"
        "  JOIN inodes i ON i.fs = f.fs AND i.ino = f.ino WHERE f.state = 'u'"
        " UNION ALL SELECT e.path, COALESCE(e.error, 'could not be examined') FROM diff_a a"
        "  JOIN entries e ON e.id = a.id WHERE a.kind = 'x' OR (a.kind = 'd' AND a.bad))"
        " ORDER BY 1 LIMIT ?",
        [limit],
    ).fetchall()


def drop_diff(conn) -> None:
    for table in DIFF_TEMP_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")


# ---- collections: equal folders and subsets, counting every copy ---------------------------

SET_TABLES = ("set_folders", "set_counts", "set_unread", "set_pairs")


def dir_stats(conn, paths: Sequence[bytes]) -> dict[bytes, tuple[int, int, int, int]]:
    """path -> (entry id, files, allocated bytes, bytes) of the scanned folders among `paths`."""
    conn.execute("CREATE OR REPLACE TEMP TABLE set_wanted (path BLOB)")
    append(conn, "set_wanted", ("path",), [list(paths)])
    rows = conn.execute(
        "SELECT e.path, e.id, d.files, d.alloc, d.bytes FROM set_wanted w"
        " JOIN entries e ON e.path = w.path JOIN dirs d ON d.id = e.id WHERE e.kind = 'd'"
    ).fetchall()
    conn.execute("DROP TABLE set_wanted")
    return {path: tuple(rest) for path, *rest in rows}


def prepare_sets(conn) -> None:
    conn.execute(
        "CREATE OR REPLACE TEMP TABLE set_folders (id INTEGER, path BLOB, lo BLOB, hi BLOB)"
    )
    conn.execute(
        "CREATE OR REPLACE TEMP TABLE set_counts (id INTEGER, h BLOB, n BIGINT, size BIGINT)"
    )
    conn.execute("CREATE OR REPLACE TEMP TABLE set_unread (id INTEGER, n BIGINT)")


def drop_sets(conn) -> None:
    for table in SET_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")


SET_COUNTS = """
INSERT INTO set_counts
SELECT f.id, i.full_hash, count(*), sum(i.size) FROM set_folders f
JOIN entries e ON e.path >= f.lo AND e.path < f.hi
JOIN inodes i ON i.fs = e.fs AND i.ino = e.ino
WHERE f.id >= ? AND e.kind = 'f' AND i.size > 0 GROUP BY f.id, i.full_hash
"""

SET_UNREAD = """
INSERT INTO set_unread
SELECT f.id, count(*) FROM set_folders f
JOIN (SELECT path FROM entries WHERE kind = 'x' OR (kind = 'd' AND error IS NOT NULL)) e
  ON e.path = f.path OR (e.path >= f.lo AND e.path < f.hi)
WHERE f.id >= ? GROUP BY f.id
"""

SET_ALONE = """
SELECT p.k, COALESCE(sum(greatest(x.n - COALESCE(y.n, 0), 0)), 0),
    COALESCE(sum(greatest(x.n - COALESCE(y.n, 0), 0) * (x.size // x.n)), 0),
    COALESCE((SELECT u.n FROM set_unread u WHERE u.id = p.a), 0)
FROM set_pairs p LEFT JOIN set_counts x ON x.id = p.a
LEFT JOIN set_counts y ON y.id = p.b AND y.h = x.h
GROUP BY p.k, p.a
"""


def _set_pairs(conn, pairs: Sequence[tuple[bytes, bytes]]) -> None:
    """Fill set_pairs with both directions of each pair (k = 2n and 2n + 1), counting the
    files of folders not counted since prepare_sets."""
    number = dict(conn.execute("SELECT path, id FROM set_folders").fetchall())
    first = len(number)
    new = sorted({f for pair in pairs for f in pair} - set(number))
    number.update((f, first + n) for n, f in enumerate(new))
    if new:
        ranges = [_below(f) for f in new]
        columns = [[number[f] for f in new], new, [r[0] for r in ranges], [r[1] for r in ranges]]
        append(conn, "set_folders", ("id", "path", "lo", "hi"), columns)
        conn.execute(SET_COUNTS, [first])
        conn.execute(SET_UNREAD, [first])
    conn.execute("CREATE OR REPLACE TEMP TABLE set_pairs (k INTEGER, a INTEGER, b INTEGER)")
    ks = list(range(2 * len(pairs)))
    left = [number[pair[k]] for pair in pairs for k in (0, 1)]
    right = [number[pair[1 - k]] for pair in pairs for k in (0, 1)]
    append(conn, "set_pairs", ("k", "a", "b"), [ks, left, right])


def set_relations(conn, pairs: Sequence[tuple[bytes, bytes]]) -> list[tuple]:
    """For each pair of folders (a, b), counting every copy: (files of a without a counterpart
    of their own in b, their bytes, entries of a that couldn't be read), then the same three
    for b against a. A file without a full hash has no counterpart anywhere."""
    if not pairs:
        return []
    _set_pairs(conn, pairs)
    alone = {k: rest for k, *rest in conn.execute(SET_ALONE).fetchall()}
    return [(*alone[2 * n], *alone[2 * n + 1]) for n in range(len(pairs))]


SET_STRAYS = """
WITH stray AS (
    SELECT p.k, p.a, x.h, x.n - COALESCE(y.n, 0) AS extra
    FROM set_pairs p JOIN set_counts x ON x.id = p.a
    LEFT JOIN set_counts y ON y.id = p.b AND y.h = x.h
    WHERE p.k % 2 = 0 AND x.n > COALESCE(y.n, 0)
),
named AS (
    SELECT s.k, e.path, i.size, s.extra,
        row_number() OVER (PARTITION BY s.k, s.h ORDER BY e.path DESC) AS nth
    FROM stray s JOIN set_folders f ON f.id = s.a
    JOIN inodes i ON i.full_hash IS NOT DISTINCT FROM s.h AND i.size > 0
    JOIN entries e ON e.fs = i.fs AND e.ino = i.ino AND e.kind = 'f'
        AND e.path >= f.lo AND e.path < f.hi
)
SELECT k // 2, path, size FROM named WHERE nth <= extra ORDER BY 1, size DESC, path
"""


def set_strays(conn, pairs: Sequence[tuple[bytes, bytes]]) -> list[list[tuple[bytes, int]]]:
    """For each pair (a, b): the files of a that have no counterpart of their own in b, as
    (path, size), biggest first."""
    if not pairs:
        return []
    _set_pairs(conn, pairs)
    found: list[list[tuple[bytes, int]]] = [[] for _ in pairs]
    for n, path, size in conn.execute(SET_STRAYS).fetchall():
        found[n].append((path, size))
    return found
