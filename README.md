# dup

dup finds whole folders that exist more than once: repeated backups, machine dumps, copies of copies. It works across any number of folders and disks, and it only reports. It never changes, moves or deletes anything it scans.

It answers four questions:

- **Which folders can go?** `dup report` lists every folder whose files all have a copy in another folder, biggest first, in three tables: sets of identical folders, of which one has to stay; folders contained in a bigger one; and folders that a few named files keep from being contained.
- **Which folders are mostly inside another one?** `dup similar` lists them, for example "95% of backup-2019 is also in backup-2021".
- **The same as a page:** `dup report --format html` writes the report as one static page.
- **What is missing from a copy, and what is on both?** `dup diff` lists what some folders have that others lack, for example which folders of an archive aren't on a backup disk. `dup common` lists what both have.

The report looks like this:

```
94.2 GiB could be freed
4 folders

┌─────────────────────┬──────────┐
│ Identical folders   │     Size │
├─────────────────────┼──────────┤
│ photos              │ 41.2 GiB │
│ backups/2021/photos │          │
│ old-disk/photos     │          │
├─────────────────────┼──────────┤
│ music               │  8.7 GiB │
│ old-disk/music      │          │
└─────────────────────┴──────────┘

┌──────────────────────┬─────────┬────────────────┐
│ Folders              │    Size │ Contained in   │
├──────────────────────┼─────────┼────────────────┤
│ old-laptop/Documents │ 3.1 GiB │ archive/laptop │
└──────────────────────┴─────────┴────────────────┘

1 more folder can go except the files named, which have no copy in the other folder; that frees about 39.8 GiB more.

┌───────────────────┬──────────┬───────────────────────┬─────────────────────┐
│ Folders           │     Size │ Almost contained in   │ Except              │
├───────────────────┼──────────┼───────────────────────┼─────────────────────┤
│ old-disk/pictures │ 39.8 GiB │ photos                │ 1 file (128.0 KiB): │
│                   │          │                       │ 2019/IMG_0412.JPG   │
└───────────────────┴──────────┴───────────────────────┴─────────────────────┘
```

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
dup hash --all                   # read every file that could have a copy; `report` needs it to find contained folders
dup dirsig                       # work out each folder's signature
dup report --min-size 1G         # folders of at least 1 GiB that can be deleted, and where their content stays
dup similar --min-share 80       # folders mostly contained in another
dup report --format html -o dup.html   # the same as a page
dup diff /data --against /mnt/old-disk   # what /data has that the disk lacks
dup common /data --with /mnt/old-disk    # what of /data is also on the disk
dup diff /data --against /mnt/old-disk --by-size   # a first answer before any hashing
dup status                       # what is in the index, and what is left to do
dup forget /mnt/old-disk         # drop a folder from the index
```

From a checkout, `./dup.sh` runs the whole pass in one go: scan, hash, signatures, then the text report for folders of at least 1 GiB.

```bash
./dup.sh /data /mnt/old-disk     # scan these folders, then report
./dup.sh                         # rescan every folder already in the index, then report
MIN_SIZE=100M ./dup.sh           # another limit for the report
```

- **The index** is one file, `./dup.duckdb` by default; choose another with `--db`. It must not be inside a scanned folder.
- **Folders you can't read** are recorded as errors and never matched. Run `scan` and `hash` with `sudo` to include them; the index is handed back to your user afterwards.
- **Excluded names are remembered.** `--exclude` patterns are saved with the folder, so later scans of it skip the same names; give new ones to replace them, or `--no-exclude` to drop them. An excluded folder is never opened.
- **Long runs are safe to stop,** with Ctrl-C or `kill`. A scan checkpoints about once a minute and resumes when you scan the same folder again. `hash` keeps every finished hash.
- **A rescan that reads less replaces nothing.** If a folder that could be read last time can't be now, or a disk mounted inside the folder is gone, the scan stops and the index stays as it was. Pass `--accept-missing` if the files are really gone.
- **It uses half of the machine by default:** half of its cores (`-j`) and half of its memory (`--memory`).
- **Disks can come and go.** A disk that isn't mounted stays in the index, and its files are hashed when it is back.

## How it decides

- **The folder is the unit.** A folder's signature is built from the content hashes of everything below it, ignoring names unless you pass `dirsig --with-names`. Two folders with the same signature hold the same files.
- **Only possible duplicates are read.** A folder whose sizes don't match any other folder's can't be a duplicate, so its files are never hashed. `hash --all` hashes every file whose size occurs more than once, which makes `similar` more accurate and is what `diff` needs. `hash --everything` reads every file, for when the copy to compare with is on a disk you will scan later.
- **Matches are exact.** Files are compared by a full BLAKE2b hash, never by name, date or sampling.
- **Every copy counts.** A folder is contained in another when the other holds at least as many files of every content, and identical when that holds both ways. Finding contained folders needs `hash --all`. Nothing listed for removal is inside or around a folder that holds its content, so removing all of it leaves those folders as they are.
- **Almost contained** means everything in the folder except the named files has its own copy in the other folder. A folder is listed that way when at most 10 files, under 1% of its size, stand in the way. Deleting it loses those files and nothing else.
- **Small folders are counted, not listed.** A folder is a row of the report only if it is at least `--min-size` itself (100 MiB by default); the report says how many smaller ones could go as well.
- **Attached disks should be mounted read-only or `noatime`.** dup opens files without updating their access time where the system allows it, but reading a symlink can't avoid it.
- **A rescan keeps the hashes of unchanged files:** those at the same path with the same size and modification time. A file that was moved or renamed is read again.
- **Hardlinks are one file,** so copies that are hardlinks of each other are counted as freeing nothing. This holds inside one scanned folder; across two separately scanned folders they count as copies.

## Where it runs

dup uses nothing specific to one filesystem. The tests run on Linux and macOS for every push.

| System | State |
|---|---|
| Linux | Tested on Debian 13 |
| FreeBSD | Tested on FreeBSD 14 |
| macOS | Tested on GitHub's macOS runners |
| Windows | Not supported |

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format .
```

The index schema is managed with Alembic, in `src/dup/migrations`. A schema change is a new revision there.

## Licence

Apache-2.0. See `LICENSE`.
