#!/usr/bin/env python3
"""One-time cleanup of partial state after a crashed sync run.

Default is DRY-RUN: lists what would be removed. Pass --apply to actually
delete. Only files NOT referenced by any knowledge base, chat, channel or
note are considered orphans.

Attachments are read directly from the OpenWebUI SQLite database
(strictly read-only; see owui_db.py) because the REST API does not
expose the knowledge->file mapping in this version. The db may be a
local path or an ssh://host/ABSOLUTE/path spec: with the ssh form the
query runs on the OpenWebUI host over SSH and the database never
leaves the server.

Usage:
    owui-clean.py                       # preview
    owui-clean.py --apply               # remove orphans only
    owui-clean.py --apply --kb <id>     # also empty a specific KB
    owui-clean.py --apply --all-kb      # also empty ALL KBs from sync-config.yaml
"""

import argparse
import sys
from pathlib import Path

import requests
import yaml

from owui_db import query_rows

DEFAULT_CONFIG = Path(__file__).parent / "sync-config.yaml"
DEFAULT_TOKEN = Path.home() / ".config" / "obsidian-sync" / "token"
DEFAULT_DB = Path.home() / "openwebui" / "webui.db"


def kb_attachments(db_spec: str) -> dict[str, list[str]]:
    """knowledge_id -> [file_id, ...] from knowledge_file table."""
    rows = query_rows(
        db_spec, "SELECT knowledge_id, file_id FROM knowledge_file"
    )
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r["knowledge_id"], []).append(r["file_id"])
    return out


def protected_file_ids(db_spec: str) -> set[str]:
    """file_ids referenced by KBs, chats, channels or notes.

    Chat attachments live in chat_file (not knowledge_file), so both
    must be checked to avoid deleting files used in chats.
    """
    protected: set[str] = set()
    queries = [
        "SELECT DISTINCT file_id AS v FROM knowledge_file",
        "SELECT DISTINCT file_id AS v FROM chat_file",
        "SELECT DISTINCT file_id AS v FROM channel_file",
    ]
    # Dynamically check optional tables to stay version-proof
    tables = {
        r["name"]
        for r in query_rows(
            db_spec, "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    if "note" in tables:
        # pragma_table_info as a SELECT-able table function (SQLite 3.16+):
        # the read-only db module refuses bare PRAGMA statements
        note_cols = [
            r["name"] for r in query_rows(
                db_spec, "SELECT name FROM pragma_table_info('note')"
            )
        ]
        for col in ("file_ids", "files"):
            if col in note_cols:
                queries.append(
                    f"SELECT DISTINCT value AS v FROM json_each(note.{col})"
                )
                break
    for q in queries:
        try:
            for r in query_rows(db_spec, q):
                if r["v"]:
                    protected.add(r["v"])
        except Exception:
            pass  # table/column missing in this version - skip
    return protected


def file_label(f: dict | None) -> str:
    if not f:
        return "?"
    meta = f.get("meta") if isinstance(f.get("meta"), dict) else {}
    return meta.get("name", "?")


class Owui:
    def __init__(self, base: str, token: str):
        self.base = base.rstrip("/")
        self.h = {"Authorization": f"Bearer {token}"}

    def _get(self, url: str):
        r = requests.get(url, headers=self.h, timeout=(10, 120))
        r.raise_for_status()
        return r.json()

    @staticmethod
    def _unwrap(data, keys=("items", "data", "results")):
        # List endpoints: plain list (old), paginated dict (new), or None
        if data is None:
            return []
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for k in keys:
                v = data.get(k)
                if isinstance(v, list):
                    return v
        raise ValueError(f"Unexpected API response shape: {type(data)}")

    def list_kbs(self) -> list:
        return self._unwrap(self._get(f"{self.base}/api/v1/knowledge/"))

    def list_files(self) -> list:
        return self._unwrap(self._get(f"{self.base}/api/v1/files/"))

    def detach(self, kb_id: str, file_id: str) -> None:
        r = requests.post(
            f"{self.base}/api/v1/knowledge/{kb_id}/file/remove",
            headers=self.h, json={"file_id": file_id}, timeout=(10, 300),
        )
        r.raise_for_status()

    def delete_file(self, file_id: str) -> None:
        r = requests.delete(
            f"{self.base}/api/v1/files/{file_id}",
            headers=self.h, timeout=(10, 300),
        )
        r.raise_for_status()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--token", type=Path, default=DEFAULT_TOKEN)
    ap.add_argument("--db", type=Path, default=None,
                    help="db spec: local path or ssh://host/abs/path "
                         "(default: db_path from config, then the "
                         "conventional local default)")
    ap.add_argument("--apply", action="store_true", help="actually delete (default: preview)")
    ap.add_argument("--kb", action="append", default=[], help="empty this KB id (repeatable)")
    ap.add_argument("--all-kb", action="store_true", help="empty all KBs from the config")
    args = ap.parse_args()

    cfg = yaml.safe_load(args.config.read_text())
    base = cfg["api_base"]
    owui = Owui(base, args.token.read_text().strip())
    apply = args.apply

    # db spec: --db flag wins, then db_path from config, then the
    # conventional local default (see owui_db.py for the ssh:// form)
    db_spec = (str(args.db) if args.db else None) \
        or cfg.get("db_path") or str(DEFAULT_DB)

    kb_ids = set(args.kb)
    if args.all_kb:
        kb_ids |= {
            e["knowledge_id"]
            for e in cfg["mapping"]
            if e.get("knowledge_id") and e["knowledge_id"] != "null"
        }

    all_files = {f["id"]: f for f in owui.list_files()}

    # Attachment truth comes from the DB (read-only), not the API
    kb_attach_map = kb_attachments(db_spec)
    protected = protected_file_ids(db_spec)
    kb_files_total = sum(len(v) for v in kb_attach_map.values())

    # 1. Empty selected KBs (detach via API + delete file)
    for kb_id in kb_ids:
        for fid in kb_attach_map.get(kb_id, []):
            print(f"KB {kb_id}: detach+delete {fid} ({file_label(all_files.get(fid))})")
            if apply:
                try:
                    owui.detach(kb_id, fid)
                except requests.HTTPError as e:
                    print(f"  WARN detach failed: {e}", file=sys.stderr)
                owui.delete_file(fid)

    # 2. Delete orphans: not referenced by any KB, chat or channel
    orphans = [f for f in all_files.values() if f["id"] not in protected]
    for f in orphans:
        print(f"ORPHAN: delete {f['id']} ({file_label(f)})")
        if apply:
            owui.delete_file(f["id"])

    print(f"\n{'APPLIED' if apply else 'DRY-RUN'}: "
          f"total_files={len(all_files)} kb_files={kb_files_total} "
          f"protected={len(protected)} orphans={len(orphans)}")
    if not apply:
        print("This was a preview. Re-run with --apply to execute.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
