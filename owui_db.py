#!/usr/bin/env python3
"""Read-only access to the OpenWebUI SQLite database, local or over SSH.

This OpenWebUI version does not expose KB-file bindings via the REST API
(`files: null` on knowledge endpoints), so the toolkit's diagnostic
scripts read webui.db directly. Read-only ALWAYS: the connection is
opened with `file:...?mode=ro`, so SQLite itself refuses any write.

A database location ("db spec") is one of:

  - a local filesystem path:   /some/path/openwebui/webui.db
  - an SSH URI:                ssh://[user@]host/ABSOLUTE/path/webui.db

An ssh:// spec runs a tiny read-only Python reader on the remote host
via `ssh <host> python3 -` (the host needs python3; the sqlite3 CLI is
NOT required). The query executes on the remote host -- the database never
travels over the wire, only the resulting rows come back as JSON.
The remote path must be absolute (no ~): the reader passes it into a
file: URI, which does not expand tilde.

The SSH call uses BatchMode + ConnectTimeout so an unreachable host fails
fast instead of hanging on a password prompt.
"""

import json
import shlex
import sqlite3
import subprocess
from pathlib import Path
from urllib.parse import urlparse

SSH_TIMEOUT = 120  # seconds; diagnostics are small SELECTs

# Executed remotely as: python3 - <db_path> <sql>  (script body on stdin).
# mode=ro makes any write attempt fail at the SQLite level.
_READER = """\
import json, sqlite3, sys
con = sqlite3.connect("file:%s?mode=ro" % sys.argv[1], uri=True)
con.row_factory = sqlite3.Row
try:
    rows = [dict(r) for r in con.execute(sys.argv[2]).fetchall()]
finally:
    con.close()
sys.stdout.write(json.dumps(rows))
"""


class DbSpecError(ValueError):
    pass


def parse_db_spec(spec: str) -> tuple[str, str | None]:
    """Return (path, ssh_target); ssh_target is None for local specs."""
    if spec.startswith("ssh://"):
        u = urlparse(spec)
        if not u.hostname or not u.path or not u.path.startswith("/"):
            raise DbSpecError(
                f"bad ssh db spec {spec!r}: expected "
                "ssh://[user@]host/ABSOLUTE/path/webui.db"
            )
        target = f"{u.username}@{u.hostname}" if u.username else u.hostname
        return u.path, target
    return str(Path(spec).expanduser()), None


def query_rows(spec: str, sql: str) -> list[dict]:
    """Run one SELECT against the db spec, return rows as dicts."""
    if not sql.lstrip().lower().startswith("select"):
        raise DbSpecError("refusing non-SELECT statement (read-only module)")
    path, target = parse_db_spec(spec)
    if target is None:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql).fetchall()]
        finally:
            con.close()
    # sshd joins command args and re-parses them through the user's remote
    # shell, so path and SQL must be quoted here, not just passed as argv.
    remote_cmd = f"python3 - {shlex.quote(path)} {shlex.quote(sql)}"
    proc = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
         target, remote_cmd],
        input=_READER, capture_output=True, text=True, timeout=SSH_TIMEOUT,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"remote db read failed on {target}: {proc.stderr.strip()[:500]}"
        )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"garbage from remote reader on {target}: {e}") from e
