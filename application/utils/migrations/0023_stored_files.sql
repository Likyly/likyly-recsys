-- 0023 - the files every server of the API needs (shared_files.py): the models in production and
-- the CSV files uploaded for a data source. Also in db.py (create_all): a no-op on a new database.
DO $$
BEGIN
    IF to_regclass('clients') IS NOT NULL THEN
        CREATE TABLE IF NOT EXISTS stored_files (
            kind VARCHAR(20) NOT NULL,
            ref_id INTEGER NOT NULL,
            client_id INTEGER NOT NULL REFERENCES clients (id),
            digest VARCHAR(64) NOT NULL,
            content BYTEA NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (kind, ref_id)
        );
        CREATE INDEX IF NOT EXISTS ix_stored_files_client ON stored_files (client_id);
    END IF;
END $$;
