#!/usr/bin/env python3
"""Seed a single state.json entry by hand.

Use when the server has a file attached that the local state lost
(e.g. after manual API experiments). Find the values by querying
the OpenWebUI database read-only (local path or ssh:// spec):

    python3 -c 'from owui_db import query_rows; \
        [print(r) for r in query_rows("ssh://HOST/ABS/path/webui.db", \
        "SELECT kf.knowledge_id, kf.file_id, f.filename FROM knowledge_file kf \
        JOIN file f ON f.id = kf.file_id")]'

Usage:
    state-seed.py --vault ~/path/to/vault \\
        --rel somekb/index.md \\
        --kb 00000000-0000-0000-0000-000000000000 \\
        --file-id 00000000-0000-0000-0000-000000000001
"""
import argparse
import hashlib
import json
from pathlib import Path

import yaml

DEFAULT_CONFIG = Path(__file__).parent / "sync-config.yaml"
DEFAULT_STATE = Path.home() / ".local" / "state" / "obsidian-sync" / "state.json"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--vault", type=Path, required=True, help="vault root dir")
    ap.add_argument("--rel", required=True, help="vault-relative file path")
    ap.add_argument("--kb", required=True, help="knowledge base id")
    ap.add_argument("--file-id", required=True, help="OpenWebUI file id")
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--state", type=Path, default=None,
                    help="state file (default: state_path from config, "
                         "then the conventional default)")
    args = ap.parse_args()

    # Same resolution order as obsidian-sync.py / owui-reconcile.py:
    # --state flag wins, then state_path from config, then the default.
    cfg = yaml.safe_load(args.config.read_text()) \
        if args.config.exists() else {}
    state_file = (args.state
                  or (Path(cfg["state_path"]).expanduser()
                      if cfg.get("state_path") else None)
                  or DEFAULT_STATE)

    p = args.vault.expanduser().resolve() / args.rel
    if not p.is_file():
        print(f"ERROR: file not found: {p}")
        return 1
    h = hashlib.sha256(p.read_bytes()).hexdigest()

    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    state[args.rel] = {"hash": h, "kb": args.kb, "file_id": args.file_id}
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(state, indent=2, ensure_ascii=False))
    print("seeded:", args.rel, "total entries:", len(state), "->", state_file)
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
