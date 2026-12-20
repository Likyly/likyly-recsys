-- 0022 - several secret keys per workspace (the console's API keys: up to 3 public and 3 secret,
-- each named, deleted on its own), and a name for the workspace's own two keys.
DO $$
BEGIN
    IF to_regclass('clients') IS NOT NULL THEN
        ALTER TABLE clients ADD COLUMN IF NOT EXISTS secret_key_name VARCHAR;
        ALTER TABLE clients ADD COLUMN IF NOT EXISTS public_key_name VARCHAR;
        CREATE TABLE IF NOT EXISTS secret_keys (
            id SERIAL PRIMARY KEY,
            client_id INTEGER NOT NULL REFERENCES clients (id),
            key_hash VARCHAR NOT NULL UNIQUE,
            key_hint VARCHAR,
            name VARCHAR NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            last_used_at TIMESTAMPTZ,
            revoked_at TIMESTAMPTZ
        );
        CREATE INDEX IF NOT EXISTS ix_secret_keys_client ON secret_keys (client_id);
    END IF;
END $$;
