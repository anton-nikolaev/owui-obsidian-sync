#!/usr/bin/env python3
"""Seed a single state.json entry by hand.

Use when the server has a file attached that the local state lost
(e.g. after manual API experiments). Values come from the DB:

    sqlite3 "file:~/openwebui/webui.db?mode=ro" \\
      "SELECT kf.file_id, f.filename FROM knowledge_file kf
       JOIN file f ON f.id = kf.file_id;"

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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--vault", type=Path, required=True, help="vault root dir")
    ap.add_argument("--rel", required=True, help="vault-relative file path")
    ap.add_argument("--kb", required=True, help="knowledge base id")
    ap.add_argument("--file-id", required=True, help="OpenWebUI file id")
    ap.add_argument("--state", type=Path, default=None,
                    help="state file (default: state_path from config, "
                         "then the conventional default)")
    args = ap.parse_args()
    state_file = (args.state
                  or (Path(cfg["state_path"]).expanduser()
                      if cfg.get("state_path") else None)
                  or STATE)   # plus: read config for state_path, same as reconcile

    p = args.vault.expanduser().resolve() / args.rel
    if not p.is_file():
        print(f"ERROR: file not found: {p}")
        return 1
    h = hashlib.sha256(p.read_bytes()).hexdigest()

    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    state[args.rel] = {"hash": h, "kb": args.kb, "file_id": args.file_id}
    STATE.write_text(json.dumps(state, indent=2, ensure_ascii=False))
    print("seeded:", args.rel, "total entries:", len(state))
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
