# dup

dup finds whole folders that exist more than once: repeated backups, machine dumps, copies of copies. It works across any number of folders and disks, and it only reports. It never changes, moves or deletes anything it scans.

It answers four questions:

- **Which folders can go?** `dup report` lists folders to keep, each with the folders that are equal to it and the folders that are subsets of it, ranked by the disk space that removing those would free.
- **Which folders are mostly inside another one?** `dup similar` lists them, for example "95% of backup-2019 is also in backup-2021".
- **Where are the duplicates?** `dup report --format html` writes the same list as one page, with how much of each top folder is duplicated.
- **What is missing from a copy, and what is on both?** `dup diff` lists what some folders have that others lack, for example which folders of an archive aren't on a backup disk. `dup common` lists what both have.

## Install

dup needs Python 3.13 or newer. From a checkout of this repository:

```bash
pipx install .        # or: uv tool install .
```

Its one compiled dependency is [DuckDB](https://duckdb.org), which has ready-made packages for Linux, macOS and Windows.

## Use

```bash
dup scan /data /mnt/old-disk     # list every file; add or rescan folders
dup scan /data --exclude .cache --exclude '*.tmp'   # leave names out, at any depth
dup hash                         # read the files that could be duplicates
dup dirsig                       # work out each folder's signature
dup report --min-size 1G         # folders to keep, with their equals and subsets
dup similar --min-share 80       # folders mostly contained in another
dup report --format html -o dup.html   # the same as a page, with where the duplicates are
dup diff /data --against /mnt/old-disk   # what /data has that the disk lacks
dup common /data --with /mnt/old-disk    # what of /data is also on the disk
dup diff /data --against /mnt/old-disk --by-size   # a first answer before any hashing
dup status                       # what is in the index, and what is left to do
dup forget /mnt/old-disk         # drop a folder from the index
```

- **The index** is one file, `./dup.duckdb` by default; choose another with `--db`. It must not be inside a scanned folder.
- **Folders you can't read** are recorded as errors and never matched. Run `scan` and `hash` with `sudo` to include them; the index is handed back to your user afterwards.
- **Excluded names are remembered.** `--exclude` patterns are saved with the folder, so later scans of it skip the same names; give new ones to replace them, or `--no-exclude` to drop them. An excluded folder is never opened.
- **Long runs are safe to stop.** A scan checkpoints about once a minute and resumes when you scan the same folder again. `hash` keeps every finished hash.
- **Disks can come and go.** A disk that isn't mounted stays in the index, and its files are hashed when it is back.

## How it decides

- **The folder is the unit.** A folder's signature is built from the content hashes of everything below it, ignoring names unless you pass `dirsig --with-names`. Two folders with the same signature hold the same files.
- **Only possible duplicates are read.** A folder whose sizes don't match any other folder's can't be a duplicate, so its files are never hashed. `hash --all` hashes every file whose size occurs more than once, which makes `similar` more accurate and is what `diff` needs. `hash --everything` reads every file, for when the copy to compare with is on a disk you will scan later.
- **Matches are exact.** Files are compared by a full BLAKE2b hash, never by name, date or sampling.
- **Every copy counts.** A folder is a subset of another when the other holds at least as many files of every content, and equal when that holds both ways. Subsets need `hash --all`. Nothing listed for removal is inside or around a folder to keep, so removing all of it leaves every kept folder as it is.
- **Attached disks should be mounted read-only or `noatime`.** dup opens files without updating their access time where the system allows it, but reading a symlink can't avoid it.
- **A rescan keeps the hashes of unchanged files:** those at the same path with the same size and modification time. A file that was moved or renamed is read again.
- **Hardlinks are one file,** so copies that are hardlinks of each other are counted as freeing nothing. This holds inside one scanned folder; across two separately scanned folders they count as copies.

## Where it runs

dup uses nothing specific to one filesystem.

| System | State |
|---|---|
| Linux | Tested on Debian 13 |
| macOS, Windows, FreeBSD | Not tested yet |

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format .
```

The index schema is managed with Alembic, in `src/dup/migrations`. A schema change is a new revision there.

## Licence

Apache-2.0. See `LICENSE`.
