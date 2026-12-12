-- The application role.
--
-- Row Level Security is skipped for a table's owner and for superusers, so the
-- API and worker must connect as a role that owns nothing. This script runs once,
-- on first initialisation of the data volume, before any migration.

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aether_app') THEN
        CREATE ROLE aether_app LOGIN PASSWORD 'aether_app' NOSUPERUSER NOBYPASSRLS NOCREATEDB;
    END IF;
END
$$;

GRANT CONNECT ON DATABASE aether TO aether_app;
GRANT USAGE ON SCHEMA public TO aether_app;

-- Applied to tables the migration creates later.
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO aether_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO aether_app;
