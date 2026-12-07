"""initial schema

Revision ID: 0001
Revises: 
Create Date: 2026-12-06 17:27:18.066890

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0001'
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


SCHEMA = """
CREATE TABLE meta (key VARCHAR NOT NULL, value VARCHAR NOT NULL);

CREATE SEQUENCE inputs_id;
CREATE TABLE inputs (
    id         INTEGER NOT NULL DEFAULT nextval('inputs_id'),
    path       BLOB NOT NULL,
    fs_key     VARCHAR NOT NULL,
    fs_label   VARCHAR NOT NULL,
    scanned_at VARCHAR NOT NULL,
    dirs       BIGINT NOT NULL,
    files      BIGINT NOT NULL,
    bytes      BIGINT NOT NULL,
    errors     BIGINT NOT NULL
);

CREATE SEQUENCE filesystems_id;
CREATE TABLE filesystems (
    id         INTEGER NOT NULL DEFAULT nextval('filesystems_id'),
    key        VARCHAR NOT NULL,   -- fsid key, "#<scan>" added when inodes aren't stable
    fstype     VARCHAR NOT NULL,
    source     VARCHAR NOT NULL,
    stable_ino BOOLEAN NOT NULL
);

CREATE TABLE entries (
    id       BIGINT NOT NULL,
    parent   BIGINT,              -- NULL for the input folder itself
    name     BLOB NOT NULL,
    path     BLOB NOT NULL,
    kind     VARCHAR NOT NULL,    -- f file, d dir, l symlink, o other, x unknown (stat failed)
    input    INTEGER NOT NULL,
    fs       INTEGER NOT NULL,
    ino      UBIGINT,
    size     BIGINT,
    alloc    BIGINT,              -- allocated bytes on disk: st_blocks * 512
    mtime_ns BIGINT,
    depth    SMALLINT NOT NULL,
    target   BLOB,                -- symlink target
    error    VARCHAR
);

CREATE SEQUENCE scans_id;
CREATE TABLE scans (
    id            INTEGER NOT NULL DEFAULT nextval('scans_id'),
    path          BLOB NOT NULL,
    fs_key        VARCHAR NOT NULL,
    fs_label      VARCHAR NOT NULL,
    phase         VARCHAR NOT NULL DEFAULT 'list',  -- list, then stat
    started_at    VARCHAR NOT NULL,
    checkpoint_at VARCHAR
);

-- Pass 1: every name a scan has listed. Folders are complete here (lstat'ed while listing),
-- other entries carry readdir's type hint and inode number, and their parent's filesystem.
CREATE TABLE scan_names (
    scan   INTEGER NOT NULL,
    id     BIGINT NOT NULL,
    parent BIGINT,
    name   BLOB NOT NULL,
    path   BLOB NOT NULL,
    kind   VARCHAR NOT NULL,  -- d, f, l, o, or ? (unknown until stat'ed)
    fs     INTEGER NOT NULL,
    ino    UBIGINT,           -- folders: from lstat
    d_ino  UBIGINT,           -- others: from readdir, the order of pass 2
    depth  SMALLINT NOT NULL,
    error  VARCHAR
);

-- Pass 2: lstat results of the non-folders.
CREATE TABLE scan_stats (
    scan     INTEGER NOT NULL,
    id       BIGINT NOT NULL,
    kind     VARCHAR NOT NULL,  -- f, l, o, or x (failed, or changed since listing)
    fs       INTEGER,
    ino      UBIGINT,
    size     BIGINT,
    alloc    BIGINT,
    mtime_ns BIGINT,
    target   BLOB,
    error    VARCHAR
);

-- Folders pass 1 still has to list, as of its last checkpoint, they have reserved ids.
CREATE TABLE scan_stack (
    scan   INTEGER NOT NULL,
    id     BIGINT NOT NULL,
    parent BIGINT,
    name   BLOB NOT NULL,
    path   BLOB NOT NULL,
    fs     INTEGER NOT NULL,  -- the parent's filesystem, until the folder's own lstat
    depth  SMALLINT NOT NULL,
    d_ino  UBIGINT            -- from the parent's readdir: folders are listed in inode order
);

CREATE TABLE inodes (
    fs       INTEGER NOT NULL,
    ino      UBIGINT NOT NULL,
    size     BIGINT NOT NULL,
    mtime_ns BIGINT NOT NULL,
    alloc    BIGINT NOT NULL,
    partial  BLOB,                -- BLAKE2b-128 of the first and last 64 KiB
    full_hash BLOB,               -- BLAKE2b-256 of the whole file
    error    VARCHAR,
    scope    BOOLEAN              -- inside a folder that could be a duplicate: worth hashing
);

CREATE TABLE hash_results (
    fs       INTEGER NOT NULL,
    ino      UBIGINT NOT NULL,
    size     BIGINT NOT NULL,
    mtime_ns BIGINT NOT NULL,
    partial  BLOB,
    full_hash BLOB,
    error    VARCHAR
);

CREATE TABLE dirs (
    id    BIGINT NOT NULL,        -- entries.id
    sig   VARCHAR,                -- NULL when the directory holds nothing that counts
    files BIGINT NOT NULL,        -- non-empty files in the whole subtree
    bytes BIGINT NOT NULL,        -- apparent size of the subtree
    alloc BIGINT NOT NULL         -- allocated size (hardlinks counted once per link)
);
"""


def upgrade() -> None:
    """Upgrade schema."""
    for statement in SCHEMA.split(";"):  # comments hold no ';'
        if statement.strip():
            op.execute(statement)


def downgrade() -> None:
    """Downgrade schema."""
    pass
