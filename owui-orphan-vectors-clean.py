#!/usr/bin/env python3
"""Sweep orphaned vectors from the OpenWebUI Chroma vector store.

A vector is an ORPHAN when its file_id metadata points to a file record
that no longer exists in the webui.db 'file' table. This happens when
this OpenWebUI version's cascade delete removes the file record but
leaves its vectors behind.

Two orphan shapes are handled:
  1. whole collection named "file-<id>" where <id> is not in the file table
  2. individual chunks (by metadata file_id) inside KB collections

Safety:
  - DRY-RUN by default: nothing is deleted, only reported.
  - Refuses to run while open-webui service is active (Chroma holds locks).
  - Refuses to run with the system python if chromadb is missing, and
    prints the correct interpreter path instead of a raw traceback.

Runs ON THE OPENWEBUI HOST, not from your workstation: it
needs the open-webui venv python (where chromadb lives), the local
vector_db directory, and checks the local systemd user service. Clone
this repo on the host and run it there:
    ~/.local/share/uv/tools/open-webui/bin/python \
        owui-orphan-vectors-clean.py            # preview
    ~/.local/share/uv/tools/open-webui/bin/python \
        owui-orphan-vectors-clean.py --apply    # delete

Paths: --db / --vector-db flags > sync-config.yaml > conventional defaults.

Exit codes:
    0 - ok (orphans found or not)
    1 - precondition failure (service running, chromadb missing, db missing)
    2 - chroma operation error
"""

import argparse
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import yaml

DEFAULT_CONFIG = Path(__file__).parent / "sync-config.yaml"
DEFAULT_DB = Path.home() / "openwebui/webui.db"
DEFAULT_VECTOR_DB = Path.home() / "openwebui/vector_db"
SERVICE = "open-webui.service"
VENV_PY = Path.home() / ".local/share/uv/tools/open-webui/bin/python"


def fail(msg: str, code: int = 1) -> int:
    print(f"ERROR: {msg}", file=sys.stderr)
    return code


def precheck_chromadb() -> int | None:
    # Give a human-readable hint instead of ModuleNotFoundError traceback
    try:
        import chromadb  # noqa: F401
    except ImportError:
        return fail(
            "chromadb not importable - you are probably using the system "
            f"python. Run this script with the open-webui venv interpreter:\n"
            f"  {VENV_PY} {Path(__file__)}",
        )
    return None


def service_is_active() -> bool:
    r = subprocess.run(
        ["systemctl", "--user", "is-active", "--quiet", SERVICE],
        check=False,
    )
    return r.returncode == 0


def load_known_file_ids(db_path: Path) -> set[str]:
    # Read-only connection: never write webui.db from this script
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return {row[0] for row in con.execute("SELECT id FROM file")}
    finally:
        con.close()


def backup_vector_db(vector_db: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = Path.home() / f"backups/openwebui/vector_db.pre-orphan-{stamp}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(vector_db, dest)
    return dest


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Sweep orphaned Chroma vectors (dry-run by default)",
    )
    ap.add_argument(
        "--apply", action="store_true",
        help="actually delete orphans (default: dry-run preview only)",
    )
    ap.add_argument(
        "--no-backup", action="store_true",
        help="skip vector_db backup before --apply (not recommended)",
    )
    ap.add_argument("--db", type=Path, default=None,
                    help="path to webui.db (default: db_path from config, "
                         f"then {DEFAULT_DB})")
    ap.add_argument("--vector-db", type=Path, default=None,
                    help="chroma store dir (default: vector_db_path from "
                         f"config, then {DEFAULT_VECTOR_DB})")
    args = ap.parse_args()

    # Friendly hint for the most common mistake BEFORE anything else
    if err := precheck_chromadb():
        return err

    # Paths: flag > config > conventional default. Defaults below match a
    # non-standard layout; most installs keep data under ~/.open-webui or
    # ./data - pass the flags or set db_path / vector_db_path in config.
    cfg: dict = {}
    if DEFAULT_CONFIG.exists():
        cfg = yaml.safe_load(DEFAULT_CONFIG.read_text())
    db_path = (args.db
               or (Path(cfg["db_path"]).expanduser() if cfg.get("db_path") else None)
               or DEFAULT_DB)
    vector_db = (args.vector_db
                 or (Path(cfg["vector_db_path"]).expanduser()
                     if cfg.get("vector_db_path") else None)
                 or DEFAULT_VECTOR_DB)

    if not db_path.exists():
        return fail(f"webui.db not found at {db_path}")
    if not vector_db.exists():
        return fail(f"vector store not found at {vector_db}")

    if service_is_active():
        return fail(
            f"{SERVICE} is active - stop it first "
            f"(systemctl --user stop {SERVICE})",
        )

    try:
        known = load_known_file_ids(db_path)
    except sqlite3.Error as e:
        return fail(f"cannot read {db_path}: {e}")

    from chromadb import PersistentClient

    client = PersistentClient(path=str(vector_db))

    plan_collections: list[str] = []          # whole orphan collections
    plan_chunks: list[tuple[str, str, int]] = []  # (collection, file_id, n)
    total_orphans = 0

    try:
        for col in client.list_collections():
            name = col.name
            # Shape 1: per-file collection whose file record is gone
            if name.startswith("file-") and name[5:] not in known:
                n = col.count()
                plan_collections.append(name)
                total_orphans += n
                print(f"ORPHAN COLLECTION: {name} ({n} vectors)")
                continue
            # Shape 2: orphan chunks inside a live collection
            res = col.get(include=["metadatas"])
            counts: dict[str, int] = {}
            for m in res["metadatas"]:
                fid = (m or {}).get("file_id")
                if fid:
                    counts[fid] = counts.get(fid, 0) + 1
            for fid, n in sorted(counts.items()):
                if fid not in known:
                    plan_chunks.append((name, fid, n))
                    total_orphans += n
                    print(f"ORPHAN CHUNKS: collection={name} "
                          f"file_id={fid} chunks={n}")
    except Exception as e:  # chroma errors vary across versions
        return fail(f"chroma scan failed: {e}", code=2)

    print(f"\n{'DRY-RUN' if not args.apply else 'APPLY'}: "
          f"collections={len(plan_collections)} "
          f"chunk_groups={len(plan_chunks)} "
          f"total_orphan_vectors={total_orphans}")

    if total_orphans == 0:
        print("Nothing to do - vector store is clean.")
        return 0

    if not args.apply:
        print("This was a preview. Re-run with --apply to execute.")
        return 0

    if not args.no_backup:
        dest = backup_vector_db(vector_db)
        print(f"Backup created: {dest}")

    try:
        for name in plan_collections:
            client.delete_collection(name)
            print(f"DELETED collection: {name}")
        for name, fid, _n in plan_chunks:
            col = client.get_collection(name)
            col.delete(where={"file_id": fid})
            print(f"DELETED chunks: collection={name} file_id={fid}")
    except Exception as e:
        return fail(f"deletion failed (backup is intact): {e}", code=2)

    print("Cleanup done. Start the service and re-run the retrieval probe:")
    print(f"  systemctl --user start {SERVICE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
