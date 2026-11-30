#!/bin/sh
set -eu
: "${UTOPIA_STORAGE_DB_PASSWORD:?Set UTOPIA_STORAGE_DB_PASSWORD}"
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" -v utopia_password="$UTOPIA_STORAGE_DB_PASSWORD" <<'SQL'
SELECT format('CREATE ROLE utopia_storage_api LOGIN PASSWORD %L', :'utopia_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'utopia_storage_api') \gexec
SQL
