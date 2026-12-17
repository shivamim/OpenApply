#!/usr/bin/env python3
"""Create a consistent SQLite backup, even while the single service is running."""
import argparse
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

def backup(source:Path,destination:Path):
    source=source.resolve();destination=destination.resolve()
    if not source.is_file():raise ValueError("Database does not exist")
    if destination.exists():raise ValueError("Destination already exists")
    destination.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    fd,name=tempfile.mkstemp(prefix=".openapply-backup-",dir=destination.parent)
    os.close(fd);tmp=Path(name)
    try:
        with closing(sqlite3.connect(source.as_uri()+"?mode=ro",uri=True,timeout=30)) as src,closing(sqlite3.connect(tmp)) as out:
            src.backup(out,pages=256,sleep=.05)
            out.commit()
            if out.execute("PRAGMA integrity_check").fetchone()[0]!="ok":raise ValueError("Backup integrity check failed")
        if os.name!="nt":os.chmod(tmp,0o600)
        # Exclusive destination creation; no accidental replacement.
        os.link(tmp,destination)
    finally:
        tmp.unlink(missing_ok=True)
    return destination

if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source",type=Path);parser.add_argument("destination",type=Path)
    args=parser.parse_args()
    try:print(backup(args.source,args.destination))
    except (ValueError,OSError,sqlite3.Error) as exc:parser.exit(1,f"Backup failed: {exc}\n")
