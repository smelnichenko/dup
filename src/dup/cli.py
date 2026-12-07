"""Command line: dup scan | forget | hash | dirsig | report | similar | diff | common | status."""

import argparse
import contextlib
import io
import multiprocessing
import os
import shutil
import signal
import sys
import traceback
from dataclasses import replace

import duckdb

from dup import (
    DupError,
    __version__,
    diff,
    dirsig,
    hashing,
    inputs,
    report,
    scan,
    similar,
    store,
)
from dup.inputs import Disks
from dup.util import fmt_bytes, log, parse_size, show_path


def _connect(args, create: bool = False):
    conn = store.connect(args.db, create=create, cores=args.cores, memory=args.memory)
    args.opened = True
    return conn


def _cores(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError("at least 1 core is needed")
    return value


def _size(text: str) -> int:
    try:
        return parse_size(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _rescan_all(conn, given: set[bytes], disks: Disks) -> list[inputs.Input]:
    """The stored inputs and interrupted scans not named on the command line, if their disks
    are connected."""
    found = []
    for path in sorted(store.known_paths(conn)):
        if path in given:
            continue
        real = inputs.moved(path)
        if real is not None:
            log(
                f"skipping {show_path(path)}: it is now a link to {show_path(real)}. If the"
                f" files were moved there, run `dup forget {show_path(path)}` and scan the"
                " folder they are in now"
            )
            continue
        try:
            inp = inputs.plain(path, disks)
        except DupError as e:
            log(f"skipping {show_path(path)}: {e}")
            continue
        if scan.changed_filesystem(conn, inp):
            log(
                f"skipping {show_path(path)}: its disk isn't where it was when scanned (unmounted?)"
            )
            continue
        found.append(inp)
    return found


def _patterns(args) -> tuple[bytes, ...] | None:
    """The exclude patterns for the folders named: None keeps what the index has saved."""
    if args.no_exclude:
        given: list[str] = []
    elif args.exclude:
        given = args.exclude
    else:
        return None
    if not args.folders:
        raise DupError(
            "--exclude and --no-exclude apply to the folders named; with --all alone every"
            " input keeps its own patterns"
        )
    for pattern in given:
        if not pattern or "/" in pattern:
            raise DupError(
                f"not a name pattern: {pattern!r}. A pattern is matched against one name, so"
                " it can't be empty or contain '/'"
            )
    return tuple(os.fsencode(p) for p in given)


def cmd_scan(args) -> None:
    if not args.folders and not args.all:
        raise DupError("name the folders to scan, or pass --all to rescan every input in the index")
    disks = Disks()
    patterns = _patterns(args)
    new = [replace(i, excludes=patterns) for i in inputs.resolve(args.folders, disks)]
    scan.check_output(None, args.db, "database", new)
    conn = _connect(args, create=bool(args.folders))
    try:
        scan.check_output(conn, args.db, "database", new)
        if args.all:
            new += _rescan_all(conn, {i.path for i in new}, disks)
        if not new:
            log("nothing to scan: the index has no input whose disk is connected")
            return
        results = scan.scan(
            conn,
            new,
            disks=disks,
            progress=args.progress,
            cores=args.cores,
            restart=args.restart,
            accept_missing=args.accept_missing,
            checkpoint=args.checkpoint,
        )
    finally:
        conn.close()
    for s in results:
        log(
            f"scanned {show_path(s.path)}{' (resumed)' if s.resumed else ''}: {s.dirs:,} dirs,"
            f" {s.files:,} files ({fmt_bytes(s.bytes)}), {s.symlinks:,} symlinks,"
            f" {s.other:,} other, {s.errors:,} errors"
        )
        if s.files == 0:
            log(f"warning: no files under {show_path(s.path)}. Is the disk mounted?")


def cmd_forget(args) -> None:
    conn = _connect(args)
    try:
        removed = scan.forget(conn, args.targets)
    finally:
        conn.close()
    for path in removed:
        log(f"forgot {show_path(path)} (nothing on the disk was touched)")


def cmd_hash(args) -> None:
    conn = _connect(args)
    try:
        stats = hashing.hash_files(
            conn,
            cores=args.cores,
            progress=args.progress,
            all_files=args.all,
            everything=args.everything,
        )
    finally:
        conn.close()
    done = (
        f"{stats.partial_files:,} partial, {stats.full_files:,} full"
        if args.all
        else f"{stats.full_files:,} files"
    )
    log(f"hashed {done}, read {fmt_bytes(stats.bytes_read)}, {stats.errors:,} errors")
    if stats.offline:
        where = ", ".join(show_path(p) for p in stats.offline_inputs)
        log(
            f"{stats.offline:,} files need a hash but every copy is on a disk that isn't"
            f" connected ({where}). Connect it and run `dup hash` again."
        )


def cmd_dirsig(args) -> None:
    conn = _connect(args)
    try:
        n = dirsig.compute(
            conn, with_names=args.with_names, force=args.force, progress=args.progress
        )
    finally:
        conn.close()
    log(f"signed {n:,} directories")


def cmd_report(args) -> None:
    target = args.output or ("dup-report.html" if args.format == "html" else None)
    conn = _connect(args)
    try:
        if target:
            scan.check_output(conn, target, "report file")
        rep = report.build(conn, min_size=args.min_size, limit=args.limit, progress=args.progress)
        if args.format == "html":
            listed = report.areas(conn, rep)
    finally:
        conn.close()
    if args.format == "html":
        text = report.render_html(rep, listed)
    else:
        buffer = io.StringIO(newline="")
        {"text": report.write_text, "json": report.write_json, "csv": report.write_csv}[
            args.format
        ](rep, buffer)
        text = buffer.getvalue()
    if not target:
        sys.stdout.write(text)
        return
    with open(target, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    store.fix_owner(target, suffixes=("",))
    log(
        f"wrote {target}: {len(rep.collections):,} folders to keep,"
        f" {fmt_bytes(rep.total_freed)} could be freed"
    )


def _share(text: str) -> float:
    try:
        value = float(text.rstrip("%"))
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a percentage: {text!r}") from None
    if not 0 < value <= 100:
        raise argparse.ArgumentTypeError("the share must be between 0 and 100")
    return value / 100


def cmd_similar(args) -> None:
    conn = _connect(args)
    try:
        rep = similar.build(
            conn,
            min_size=args.min_size,
            min_share=args.min_share,
            limit=args.limit,
            progress=args.progress,
        )
    finally:
        conn.close()
    writers = {"text": similar.write_text, "json": similar.write_json, "csv": similar.write_csv}
    writers[args.format](rep)


def cmd_diff(args) -> None:
    conn = _connect(args)
    try:
        rep = diff.build(
            conn,
            args.folders,
            args.against,
            min_size=args.min_size,
            limit=args.limit,
            depth=args.depth,
            force=args.force,
            progress=args.progress,
            show=args.show,
            by_size=getattr(args, "by_size", False),
        )
    finally:
        conn.close()
    {"text": diff.write_text, "json": diff.write_json, "csv": diff.write_csv}[args.format](rep)


def cmd_status(args) -> None:
    conn = _connect(args)
    try:
        get = lambda key: store.get_meta(conn, key)  # noqa: E731
        print(f"database: {args.db}")
        rows = store.list_inputs(conn)
        pending = store.pending_scans(conn)
        if not rows and not pending:
            print("inputs:   none yet (dup scan FOLDER...)")
            return
        online = scan.online_inputs(conn, Disks())
        excluded = store.input_excludes(conn)
        width = max(len(show_path(p)) for p in [r[1] for r in rows] + [r[0] for r in pending])
        print(f"inputs:   {len(rows)}")
        for input_id, path, scanned_at, files, size, errors in rows:
            state = "connected" if input_id in online else "NOT CONNECTED"
            skipped = ", ".join(show_path(p) for p in excluded.get(path, ()))
            print(
                f"  {show_path(path):<{width}}  {state} · scanned {scanned_at} ·"
                f" {files:,} files ({fmt_bytes(size)}) · {errors:,} errors"
                + (f" · excluding {skipped}" if skipped else "")
            )
        for path, phase, names, left, stated, started, checkpoint in pending:
            where = (
                f"listing: {names:,} names, {left:,} folders left"
                if phase == "list"
                else f"examining files: {stated:,} of the {names:,} names done"
            )
            print(
                f"  {show_path(path):<{width}}  INTERRUPTED SCAN · {where} · started {started}"
                f" · last checkpoint {checkpoint or 'none'} · `dup scan {show_path(path)}`"
                " resumes it"
            )
        sc = store.scope_summary(conn)
        if not store.scope_is_fresh(conn) and store.remaining(conn, all_files=True) == 0:
            print(
                f"hashing:  complete for every file whose size is shared;"
                f" {store.hash_error_count(conn):,} unreadable"
            )
        elif not store.scope_is_fresh(conn):
            print(
                f"hashing:  not started for this scan; {sc.shared:,} files share a size with"
                " another, and `dup hash` first works out which of them are in folders"
                " that could be duplicates"
            )
        else:
            left = store.remaining(conn)
            scope = (
                f"{sc.in_scope:,} files ({fmt_bytes(sc.in_scope_bytes)}) in possible duplicate"
                " folders"
            )
            if left:
                print(f"hashing:  {left:,} files still need a hash ({scope})")
            else:
                print(
                    f"hashing:  complete for {scope}; {store.hash_error_count(conn):,} unreadable"
                )
            changed = store.changed_count(conn)
            if changed:
                print(
                    f"          {changed:,} files changed after the scan and aren't hashed:"
                    " scan again, then hash"
                )
            if sc.unhashed:
                print(
                    f"          {sc.unhashed:,} files with a shared size aren't hashed"
                    " (`dup hash --all` hashes them, for a more accurate `similar`)"
                )
        stale = store.signatures_stale(conn)
        if stale is None:
            names = "names compared" if get("dirsig_names") == "1" else "names ignored"
            print(f"dirsig:   up to date ({names})")
        else:
            print(f"dirsig:   needs a run ({stale})")
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default="dup.duckdb", help="index file (default: ./dup.duckdb)")
    common.add_argument(
        "-j",
        "--cores",
        type=_cores,
        default=store.DEFAULT_CORES,
        help="worker processes and database threads to use (default: half of this machine's"
        f" cores, {store.DEFAULT_CORES} here)",
    )
    common.add_argument(
        "--memory",
        default=store.DEFAULT_MEMORY,
        help="memory limit for the database, a size such as 8GB or a share such as 25%%"
        " (default: 50%% of this machine's memory); beyond it, work spills to files next to"
        " the index",
    )
    progress = argparse.ArgumentParser(add_help=False)
    progress.add_argument(
        "--progress",
        type=float,
        default=15.0,
        metavar="SECONDS",
        help="print a progress line this often (0: never; default 15)",
    )

    parser = argparse.ArgumentParser(
        prog="dup",
        description="Find duplicate directory trees. Report only: nothing is ever changed.",
    )
    parser.add_argument("--version", action="version", version=f"dup {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "scan",
        parents=[common, progress],
        help="add folders to the index, or rescan them",
        description="Record the metadata of every entry under each FOLDER. Each folder becomes"
        " an input of the index, or replaces the input already there with the same path; other"
        " inputs are kept, whether their disks are connected or not.",
    )
    p.add_argument("folders", nargs="*", metavar="FOLDER")
    p.add_argument(
        "--checkpoint",
        type=float,
        default=scan.CHECKPOINT_EVERY,
        metavar="SECONDS",
        help=f"save progress this often, so an interrupted scan can resume"
        f" (default {scan.CHECKPOINT_EVERY:.0f})",
    )
    p.add_argument(
        "--restart",
        action="store_true",
        help="discard an interrupted scan of these folders instead of resuming it",
    )
    p.add_argument(
        "--all", action="store_true", help="also rescan every input already in the index"
        " (inputs whose disk isn't connected are skipped)",
    )  # fmt: skip
    skip = p.add_mutually_exclusive_group()
    skip.add_argument(
        "--exclude",
        action="append",
        metavar="PATTERN",
        help="skip every file and folder with this name, at any depth; * ? [] match as in a"
        " shell. May be given several times. Saved with the folder: later scans of it use the"
        " same patterns unless new ones are given",
    )
    skip.add_argument(
        "--no-exclude", action="store_true", help="drop the patterns saved for these folders"
    )
    p.add_argument(
        "--accept-missing",
        action="store_true",
        help="replace an input even when this scan could read less of it than the last one"
        " (a folder now unreadable, a disk no longer mounted inside it); their files and"
        " hashes leave the index",
    )
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser(
        "forget",
        parents=[common],
        help="remove inputs from the index",
        description="Remove inputs from the index. Nothing on the disks is touched.",
    )
    p.add_argument("targets", nargs="+", metavar="FOLDER")
    p.set_defaults(func=cmd_forget)

    p = sub.add_parser(
        "hash",
        parents=[common, progress],
        help="hash files that could be duplicates",
        description="Hash only the files inside folders that could be duplicates (their lists"
        " of file sizes match another folder's), each read once. Safe to interrupt: the next"
        " run resumes.",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--all",
        action="store_true",
        help="hash every file whose size is shared, not just those in possible duplicate"
        " folders (slower; makes `similar` more accurate, and `diff` needs it)",
    )
    mode.add_argument(
        "--everything",
        action="store_true",
        help="read every file in full, even one whose size nothing else has: for when its"
        " copy is on a disk that will be scanned later (slowest)",
    )
    p.set_defaults(func=cmd_hash)

    p = sub.add_parser("dirsig", parents=[common, progress], help="compute directory signatures")
    p.add_argument("--with-names", action="store_true", help="also compare file and folder names")
    p.add_argument("--force", action="store_true", help="run even if hashing isn't finished")
    p.set_defaults(func=cmd_dirsig)

    p = sub.add_parser("report", parents=[common, progress], help="list duplicate trees")
    p.add_argument(
        "--min-size",
        type=_size,
        default=parse_size("100M"),
        metavar="SIZE",
        help="hide groups that free less than this (default 100M; K/M/G/T are binary)",
    )
    p.add_argument("--limit", type=int, help="show at most this many groups")
    p.add_argument(
        "--format",
        choices=["text", "json", "csv", "html"],
        default="text",
        help="html writes a page that also shows where the duplicates are (default: text)",
    )
    p.add_argument(
        "-o",
        "--output",
        metavar="FILE",
        help="write the report to this file (default: the screen; ./dup-report.html for html)",
    )
    p.set_defaults(func=cmd_report)

    p = sub.add_parser(
        "similar",
        parents=[common, progress],
        help="list folders whose contents are mostly inside another folder",
        description="Find partly duplicate folders: for big folders A and B, the share of A's"
        " file contents (by bytes, ignoring names and layout) that is also somewhere in B."
        " Exact duplicates are left to `report`.",
    )
    p.add_argument(
        "--min-size",
        type=_size,
        default=parse_size("1G"),
        metavar="SIZE",
        help="compare only folders at least this big (default 1G)",
    )
    p.add_argument(
        "--min-share",
        type=_share,
        default=0.8,
        metavar="PERCENT",
        help="list pairs where at least this much of one is in the other (default 80)",
    )
    p.add_argument("--limit", type=int, help="show at most this many pairs")
    p.add_argument("--format", choices=["text", "json", "csv"], default="text")
    p.set_defaults(func=cmd_similar)

    # Folders as sets of content: A minus B, and the intersection.
    set_commands = {
        "diff": (
            "missing",
            "list what some folders have that others lack",
            "A minus B, the opposite of `report`: list the content of the given folders that"
            " has no copy in the --against folders, top-most folders first.",
        ),
        "common": (
            "common",
            "list what of some folders is also in others",
            "The intersection: list the content of the given folders that is also in the"
            " --against folders, top-most folders first.",
        ),
    }
    for name, (show, summary, description) in set_commands.items():
        p = sub.add_parser(
            name,
            parents=[common, progress],
            help=summary,
            description=description + " A file counts as there when the same content is"
            " anywhere on the other side, whatever its name or place. Needs a finished"
            " `dup hash --all` (or `--everything`).",
        )
        p.add_argument("folders", nargs="+", metavar="FOLDER", help="scanned folders: set A")
        p.add_argument(
            "--against",
            "--with",
            nargs="+",
            metavar="FOLDER",
            help="scanned folders: set B (default: everything else in the index)",
        )
        p.add_argument(
            "--min-size",
            type=_size,
            default=parse_size("100M"),
            metavar="SIZE",
            help="sum up parts smaller than this instead of listing them (default 100M)",
        )
        p.add_argument("--limit", type=int, help="show at most this many parts")
        p.add_argument(
            "--depth",
            type=int,
            metavar="N",
            help="don't open folders more than N levels below the given ones",
        )
        p.add_argument(
            "--force",
            action="store_true",
            help="run although `hash --all` isn't finished, counting undecided files as missing",
        )
        if name == "diff":
            p.add_argument(
                "--by-size",
                action="store_true",
                help="a preview before any hashing: list what is certainly missing because no"
                " file of that size is on the other side; the rest stays undecided",
            )
        p.add_argument("--format", choices=["text", "json", "csv"], default="text")
        p.set_defaults(func=cmd_diff, show=show)

    p = sub.add_parser("status", parents=[common], help="show what has been done so far")
    p.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except DupError as e:
        print(f"dup: error: {e}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, duckdb.InterruptException, RuntimeError) as e:
        # DuckDB turns Ctrl-C during a query into its own exception (in 2.x a RuntimeError
        # "Query interrupted"); any other RuntimeError is a real error.
        if isinstance(e, RuntimeError) and "interrupted" not in str(e).lower():
            raise
        if args.command == "scan":
            message = (
                "scan interrupted; inputs finished before that are saved, and the one being"
                " scanned is as it was"
            )
        elif args.command == "hash":
            message = "interrupted; hashes computed so far are saved, rerun to resume"
        else:
            message = "interrupted; nothing was changed"
        print(f"dup: {message}", file=sys.stderr)
        return 130
    finally:
        if getattr(args, "opened", False):
            store.fix_owner(args.db)
    return 0


def _stop(signum, frame) -> None:
    raise KeyboardInterrupt


def run() -> None:
    """The `dup` command: main(), then os._exit. A normal interpreter exit waits for worker
    processes, and one stuck in a filesystem call in the kernel can't be ended by any signal,
    so every exit path leaves this way. Each command closes the index before returning."""
    os.environ.setdefault("PYTHONSAFEPATH", "1")
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _stop)
    try:
        code = main()
    except SystemExit as e:  # argparse: --help, bad arguments
        code = e.code if isinstance(e.code, int) else 0 if e.code is None else 2
    except KeyboardInterrupt:
        print("dup: interrupted", file=sys.stderr)
        code = 130
    except BaseException:
        traceback.print_exc()
        code = 1
    with contextlib.suppress(Exception):
        sys.stdout.flush()
        sys.stderr.flush()
    helper_dir = getattr(multiprocessing.current_process(), "_config", {}).get("tempdir")
    if helper_dir:
        shutil.rmtree(helper_dir, ignore_errors=True)
    os._exit(code)
