#!/bin/sh
# Runs once, when the Postgres volume is created for the first time.
# Applies the base schema, every migration in order, the dashboard views,
# and the read-only role used by the SQL agent.
set -e

run_sql() {
    echo "[initdb] applying $1"
    psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -f "$1"
}

run_sql /db/init.sql

for f in /db/migrations/0*.sql; do
    case "$f" in
        */008_readonly_role.sql) ;;  # needs a password variable, handled below
        *) run_sql "$f" ;;
    esac
done

run_sql /db/views.sql

if [ -n "$DB_READONLY_PASSWORD" ]; then
    echo "[initdb] creating read-only role ${DB_READONLY_USER:-expense_reader}"
    psql -v ON_ERROR_STOP=1 \
         -v ro_user="${DB_READONLY_USER:-expense_reader}" \
         -v ro_password="$DB_READONLY_PASSWORD" \
         --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
         -f /db/migrations/008_readonly_role.sql
else
    echo "[initdb] DB_READONLY_PASSWORD not set, skipping read-only role"
fi
