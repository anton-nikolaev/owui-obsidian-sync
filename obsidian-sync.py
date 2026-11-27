#!/usr/bin/env python3
"""Sync an Obsidian vault (git working copy) into OpenWebUI knowledge bases.

Crash-safe: state is persisted after EVERY file, so an interrupted run
never leads to duplicates on re-run.

Move detection: a file moved/renamed between folders (i.e. between KBs)
reuses the already-uploaded file_id when it survives the detach; if this
OpenWebUI version's cascade delete kills the file record, falls back to
an honest full re-upload (no dangling rows, no silent corruption).

Cascade-aware: in this OpenWebUI version knowledge/{id}/file/remove
deletes the FILE RECORD itself, not just the link. Consequences handled:
  - moves detach FIRST, then verify via GET /api/v1/files/{id};
  - 400 on a removal detach = record already gone (REMOVE-GONE);
  - UPDATE detaches the stale revision after the new one is attached.

Fail-fast: verifies at startup that every KB id from the config exists
(read-only check, runs in --dry-run too).

Usage:
    obsidian-sync.py [--dry-run] [--config PATH] [--api-base URL] [--token PATH] [--vault PATH] [--state PATH]

Exit codes:
    0 - success (empty-file skips are informational only)
    1 - missing KB in config, one or more files FAILED to sync,
        or UNMAPPED files were found
"""

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

import requests
import yaml

DEFAULT_CONFIG = Path(__file__).parent / "sync-config.yaml"
DEFAULT_STATE = Path.home() / ".local" / "state" / "obsidian-sync" / "state.json"
DEFAULT_TOKEN = Path.home() / ".config" / "obsidian-sync" / "token"

# (connect, read) timeouts. Read must be generous: attach triggers
# CPU-bound embedding on the server and can take minutes per file.
T_UPLOAD = (10, 600)
T_ATTACH = (10, 600)
T_DETACH = (10, 300)
T_GET = (10, 60)


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def resolve_kb(rel_path: str, mapping: list) -> str | None:
    """Return knowledge_id for a vault-relative path, longest prefix wins.

    Returns None if no prefix matches (unmapped).
    """
    best = None
    best_len = 0
    for entry in mapping:
        prefix = entry["prefix"].rstrip("/") + "/"
        if rel_path.startswith(prefix) and len(prefix) > best_len:
            best = entry
            best_len = len(prefix)
    return best["knowledge_id"] if best else None

def load_state(state_file: Path) -> dict:
    if state_file.exists():
        return json.loads(state_file.read_text())
    return {}  # rel_path -> {"hash": ..., "kb": ..., "file_id": ...}

def save_state(state_file: Path, state: dict) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False))
    tmp.replace(state_file)  # atomic write on POSIX

def unwrap_list(data, keys=("items", "data", "results")) -> list:
    # OpenWebUI list endpoints return either a plain list (old versions),
    # a paginated dict {"items": [...], "total": N} (new versions), or null.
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


def list_kb_map(api_base: str, token: str) -> dict[str, str]:
    """Fetch all knowledge bases as {id: name}. Read-only, works in dry-run."""
    r = requests.get(
        f"{api_base.rstrip('/')}/api/v1/knowledge/",
        headers={"Authorization": f"Bearer {token}"},
        timeout=T_GET,
    )
    r.raise_for_status()
    return {kb["id"]: kb.get("name", "?") for kb in unwrap_list(r.json())}


def check_kbs(api_base: str, token: str, cfg: dict) -> int:
    """Fail fast on a typo in sync-config.yaml. Returns exit code."""
    kb_ids = {
        e["knowledge_id"]
        for e in cfg["mapping"]
        if e.get("knowledge_id") and e["knowledge_id"] != "null"
    }
    existing = list_kb_map(api_base, token)
    missing = kb_ids - existing.keys()
    if missing:
        print("\n--- FATAL: KBs from sync-config.yaml not found in OpenWebUI ---",
              file=sys.stderr)
        for kb in sorted(missing):
            print(f"MISSING: {kb}", file=sys.stderr)
        print("\nKnown KBs:",
              *(f"  {i}  ({n})" for i, n in sorted(existing.items())),
              sep="\n", file=sys.stderr)
        print("Fix the id in sync-config.yaml or create the KB.", file=sys.stderr)
        return 1
    print(f"KB check ok: {len(kb_ids)} KBs verified")
    return 0


class OpenWebUI:
    def __init__(self, api_base: str, token: str):
        self.base = api_base.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"}

    def upload_file(self, path: Path) -> str:
        with open(path, "rb") as f:
            r = requests.post(
                f"{self.base}/api/v1/files/",
                headers=self.headers,
                files={"file": (path.name, f)},
                timeout=T_UPLOAD,
            )
        r.raise_for_status()
        file_id = r.json()["id"]
        self._wait_processed(file_id)
        return file_id

    def _wait_processed(self, file_id: str, timeout: int = 600) -> None:
        # This OpenWebUI version processes uploads asynchronously: the file
        # stays in status "pending" until background extraction finishes.
        # Attaching too early => server sees empty content => HTTP 400.
        # Poll until extracted content is stored (file.data.content).
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            r = requests.get(
                f"{self.base}/api/v1/files/{file_id}",
                headers=self.headers,
                timeout=T_GET,
            )
            r.raise_for_status()
            data = r.json().get("data") or {}
            if data.get("content"):  # extraction finished, safe to attach
                return
            time.sleep(2)
        raise TimeoutError(f"file {file_id} still pending after {timeout}s")

    def attach(self, kb_id: str, file_id: str) -> None:
        r = requests.post(
            f"{self.base}/api/v1/knowledge/{kb_id}/file/add",
            headers=self.headers,
            json={"file_id": file_id},
            timeout=T_ATTACH,
        )
        r.raise_for_status()

    def detach(self, kb_id: str, file_id: str) -> None:
        r = requests.post(
            f"{self.base}/api/v1/knowledge/{kb_id}/file/remove",
            headers=self.headers,
            json={"file_id": file_id},
            timeout=T_DETACH,
        )
        r.raise_for_status()

    def file_exists(self, file_id: str) -> bool:
        # Read-only GET: detects cascade deletion of the file record
        # after a detach (this version's file/remove cascades).
        r = requests.get(
            f"{self.base}/api/v1/files/{file_id}",
            headers=self.headers,
            timeout=T_GET,
        )
        return r.status_code == 200


def collect_files(vault: Path, cfg: dict) -> list[Path]:
    excluded_dirs = set(cfg.get("exclude_dirs", []))
    excluded_ext = {"." + e.lstrip(".").lower() for e in cfg.get("exclude_ext", [])}
    include_hidden = set(cfg.get("include_hidden", []))
    files = []
    for p in sorted(vault.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(vault).parts
        # Skip hidden files/dirs (.git, .obsidian, .trash, .roo, .gitignore, ...)
        # unless the exact name is explicitly allowlisted via include_hidden.
        # The allowlist applies to ANY path component, so an allowlisted
        # hidden directory (e.g. if .clinerules ever becomes a folder) is
        # traversed too; its inner files still go through the exclude_dirs/
        # exclude_ext checks below.
        if any(part.startswith(".") and part not in include_hidden
               for part in rel_parts):
            continue
        if any(part in excluded_dirs for part in rel_parts):
            continue
        if p.suffix.lower() in excluded_ext:
            continue
        files.append(p)
    return files


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="preview only, no changes")
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--api-base", default=None, help="override api_base from config")
    ap.add_argument("--token", type=Path, default=DEFAULT_TOKEN)
    ap.add_argument("--vault", type=Path, default=None,
                    help="vault root dir (default: vault_path from config)")
    ap.add_argument("--state", type=Path, default=None,
                    help="state file (default: state_path from config, "
                         "then ~/.local/state/obsidian-sync/state.json)")
    args = ap.parse_args()

    cfg = yaml.safe_load(args.config.read_text())

    # State file: --state flag wins, then state_path from config,
    # then the conventional default. Not hardcoded: the state may
    # live anywhere (shared between sync/reconcile/seed scripts).
    state_file = (args.state
                  or (Path(cfg["state_path"]).expanduser()
                      if cfg.get("state_path") else None)
                  or DEFAULT_STATE)

    api_base = args.api_base or cfg["api_base"]
    token = args.token.read_text().strip()
    # Vault root: --vault flag wins, then vault_path from config.
    # Do NOT derive it from __file__: the scripts may live in a
    # standalone repo, not inside the vault.
    if args.vault:
        vault = args.vault.expanduser().resolve()
    elif cfg.get("vault_path"):
        vault = Path(cfg["vault_path"]).expanduser().resolve()
    else:
        print("ERROR: no vault root - pass --vault or set vault_path "
              "in the config", file=sys.stderr)
        return 1
    if not vault.is_dir():
        print(f"ERROR: vault dir not found: {vault}", file=sys.stderr)
        return 1

    # Fail fast on config typos (read-only, safe in dry-run)
    if (rc := check_kbs(api_base, token, cfg)) != 0:
        return rc

    owui = None if args.dry_run else OpenWebUI(api_base, token)
    state = load_state(state_file)
    new_state: dict = {}
    warnings: list[str] = []       # empty-file skips (informational)
    unmapped: list[str] = []       # fail-safe: files matching NO mapping prefix
    errors: list[str] = []
    moved_handled: set[str] = set()  # old rel_paths consumed by move detection
    stats = {"add": 0, "update": 0, "move": 0, "remove": 0, "unchanged": 0}

    # Paths currently on disk (computed once, reused below)
    current_rels = {str(p.relative_to(vault)) for p in collect_files(vault, cfg)}

    # Index old state by content hash: hash -> rel_path (first wins)
    seen_hashes: dict[str, str] = {}
    for rec_rel, rec in state.items():
        seen_hashes.setdefault(rec["hash"], rec_rel)

    for path in collect_files(vault, cfg):
        rel = str(path.relative_to(vault))
        kb = resolve_kb(rel, cfg["mapping"])
        digest = sha256_of(path)

        # Skip empty files: server rejects them (EMPTY_CONTENT, HTTP 400)
        if path.stat().st_size == 0:
            warnings.append(f"EMPTY FILE (skipped): {rel}")
            continue

        if kb is None:
            # Fail-safe: a file matching no prefix is a config/discipline error.
            # It is NOT synced and FAILS the run (exit code 1) so a new client's
            # files can never be silently dropped from RAG.
            unmapped.append(rel)
            continue
        if kb == "null":
            continue  # intentionally skipped via config

        prev = state.get(rel)

        if prev and prev["hash"] == digest and prev["kb"] == kb:
            new_state[rel] = prev
            stats["unchanged"] += 1
            continue

        # --- Move case 1: same rel_path, same content, different KB ---
        # (mapping changed in config, or the folder's KB was reassigned)
        if prev and prev["hash"] == digest and prev["kb"] != kb:
            if args.dry_run:
                stats["move"] += 1
                print(f"[dry-run] MOVE-KB: {rel} ({prev['kb']} -> {kb})")
                continue
            try:
                # Detach FIRST: in this version detach may cascade-delete the
                # file record - attaching before it would leave a dangling
                # knowledge_file row (observed 2026-11-23, tracking_prompt).
                try:
                    owui.detach(prev["kb"], prev["file_id"])
                except requests.HTTPError as e:
                    print(f"WARN: failed to detach {rel} from {prev['kb']}: {e}",
                          file=sys.stderr)
                if owui.file_exists(prev["file_id"]):
                    # Record survived the detach: reattach without re-upload.
                    owui.attach(kb, prev["file_id"])
                    kept = prev["file_id"]
                else:
                    # Cascade killed the record: honest full re-upload.
                    file_id = owui.upload_file(path)
                    owui.attach(kb, file_id)
                    kept = file_id
            except requests.RequestException as e:
                errors.append(f"{rel}: {e}")
                print(f"FAILED: {rel}: {e}", file=sys.stderr)
                continue
            new_state[rel] = {"hash": digest, "kb": kb, "file_id": kept}
            save_state(state_file, new_state)
            stats["move"] += 1
            print(f"MOVE-KB: {rel} ({prev['kb']} -> {kb})")
            continue

        # --- Move case 2: new rel_path whose content hash exists in state
        #     under a path that is gone from disk (file moved/renamed) ---
        old_rel = seen_hashes.get(digest)
        if (prev is None and old_rel and old_rel != rel
                and old_rel not in moved_handled
                and old_rel not in current_rels):
            old = state[old_rel]
            moved_handled.add(old_rel)
            if args.dry_run:
                stats["move"] += 1
                print(f"[dry-run] MOVE: {old_rel} -> {rel} ({kb})")
                continue
            try:
                # Detach FIRST (cascade trap, see case 1 comment).
                if old["kb"] != kb:
                    try:
                        owui.detach(old["kb"], old["file_id"])
                    except requests.HTTPError as e:
                        print(f"WARN: failed to detach {old_rel} "
                              f"from {old['kb']}: {e}", file=sys.stderr)
                if owui.file_exists(old["file_id"]):
                    if old["kb"] == kb:
                        # Same KB, renamed file: the binding is by file_id
                        # and already valid, nothing to change server-side.
                        kept = old["file_id"]
                    else:
                        owui.attach(kb, old["file_id"])
                        kept = old["file_id"]
                else:
                    # Cascade killed the record: honest full re-upload.
                    file_id = owui.upload_file(path)
                    owui.attach(kb, file_id)
                    kept = file_id
            except requests.RequestException as e:
                errors.append(f"{rel}: {e}")
                print(f"FAILED: {rel}: {e}", file=sys.stderr)
                continue
            new_state[rel] = {"hash": digest, "kb": kb, "file_id": kept}
            save_state(state_file, new_state)
            stats["move"] += 1
            print(f"MOVE: {old_rel} -> {rel} ({kb})")
            continue

        if args.dry_run:
            action = "UPDATE" if prev else "ADD"
            stats["update" if prev else "add"] += 1
            print(f"[dry-run] {action}: {rel} -> {kb}")
            continue

        # Upload + attach; on failure record and move on. The file is NOT
        # written to state, so the next run retries it (no duplicates).
        try:
            file_id = owui.upload_file(path)
            owui.attach(kb, file_id)
            if prev and prev.get("file_id") and prev["file_id"] != file_id:
                # Detach the stale revision; in this version the cascade also
                # removes its file record, which is exactly what we want
                # (no stale revisions left in the KB, cf. sys-prompt EXTRA).
                try:
                    owui.detach(prev["kb"], prev["file_id"])
                except requests.HTTPError as e:
                    status = (e.response.status_code
                              if e.response is not None else None)
                    if status == 400:
                        print(f"REMOVE-GONE (cascade): stale revision of {rel}",
                              file=sys.stderr)
                    else:
                        print(f"WARN: failed to detach old revision of {rel}: {e}",
                              file=sys.stderr)
        except requests.RequestException as e:
            errors.append(f"{rel}: {e}")
            print(f"FAILED: {rel}: {e}", file=sys.stderr)
            continue

        new_state[rel] = {"hash": digest, "kb": kb, "file_id": file_id}
        save_state(state_file, new_state)  # crash-safe: persist progress after every file
        stats["update" if prev else "add"] += 1
        print(f"{'UPDATE' if prev else 'ADD'}: {rel} -> {kb}")

    # Removals: present in state, absent on disk now (and not consumed by a move)
    for rel, rec in state.items():
        if rel in new_state or rel in current_rels or rel in moved_handled:
            continue
        if args.dry_run:
            print(f"[dry-run] REMOVE: {rel} (from {rec['kb']})")
            continue
        try:
            owui.detach(rec["kb"], rec["file_id"])
            print(f"REMOVE: {rel} (from {rec['kb']})")
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status == 400:
                # This version's file/remove cascades: 400 means the file
                # record is already gone server-side. Detach intent is
                # fulfilled. If a dangling knowledge_file row remains after
                # this, it is a REGRESSION (see README.md).
                print(f"REMOVE-GONE (cascade): {rel}", file=sys.stderr)
            else:
                # Keep the entry in state so the next run retries the detach.
                errors.append(f"{rel}: detach failed: {e}")
                print(f"FAILED: {rel}: detach failed: {e}", file=sys.stderr)
                continue
        new_state.pop(rel, None)
        stats["remove"] += 1

    if warnings:
        print("\n--- SKIPPED (empty files) ---", file=sys.stderr)
        for w in warnings:
            print(w, file=sys.stderr)

    if unmapped:
        print("\n--- FAIL-SAFE: UNMAPPED FILES (not synced!) ---", file=sys.stderr)
        for rel in unmapped:
            print(f"UNMAPPED: {rel}", file=sys.stderr)
        print(
            "\nFix: add a mapping prefix in sync-config.yaml "
            "or move the file into a mapped folder.",
            file=sys.stderr,
        )

    if not args.dry_run:
        save_state(state_file, new_state)

    print(
        f"\nDone. add={stats['add']} update={stats['update']} "
        f"move={stats['move']} remove={stats['remove']} "
        f"unchanged={stats['unchanged']} "
        f"unmapped={len(unmapped)} skipped={len(warnings)} failed={len(errors)}"
    )
    # Fail-safe: any unmapped file or sync failure makes the run fail loudly
    return 1 if (unmapped or errors) else 0


if __name__ == "__main__":
    sys.exit(main())
