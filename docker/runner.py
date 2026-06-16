"""
Runs INSIDE the throwaway Docker container.

Protocol:
  - stdin  : JSON {"sql": "...", "ssh_key": "<private key text or null>"}
  - env    : DB_* and SSH_* settings (see .env.example)
  - stdout : JSON {"ok": bool, "columns": [...], "rows": [[...]],
                   "rowcount": int, "duration_ms": int, "error": str|null}

Nothing here touches the host. The host never needs a DB driver.
"""
import io
import json
import os
import sys
import time


def log(msg):
    # Diagnostics go to stderr so stdout stays clean JSON.
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Read-only enforcement (defense in depth, layer 1: statement guard).
# The connection is ALSO opened read-only at the server (layer 2) so writes
# hidden inside functions/CTEs are refused by Postgres regardless of this.
# ---------------------------------------------------------------------------
import re

_ALLOWED_STARTS = {"select", "with", "explain", "show", "table", "values"}
# Data/structure-mutating keywords rejected anywhere in the statement.
_FORBIDDEN = [
    "insert", "update", "delete", "merge", "truncate", "drop", "create",
    "alter", "grant", "revoke", "copy", "into", "refresh", "reindex",
    "vacuum", "cluster", "lock", "comment", "import", "prepare",
]


def _strip_sql(sql):
    """Remove comments and string/identifier literals so keyword scanning
    only sees actual SQL tokens (avoids false hits inside strings)."""
    s = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)      # /* block */
    s = re.sub(r"--[^\n]*", " ", s)                       # -- line
    s = re.sub(r"'(?:''|[^'])*'", " '' ", s)             # 'string'
    s = re.sub(r'"(?:""|[^"])*"', ' "" ', s)             # "identifier"
    s = re.sub(r"\$([A-Za-z_]*)\$.*?\$\1\$", " $$ ", s, flags=re.S)  # $$ body $$
    return s


def assert_read_only(sql):
    core = _strip_sql(sql).strip().rstrip(";").strip()
    if not core:
        raise PermissionError("Empty query.")
    if ";" in core:
        raise PermissionError(
            "Multiple statements are not allowed. This tool runs a single read-only query."
        )
    first = re.match(r"[a-zA-Z]+", core)
    if not first or first.group(0).lower() not in _ALLOWED_STARTS:
        raise PermissionError(
            "Read-only mode: query must start with "
            + ", ".join(sorted(_ALLOWED_STARTS)).upper()
            + ". Writes (INSERT/UPDATE/DELETE/DDL) are not permitted."
        )
    lowered = core.lower()
    for kw in _FORBIDDEN:
        if re.search(r"\b" + re.escape(kw) + r"\b", lowered):
            raise PermissionError(
                f"Read-only mode: the keyword '{kw.upper()}' is not allowed. "
                "This tool can only read data; ask your operator to run writes."
            )


def load_pkey(key_text, passphrase):
    """Try the common key types until one parses."""
    import paramiko

    passphrase = passphrase or None
    errors = []
    for key_cls in (
        paramiko.Ed25519Key,
        paramiko.RSAKey,
        paramiko.ECDSAKey,
        paramiko.DSSKey,
    ):
        try:
            return key_cls.from_private_key(io.StringIO(key_text), password=passphrase)
        except Exception as exc:  # wrong type or wrong passphrase
            errors.append(f"{key_cls.__name__}: {exc}")
    raise ValueError("Could not load SSH private key.\n" + "\n".join(errors))


def run():
    payload = json.load(sys.stdin)
    sql = payload["sql"]
    ssh_key_text = payload.get("ssh_key")

    # Reject writes before doing any network work.
    assert_read_only(sql)

    db_host = os.environ["DB_HOST"]
    db_port = int(os.environ.get("DB_PORT", "5432"))
    db_name = os.environ["DB_NAME"]
    db_user = os.environ["DB_USER"]
    db_password = os.environ.get("DB_PASSWORD", "")
    timeout = int(os.environ.get("QUERY_TIMEOUT", "60"))

    ssh_enabled = os.environ.get("SSH_ENABLED", "true").lower() == "true"

    tunnel = None
    connect_host, connect_port = db_host, db_port

    try:
        if ssh_enabled:
            from sshtunnel import SSHTunnelForwarder

            ssh_password = os.environ.get("SSH_PASSWORD") or None

            kwargs = dict(
                ssh_username=os.environ["SSH_USER"],
                remote_bind_address=(db_host, db_port),
                # Don't let paramiko probe agent/keys — that stalls when the
                # bastion only accepts the auth method we explicitly provide.
                allow_agent=False,
            )

            if ssh_password:
                # Password auth (the devbastion login method).
                kwargs["ssh_password"] = ssh_password
                log("Opening SSH tunnel (password auth)...")
            elif ssh_key_text:
                # Key auth.
                kwargs["ssh_pkey"] = load_pkey(ssh_key_text, os.environ.get("SSH_KEY_PASSPHRASE"))
                log("Opening SSH tunnel (key auth)...")
            else:
                raise ValueError("SSH_ENABLED is true but neither SSH_PASSWORD nor an SSH key was provided.")

            tunnel = SSHTunnelForwarder(
                (os.environ["SSH_HOST"], int(os.environ.get("SSH_PORT", "22"))),
                **kwargs,
            )
            tunnel.start()
            connect_host, connect_port = "127.0.0.1", tunnel.local_bind_port
            log(f"Tunnel up on 127.0.0.1:{connect_port}")

        import psycopg2

        log("Connecting to database...")
        conn = psycopg2.connect(
            host=connect_host,
            port=connect_port,
            dbname=db_name,
            user=db_user,
            password=db_password,
            connect_timeout=15,
            # Layer 2: the server itself refuses any write in this session.
            options=(
                f"-c statement_timeout={timeout * 1000} "
                "-c default_transaction_read_only=on"
            ),
        )
        conn.autocommit = False  # run inside a (read-only) transaction
        cur = conn.cursor()

        start = time.time()
        cur.execute(sql)
        duration_ms = int((time.time() - start) * 1000)

        if cur.description:  # SELECT-style result
            columns = [d[0] for d in cur.description]
            rows = [list(r) for r in cur.fetchall()]
        else:  # INSERT/UPDATE/DDL — no rows
            columns = []
            rows = []

        result = {
            "ok": True,
            "columns": columns,
            "rows": rows,
            "rowcount": cur.rowcount,
            "duration_ms": duration_ms,
            "error": None,
        }
        cur.close()
        conn.rollback()  # nothing to commit; end the read-only transaction
        conn.close()
    except Exception as exc:
        result = {
            "ok": False,
            "columns": [],
            "rows": [],
            "rowcount": 0,
            "duration_ms": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }
    finally:
        if tunnel is not None:
            tunnel.stop()

    # default=str so dates/Decimals/UUIDs serialize cleanly.
    sys.stdout.write(json.dumps(result, default=str))
    sys.stdout.flush()


if __name__ == "__main__":
    run()
