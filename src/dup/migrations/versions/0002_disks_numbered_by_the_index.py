"""disks numbered by the index

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-06 19:53:05.843673

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0002'
down_revision: Union[str, Sequence[str], None] = '0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


CHANGES = """
-- A disk is a number the index hands out while a scan runs, not a key read from the mount
-- table, so nothing is recorded about it. The numbers keep coming from the filesystems_id
-- sequence, and those already in entries and inodes stay as they are.
DROP TABLE filesystems;

-- Whether the folder was a mount point when scanned (NULL: not recorded). An input whose
-- folder is one no longer has lost its disk.
ALTER TABLE inputs ADD COLUMN mounted BOOLEAN;
ALTER TABLE inputs DROP COLUMN fs_key;
ALTER TABLE inputs DROP COLUMN fs_label;
ALTER TABLE scans ADD COLUMN mounted BOOLEAN;
ALTER TABLE scans DROP COLUMN fs_key;
ALTER TABLE scans DROP COLUMN fs_label;
"""


def upgrade() -> None:
    """Upgrade schema."""
    for statement in CHANGES.split(";"):  # comments hold no ';'
        if statement.strip():
            op.execute(statement)


def downgrade() -> None:
    """Downgrade schema."""
    raise NotImplementedError("the dropped filesystem keys can't be rebuilt")
