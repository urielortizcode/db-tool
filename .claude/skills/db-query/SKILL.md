---
name: db-query
description: Query the UCLA external PostgreSQL/Aurora databases using natural language. Use whenever the user asks a question about data in the DB (e.g. "how many active users", "show last 10 orders"), wants to run SQL against the remote DB, or mentions the RDS/bastion connection. Translates the request to SQL, runs it through a throwaway Docker container (no local DB driver needed), and saves a Markdown log.
---

# db-query

Answer data questions against the remote UCLA databases. You translate the
user's natural language into SQL; the Python tool runs it inside a disposable
Docker container (SSH tunnel → RDS) and logs every run to `queries/`.

## How to run a query

From the project root:

```bash
python src/query.py --db <profile> --request "<the user's request in plain words>" --sql "<your SQL>"
```

`--db` selects which database to hit. Omit it to use `DEFAULT_DB` from `.env`.
For multi-line or complex SQL, write it to a temp `.sql` file and use
`--sql-file <path>` instead of `--sql`.

## Choosing the database

There are multiple configured databases (profiles). If the user's request
doesn't make the target obvious, list them and ask which one — or pick the
default:

```bash
python src/query.py --list-dbs
```

The tool prints a summary + result table to stdout and writes a full
Markdown log to `queries/<timestamp>-<slug>.md`. Show the user the results and
mention the log file.

## Workflow

1. **Discover schema when unsure.** Don't guess table/column names. Run
   introspection first:
   ```bash
   python src/query.py --db <profile> --request "list tables" --sql "SELECT table_schema, table_name FROM information_schema.tables WHERE table_schema NOT IN ('pg_catalog','information_schema') ORDER BY 1,2"
   ```
   And for columns of a table:
   ```bash
   python src/query.py --db <profile> --request "columns of <t>" --sql "SELECT column_name, data_type FROM information_schema.columns WHERE table_name='<t>' ORDER BY ordinal_position"
   ```
2. **Write the SQL**, always passing a clear `--request` describing what the
   user asked (it's recorded in the log).
3. **Add `LIMIT`** (e.g. `LIMIT 100`) to exploratory SELECTs unless the user
   asks for a full count/export.
4. **Run it**, then summarize the results for the user.

## Read-only — hard rule

This tool **can only read**. The runner rejects anything that isn't a single
`SELECT`/`WITH`/`EXPLAIN`/`SHOW`/`TABLE`/`VALUES`, and connects in a read-only
DB transaction. `INSERT`/`UPDATE`/`DELETE`/`CREATE`/`ALTER`/`DROP`/`TRUNCATE`
and friends will fail — do not try to run them, and don't attempt workarounds.

If the user asks to change data:
- **Do not run it.** Instead, *write out the SQL for them as a suggestion* in
  the chat (in a ```sql block) and explain what it does, so they can run it
  themselves through an authorized tool.
- Make clear the suggestion was not executed.

## Other rules

- Never invent column or table names — introspect if uncertain.
- Credentials live in `.env` (gitignored); never print them or put real
  secret values into the SQL or logs.

## Prerequisites

- Docker Desktop running.
- `.env` filled in (copy from `.env.example`): DB creds + SSH bastion + key path.
- The container and (optionally) image are cleaned up automatically; the host
  never installs a database driver.
