"""
ucla-db-tool — host-side orchestrator.

Runs on YOUR machine using only the Python standard library + Docker.
It builds (once) a throwaway image, runs a `--rm` container that opens an
SSH tunnel and executes the SQL, then writes a Markdown log of the run.

Usage:
    python src/query.py --request "active users last 7 days" --sql "SELECT ..."
    python src/query.py --sql-file path/to/query.sql --request "..."

Exit code is non-zero if the query fails, so callers can detect errors.
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IMAGE_TAG = "ucla-db-tool:latest"
DOCKER_DIR = ROOT / "docker"
QUERIES_DIR = ROOT / "queries"

# Shared (non-DB) env vars forwarded into the container. The chosen DB profile
# is resolved separately and forwarded as DB_HOST/DB_PORT/... The SSH key is
# sent via stdin, never as an env var.
SHARED_ENV = [
    "SSH_ENABLED", "SSH_HOST", "SSH_PORT", "SSH_USER",
    "SSH_PASSWORD", "SSH_KEY_PASSPHRASE",
    "QUERY_TIMEOUT",
]
DB_FIELDS = ["HOST", "PORT", "NAME", "USER", "PASSWORD"]
PROFILE_RE = re.compile(r"^DB_(?P<name>.+)_(?P<field>HOST|PORT|NAME|USER|PASSWORD)$")


def fail(msg):
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)


def load_env():
    """Minimal .env parser — no third-party dependency needed."""
    env_path = ROOT / ".env"
    if not env_path.exists():
        fail(f"No .env file found at {env_path}. Copy .env.example to .env and fill it in.")
    env = {}
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


_ALLOWED_STARTS = {"select", "with", "explain", "show", "table", "values"}
_FORBIDDEN = [
    "insert", "update", "delete", "merge", "truncate", "drop", "create",
    "alter", "grant", "revoke", "copy", "into", "refresh", "reindex",
    "vacuum", "cluster", "lock", "comment", "import", "prepare",
]


def assert_read_only(sql):
    """Fast host-side mirror of the container's read-only guard. The container
    re-checks and also runs in a read-only DB transaction, so this is just for
    quick feedback before spinning up Docker."""
    s = re.sub(r"/\*.*?\*/", " ", sql, flags=re.S)
    s = re.sub(r"--[^\n]*", " ", s)
    s = re.sub(r"'(?:''|[^'])*'", " '' ", s)
    s = re.sub(r'"(?:""|[^"])*"', ' "" ', s)
    core = s.strip().rstrip(";").strip()
    if not core:
        fail("Empty query.")
    if ";" in core:
        fail("Multiple statements are not allowed - this tool runs a single read-only query.")
    first = re.match(r"[a-zA-Z]+", core)
    if not first or first.group(0).lower() not in _ALLOWED_STARTS:
        fail("Read-only mode: query must start with " + ", ".join(sorted(_ALLOWED_STARTS)).upper()
             + ". Writes (INSERT/UPDATE/DELETE/DDL) are not permitted.")
    lowered = core.lower()
    for kw in _FORBIDDEN:
        if re.search(r"\b" + re.escape(kw) + r"\b", lowered):
            fail(f"Read-only mode: keyword '{kw.upper()}' is not allowed. "
                 "This tool can only read data.")


def list_profiles(env):
    """Return {profile_name: {FIELD: value}} parsed from DB_<name>_<FIELD> keys."""
    profiles = {}
    for key, value in env.items():
        m = PROFILE_RE.match(key)
        if m:
            profiles.setdefault(m.group("name"), {})[m.group("field")] = value
    return profiles


def resolve_profile(env, name):
    profiles = list_profiles(env)
    if not profiles:
        fail("No database profiles found in .env (expected DB_<name>_HOST etc).")
    if name not in profiles:
        available = ", ".join(sorted(profiles)) or "(none)"
        fail(f"Unknown --db profile '{name}'. Available: {available}")
    fields = profiles[name]
    missing = [f for f in ("HOST", "NAME", "USER") if not fields.get(f)]
    if missing:
        fail(f"Profile '{name}' is missing required field(s): {', '.join('DB_%s_%s' % (name, m) for m in missing)}")
    return {
        "DB_HOST": fields.get("HOST", ""),
        "DB_PORT": fields.get("PORT", "5432"),
        "DB_NAME": fields.get("NAME", ""),
        "DB_USER": fields.get("USER", ""),
        "DB_PASSWORD": fields.get("PASSWORD", ""),
    }


def docker_available():
    try:
        subprocess.run(["docker", "info"], capture_output=True, check=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def image_exists():
    out = subprocess.run(
        ["docker", "images", "-q", IMAGE_TAG], capture_output=True, text=True
    )
    return bool(out.stdout.strip())


def build_image():
    print("Building Docker image (first run only, ~1 min)...", file=sys.stderr)
    proc = subprocess.run(
        ["docker", "build", "-t", IMAGE_TAG, str(DOCKER_DIR)],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        fail(f"Docker build failed:\n{proc.stderr}")


def read_ssh_key(env):
    if env.get("SSH_ENABLED", "true").lower() != "true":
        return None
    key_path = env.get("SSH_KEY_PATH", "").strip()
    if not key_path:
        # Password auth is fine without a key.
        if env.get("SSH_PASSWORD", "").strip():
            return None
        fail("SSH_ENABLED is true but neither SSH_KEY_PATH nor SSH_PASSWORD is set in .env.")
    p = Path(os.path.expandvars(os.path.expanduser(key_path)))
    if not p.exists():
        fail(f"SSH key not found: {p}")
    return p.read_text(encoding="utf-8")


def run_container(env, db_env, sql, ssh_key):
    cmd = ["docker", "run", "--rm", "-i"]
    forwarded = {**{k: env[k] for k in SHARED_ENV if env.get(k, "") != ""}, **db_env}
    for name, value in forwarded.items():
        if value != "":
            cmd += ["-e", f"{name}={value}"]
    cmd.append(IMAGE_TAG)

    payload = json.dumps({"sql": sql, "ssh_key": ssh_key})
    proc = subprocess.run(cmd, input=payload, capture_output=True, text=True)

    if proc.returncode != 0 and not proc.stdout.strip():
        fail(f"Container failed:\n{proc.stderr}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        fail(f"Could not parse container output.\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")


def cleanup_image(env):
    if env.get("CLEANUP_IMAGE", "false").lower() == "true":
        subprocess.run(["docker", "rmi", "-f", IMAGE_TAG], capture_output=True)
        print("Removed Docker image (CLEANUP_IMAGE=true).", file=sys.stderr)


def md_table(columns, rows, max_rows=200):
    if not columns:
        return "_No result set (non-SELECT statement)._"
    out = ["| " + " | ".join(str(c) for c in columns) + " |",
           "| " + " | ".join("---" for _ in columns) + " |"]
    for r in rows[:max_rows]:
        cells = ["" if v is None else str(v).replace("|", "\\|").replace("\n", " ") for v in r]
        out.append("| " + " | ".join(cells) + " |")
    if len(rows) > max_rows:
        out.append(f"\n_…{len(rows) - max_rows} more rows truncated in this log._")
    return "\n".join(out)


def write_log(request, sql, result, profile, db_env):
    QUERIES_DIR.mkdir(exist_ok=True)
    now = dt.datetime.now()
    slug = re.sub(r"[^a-z0-9]+", "-", (request or "query").lower()).strip("-")[:40] or "query"
    path = QUERIES_DIR / f"{now:%Y%m%d-%H%M%S}-{profile}-{slug}.md"

    status = "✅ success" if result["ok"] else "❌ failed"
    body = [
        f"# Query log — {now:%Y-%m-%d %H:%M:%S}",
        "",
        f"**Status:** {status}",
        f"**Database:** `{profile}` ({db_env['DB_NAME']} @ {db_env['DB_HOST']})",
        f"**Request:** {request or '_(none)_'}",
        f"**Rows:** {result['rowcount']}  •  **Duration:** {result['duration_ms']} ms",
        "",
        "## SQL executed",
        "```sql",
        sql.strip(),
        "```",
        "",
        "## Result",
    ]
    if result["ok"]:
        body.append(md_table(result["columns"], result["rows"]))
    else:
        body += ["```", result["error"], "```"]
    body.append("")
    path.write_text("\n".join(body), encoding="utf-8")
    return path


def main():
    ap = argparse.ArgumentParser(description="Query external DBs via a throwaway Docker container.")
    ap.add_argument("--sql", help="SQL to execute.")
    ap.add_argument("--sql-file", help="Path to a .sql file to execute.")
    ap.add_argument("--db", help="Database profile to use (default: DEFAULT_DB from .env).")
    ap.add_argument("--list-dbs", action="store_true", help="List configured database profiles and exit.")
    ap.add_argument("--request", default="", help="The human-language request (recorded in the log).")
    args = ap.parse_args()

    env = load_env()

    if args.list_dbs:
        profiles = list_profiles(env)
        default = env.get("DEFAULT_DB", "")
        if not profiles:
            print("No database profiles configured in .env.")
        for name in sorted(profiles):
            mark = "  (default)" if name == default else ""
            host = profiles[name].get("HOST", "?")
            print(f"- {name}{mark}: {profiles[name].get('NAME', '?')} @ {host}")
        return

    if args.sql_file:
        sql = Path(args.sql_file).read_text(encoding="utf-8")
    elif args.sql:
        sql = args.sql
    else:
        fail("Provide --sql or --sql-file.")

    assert_read_only(sql)

    profile = args.db or env.get("DEFAULT_DB", "")
    if not profile:
        fail("No database selected. Pass --db <name> or set DEFAULT_DB in .env.")
    db_env = resolve_profile(env, profile)

    if not docker_available():
        fail("Docker is not running. Start Docker Desktop and try again.")

    ssh_key = read_ssh_key(env)

    if not image_exists():
        build_image()

    result = run_container(env, db_env, sql, ssh_key)
    log_path = write_log(args.request, sql, result, profile, db_env)
    cleanup_image(env)

    # Human-readable summary to stdout for Claude / the user.
    if result["ok"]:
        print(f"OK — {result['rowcount']} row(s) in {result['duration_ms']} ms. Log: {log_path}")
        if result["columns"]:
            print(md_table(result["columns"], result["rows"], max_rows=50))
    else:
        print(f"FAILED: {result['error']}\nLog: {log_path}")
        sys.exit(1)


if __name__ == "__main__":
    main()
