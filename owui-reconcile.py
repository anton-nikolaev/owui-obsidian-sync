#!/usr/bin/env python3
"""Reconcile state.json with what OpenWebUI actually has attached.

Client-side attach may have timed out while the server succeeded.
This script finds attached files by content hash (file.hash column)
and seeds state.json, so the next sync run treats them as unchanged
instead of re-uploading (which would hit DUPLICATE_CONTENT).

All paths are configurable - nothing about the environment is assumed:
    python3 owui-reconcile.py --vault ~/path/to/vault
    # optional overrides: --config, --state, --db

The db may be a local path or an ssh://host/ABSOLUTE/path spec
(see owui_db.py): the query runs on the OpenWebUI host over SSH,
strictly read-only -- the database never leaves the server.
"""
import argparse
import hashlib
import json
from pathlib import Path

import yaml

from owui_db import query_rows

DEFAULT_CONFIG = Path(__file__).parent / "sync-config.yaml"
DEFAULT_STATE = Path.home() / ".local/state/obsidian-sync/state.json"
DEFAULT_DB = Path.home() / "openwebui/webui.db"


def resolve_kb(rel: str, mapping: list) -> str | None:
    best, best_len = None, 0
    for entry in mapping:
        prefix = entry["prefix"].rstrip("/") + "/"
        if rel.startswith(prefix) and len(prefix) > best_len:
            best, best_len = entry, len(prefix)
    return best["knowledge_id"] if best else None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--vault", type=Path, required=True,
                    help="vault root dir")
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--state", type=Path, default=None,
                    help="state file (default: state_path from config, "
                         "then the conventional default)")
    ap.add_argument("--db", type=Path, default=None,
                    help="db spec: local path or ssh://host/abs/path "
                         "(default: db_path from config, then the "
                         "conventional local default)")
    args = ap.parse_args()

    cfg = yaml.safe_load(args.config.read_text())
    state_file = (args.state
                  or (Path(cfg["state_path"]).expanduser()
                      if cfg.get("state_path") else None)
                  or DEFAULT_STATE)
    # --db flag wins, then db_path from config, then the conventional
    # default. ssh:// specs must stay raw strings: Path() would mangle
    # them (it collapses the "//" and drops the host part).
    db = str(args.db) if args.db else None
    if db is None and cfg.get("db_path"):
        db = str(cfg["db_path"])
    db = db or str(DEFAULT_DB)
    vault = args.vault.expanduser().resolve()

    # Read-only: never write webui.db, local or remote (see owui_db.py)
    rows = query_rows(
        str(db),
        "SELECT f.hash, f.id, kf.knowledge_id "
        "FROM knowledge_file kf JOIN file f ON f.id = kf.file_id",
    )
    by_hash = {r["hash"]: (r["id"], r["knowledge_id"])
               for r in rows if r["hash"]}

    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    seeded = 0
    for p in sorted(vault.rglob("*")):
        if not p.is_file():
            continue
        parts = p.relative_to(vault).parts
        if any(x.startswith(".") for x in parts):
            continue
        rel = str(p.relative_to(vault))
        kb = resolve_kb(rel, cfg["mapping"])
        if not kb or kb == "null" or rel in state:
            continue
        if p.stat().st_size == 0:
            print(f"EMPTY FILE (fix or delete, sync will skip it): {rel}")
            continue
        h = hashlib.sha256(p.read_bytes()).hexdigest()
        hit = by_hash.get(h)
        if hit:
            fid, kb_actual = hit
            state[rel] = {"hash": h, "kb": kb_actual, "file_id": fid}
            print(f"SEEDED: {rel} -> {kb_actual} ({fid})")
            seeded += 1

    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(state, indent=2, ensure_ascii=False))
    print(f"\nSeeded {seeded} files. State now has {len(state)} entries "
          f"({state_file}).")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
