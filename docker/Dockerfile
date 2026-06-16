# Tiny image that holds the DB driver + SSH tunneling libs.
# Built once on the host, run as a throwaway container per query.
FROM python:3.12-slim

# psycopg2-binary needs no system libs; paramiko/sshtunnel are pure-python wheels.
RUN pip install --no-cache-dir \
        "psycopg2-binary==2.9.9" \
        "paramiko==3.5.0" \
        "sshtunnel==0.4.0"

COPY runner.py /runner.py

# The container reads a JSON payload (sql + ssh key) from stdin and prints
# a JSON result to stdout. Everything else comes from -e env vars.
ENTRYPOINT ["python", "/runner.py"]
