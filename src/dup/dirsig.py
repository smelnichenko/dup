"""Stage 3: a content signature for every directory, computed bottom-up like a Merkle tree.

A directory's signature is a hash of its children's tokens: each file's content (its full
hash, or a token of its own when it can't match anything), each symlink's target and each
subdirectory's signature (store.py lists the exact tokens). Empty files and empty directories
are left out, and names too unless asked for, so renamed copies still match. Anything
unreadable makes its directory unique.

The work runs inside DuckDB (store.sign_dirs), one depth level at a time from the deepest.
"""

import logging

from dup import DupError, store
from dup.util import Ticker

logger = logging.getLogger(__name__)


def compute(conn, *, with_names: bool = False, force: bool = False,
            progress: float = 15.0) -> int:  # fmt: skip
    """Fill the dirs table. Returns the number of directories signed."""
    store.ensure_hash_scope(conn)
    left = store.remaining(conn)  # only files that can change a result
    if left and not force:
        raise DupError(
            f"hashing isn't finished ({left:,} files still need a hash). Run `dup hash`"
            " first; if some are on disks that aren't connected"
            " (`dup status` shows which), connect them, or pass --force: files without a"
            " hash never match, so duplicates can be missed but never invented"
        )
    ticker = Ticker(progress)

    def on_level(depth: int, max_depth: int) -> None:
        if ticker.due():
            logger.info(f"dirsig: depth {depth} of {max_depth}")

    return store.sign_dirs(conn, with_names, on_level)
