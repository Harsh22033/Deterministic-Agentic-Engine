#!/usr/bin/env bash
# Run from WSL. Only the explicit bootstrap stage uses sudo.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONPATH="$PWD"
export PATH="$HOME/.hermes/bin:$PATH"
py=.venv/bin/python
admin() { sudo -u postgres psql -X -v ON_ERROR_STOP=1 "$@"; }
bootstrap() {
    pg_isready -h 127.0.0.1 -p 5432
    admin -d postgres <<'SQL'
DO $$
BEGIN
    IF current_setting('listen_addresses') !~ '^(localhost|127[.]0[.]0[.]1|::1)(, *(localhost|127[.]0[.]0[.]1|::1))*$'
         OR current_setting('port') <> '5432' THEN
        RAISE EXCEPTION 'Check server port and loopback-only binding';
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname IN ('agent_user','industrial_migrator')
         AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolbypassrls OR rolreplication OR NOT rolcanlogin)) THEN
        RAISE EXCEPTION 'Existing role needs manual privilege review';
    END IF;
END $$;
SELECT 'CREATE ROLE agent_user LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE'
    WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname='agent_user') \gexec
SELECT 'CREATE ROLE industrial_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE'
    WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname='industrial_migrator') \gexec
SELECT 'CREATE DATABASE industrial_agent' WHERE NOT EXISTS
    (SELECT FROM pg_database WHERE datname='industrial_agent') \gexec
SELECT 'CREATE DATABASE industrial_agent_test' WHERE NOT EXISTS
    (SELECT FROM pg_database WHERE datname='industrial_agent_test') \gexec
SQL
    for role in agent_user industrial_migrator; do
        if [[ "$(admin -At -d postgres -c "SELECT rolpassword IS NULL FROM pg_authid WHERE rolname='$role'")" == t ]]; then
            admin -d postgres -c "SET password_encryption = 'scram-sha-256'" -c "\password $role"
        fi
    done
    for db in industrial_agent industrial_agent_test; do
        admin -d "$db" -c "GRANT CONNECT ON DATABASE $db TO industrial_migrator, agent_user" \
          -c 'CREATE SCHEMA IF NOT EXISTS industrial AUTHORIZATION industrial_migrator' \
          -c 'GRANT USAGE ON SCHEMA industrial TO agent_user'
    done
}
migrate() {
    "$py" -m alembic -x database="$1" upgrade head
}
case "${1:-help}" in
    bootstrap) bootstrap ;;
    credentials) "$py" scripts/phase2_credentials.py ;;
    migrate) migrate industrial_agent ;;
    seed) "$py" -m industrial.seed industrial_agent ;;
    verify) "$py" -m industrial.verify ;;
    test)
        migrate industrial_agent_test
        "$py" -m industrial.seed industrial_agent_test
        IAE_PG_TEST=1 "$py" -m pytest -q -s tests/test_phase2*.py tests/test_po_acceptance.py
        ;;
    pg-offline) "$py" scripts/phase2_pg_offline.py ;;
    offline) IAE_PG_TEST=0 "$py" -m pytest -q tests/test_phase2*.py ;;
    serve) "$py" -m uvicorn industrial.api:app --host 127.0.0.1 --port 8000 --no-access-log ;;
    *) echo "Usage: bash scripts/phase2.sh bootstrap|credentials|migrate|seed|verify|test|offline|pg-offline|serve"; exit 2 ;;
esac
