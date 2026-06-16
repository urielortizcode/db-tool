# ucla-db-tool

Query the UCLA external PostgreSQL / Aurora RDS databases **without installing
any DB driver** (no ODBC, no psql, no Postgres) on your machine. The only
requirements are **Docker** and **Python 3** (standard library only).

Natural-language questions are turned into SQL by the bundled Claude Code skill
(`db-query`); a throwaway Docker container opens an SSH tunnel to the bastion,
runs the query against RDS, and a Markdown log of every run is saved to
`queries/`.

## How it works

```
You (plain English)
      │
      ▼
Claude skill "db-query"  ──►  generates SQL
      │
      ▼
src/query.py (host, stdlib only)
      │  builds image once, runs a --rm container, sends SQL+key via stdin
      ▼
Docker container (ephemeral)
      │  paramiko SSH tunnel ──► RDS ──► psycopg2 runs SQL
      ▼
JSON result ──► Markdown log in queries/   +   container auto-deleted
```

- **Container** = always deleted after each query (`--rm`). Truly temporary.
- **Image** = ~200 MB, kept by default for speed. Set `CLEANUP_IMAGE=true` in
  `.env` to delete it after every run (it will be rebuilt next time — slower,
  needs internet).

## Setup

1. Install/start **Docker Desktop**.
2. Copy the env template and fill in your values:
   ```powershell
   Copy-Item .env.example .env
   ```
   You need: DB user/password, SSH bastion host/user, the path to your private
   key, and the key passphrase.
3. Done — no `pip install` on the host.

## Usage

Via the Claude Code skill, just ask in plain language:
> "How many active users signed up in the last 7 days?"

Or run SQL directly:

```powershell
python src/query.py --db ctrl --request "active users last 7 days" `
  --sql "SELECT count(*) FROM users WHERE created_at > now() - interval '7 days'"
```

Multi-line SQL:

```powershell
python src/query.py --db ctrl --request "monthly revenue" --sql-file .\my_query.sql
```

`--db` selects which database; omit it to use `DEFAULT_DB` from `.env`.

## Multiple databases

Each database is a **profile** in `.env` — a group of `DB_<name>_*` keys that
all share the one SSH bastion login:

```ini
DB_ctrl_HOST=...rds.amazonaws.com
DB_ctrl_NAME=postgres
DB_ctrl_USER=...
DB_ctrl_PASSWORD=...

DB_reporting_HOST=other-host...
DB_reporting_NAME=reporting
...
```

List what's configured:

```powershell
python src/query.py --list-dbs
```

Every run writes `queries/<timestamp>-<slug>.md` with the request, the exact
SQL, the result table, row count, and timing.

## Files

| Path                         | Purpose                                            |
|------------------------------|----------------------------------------------------|
| `src/query.py`               | Host orchestrator (stdlib only).                   |
| `docker/Dockerfile`          | Builds the ephemeral query image.                  |
| `docker/runner.py`           | Runs inside the container: SSH tunnel + query.     |
| `.claude/skills/db-query/`   | Claude Code skill (natural language → SQL).        |
| `.env` / `.env.example`      | Credentials & connection settings (`.env` ignored).|
| `queries/`                   | Markdown logs of every executed query.             |

## Security notes

- `.env` and `queries/*.md` are gitignored (logs can contain real data).
- The host never stores a DB driver; the SSH key is read at run time and sent
  to the container over stdin (not mounted, not baked into any image).
- Default posture is read-only; write/DDL statements should be explicit and
  confirmed.
