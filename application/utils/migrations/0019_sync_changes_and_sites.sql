-- 0019 - the change log of each catalog sync (what it added, updated - with the fields that
-- changed -, removed or rejected) and the sites seen calling LIKYLY (the Origin of browser calls),
-- for the console's "Connexion au site" and each catalog's "Synchronisation" tab.
-- data_sources / data_source_sync_runs come from create_all, not from a migration: on a database
-- without them, nothing to do for the log (create_all makes it with them).
DO $$
BEGIN
    IF to_regclass('data_source_sync_runs') IS NOT NULL THEN
        CREATE TABLE IF NOT EXISTS data_source_sync_changes (
            id SERIAL PRIMARY KEY,
            run_id INTEGER NOT NULL REFERENCES data_source_sync_runs (id),
            data_source_id INTEGER NOT NULL REFERENCES data_sources (id),
            external_id VARCHAR NOT NULL,
            title VARCHAR,
            action VARCHAR(16) NOT NULL,
            fields JSONB,
            message VARCHAR,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS ix_data_source_sync_changes_run ON data_source_sync_changes (run_id);
        CREATE INDEX IF NOT EXISTS ix_data_source_sync_changes_source ON data_source_sync_changes (data_source_id, created_at);
    END IF;
    IF to_regclass('clients') IS NOT NULL THEN
        CREATE TABLE IF NOT EXISTS client_sites (
            client_id INTEGER NOT NULL REFERENCES clients (id),
            origin VARCHAR(255) NOT NULL,
            first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (client_id, origin)
        );
    END IF;
END $$;
