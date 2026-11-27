# owui-obsidian-sync

Sync an Obsidian vault (or any folder tree of markdown files) into
[OpenWebUI](https://github.com/open-webui/open-webui) knowledge bases
via the REST API.

**Status: working prototype.** Built and battle-tested on one machine
against one OpenWebUI version 0.13.3 (installed via `uv tool`).
Behaviors documented below (async file processing, cascade detach) are
version-specific — verify them on your build before relying on this
toolkit. No test suite, no CI, no compatibility matrix yet.

## Why

OpenWebUI has no built-in folder→KB sync (as of late 2026). Existing
community tools re-upload files on hash mismatch and have no move
detection. This toolkit was built to survive real incidents: client
timeouts on CPU-bound embedding, async processing races, and a cascade
detach bug that silently corrupts KB state.

## What it does

- `obsidian-sync.py` — main sync: SHA256 diff, add/update/remove/**move**
  (moved files reuse the uploaded `file_id` — no re-upload), crash-safe
  state after every file, fail-fast KB check at startup, fail-safe exit
  code on unmapped files.
- `owui-clean.py` — sweep orphan file records (uploads attached to
  neither a KB nor a chat). Dry-run by default.
- `owui-reconcile.py` — seed local state from server-side truth (use
  after a client timeout: the server often finished indexing in the
  background while the client had already given up).
- `owui-orphan-vectors-clean.py` — sweep orphaned vectors in the Chroma
  store left behind by deleted file records. Dry-run by default,
  `--apply` to delete, automatic backup before deletion.
- `state-seed.py` — seed a single state entry by hand.

## Install

Requirements: Python 3.11+, `requests`, `pyyaml`.
An API token: OpenWebUI → Settings → Account → API keys.

    git clone https://github.com/<you>/owui-obsidian-sync
    cd owui-obsidian-sync
    cp sync-config.example.yaml sync-config.yaml   # fill in your KB ids
    pip install requests pyyaml

## Usage

    python3 obsidian-sync.py --dry-run     # preview + KB check (read-only)
    python3 obsidian-sync.py               # sync

    # After a client timeout (server kept indexing in background):
    python3 owui-reconcile.py --vault ~/path/to/vault

All scripts accept path overrides — see --help.

Workflow: edit files in the vault, commit, run the sync when you want
the changes to appear in RAG. Sync is manual by design.

## Remote setup (webui on another host)

Typical layout: the vault lives on one host, OpenWebUI runs on
another host reachable over the network. Point `api_base` in
`sync-config.yaml` at the OpenWebUI HTTP endpoint.

The main sync talks only to the REST API, so plain network access to
the OpenWebUI port is all it needs. The DB-reading scripts
(`owui-reconcile.py`, `owui-clean.py`) take
`db_path` from `sync-config.yaml`, and support two forms:

    db_path: ssh://user@webui-host/some/path/openwebui/webui.db

With the `ssh://` form the SELECT runs on the server itself — strictly
read-only (see `owui_db.py`), needs SSH access and python3 on the host,
and the database never leaves it. If the live webui.db is on another host,
ALWAYS use the ssh form: pointing `db_path` at a stale local copy of
the database would silently seed the state file with file ids that do
not exist on the server.

`owui-orphan-vectors-clean.py` must run on the OpenWebUI host itself
(it needs the open-webui venv python with chromadb and the local
vector_db directory): clone this repo on the host for it.

Exit codes: `0` = clean, `1` = failed files, unmapped files, or bad KB
config — safe to use from scripts/timers.

## Known OpenWebUI behaviors this toolkit handles

These were established empirically on one build (Nov 2026). Your
version may differ — treat surprises as research questions.

1. **Async file processing.** Upload returns 200 while the file is
   still `pending`; attaching too early yields `EMPTY_CONTENT` 400.
   The sync polls until extraction is done (`_wait_processed`).
2. **Client timeout ≠ server failure.** The server keeps embedding in
   the background after the client timed out — and it has usually
   already attached the file by then. Retrying the attach re-uploads
   the file and leaves a DUPLICATE in the KB. Do NOT retry — run
   `owui-reconcile.py` once the server goes idle, then sync.
3. **Cascade detach (nasty).** `POST /knowledge/{id}/file/remove`
   deletes the whole file record, not just the link. A move done as
   "attach new → detach old" can kill the record and leave a dangling
   `knowledge_file` row. The sync therefore detaches FIRST, verifies
   the record via `GET /api/v1/files/{id}`, then reattaches — or falls
   back to a full re-upload if the cascade killed it. A 400 on a
   removal detach means "already gone" (handled as REMOVE-GONE).
4. **Orphan vectors.** Deleting a file record does not remove its
   vectors from KB collections in Chroma. If a KB answers with content
   of a file that no longer exists — run the vectors cleanup script
   (it must use the OpenWebUI venv python, where `chromadb` lives).
5. **The API does not return KB file bindings** (`files: null`), and
   list endpoints return paginated `{"items": [...]}`. For server-side
   truth, read `webui.db` in read-only mode — never parse REST for it.
6. **Empty files** (0 bytes) are rejected by the server — the sync
   skips them informatively.

## Safety notes

- All diagnostics open `webui.db` in `mode=ro`. The toolkit never
  writes to the main database; direct writes are emergency measures.
- State file (configurable, default `~/.local/state/obsidian-sync/state.json`) is written
  atomically after every file — an interrupted run never duplicates.
- `sync-config.yaml` is gitignored: it contains your private KB ids.

## License

MIT — see [LICENSE](LICENSE).
