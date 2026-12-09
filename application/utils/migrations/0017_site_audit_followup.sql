-- The audit's back-office and its follow-up email (application/api/audit_followup.py).
-- run_by_email / run_by_admin: the account signed in on likyly.com when the audit ran (none for a
-- visitor). followup_*: the one email sent 48 hours after a full report was asked for - its outcome
-- (sent, skipped because the address already has a catalog on LIKYLY, failed), when, and why it failed.
-- site_audits comes from create_all, not from a migration: on a database without it, nothing to do
-- (create_all makes it with these columns).
DO $$
BEGIN
    IF to_regclass('site_audits') IS NOT NULL THEN
        ALTER TABLE site_audits ADD COLUMN IF NOT EXISTS run_by_email VARCHAR;
        ALTER TABLE site_audits ADD COLUMN IF NOT EXISTS run_by_admin BOOLEAN NOT NULL DEFAULT FALSE;
        ALTER TABLE site_audits ADD COLUMN IF NOT EXISTS followup_status VARCHAR;
        ALTER TABLE site_audits ADD COLUMN IF NOT EXISTS followup_at TIMESTAMPTZ;
        ALTER TABLE site_audits ADD COLUMN IF NOT EXISTS followup_error VARCHAR;
        CREATE INDEX IF NOT EXISTS ix_site_audits_created ON site_audits (created_at);
        CREATE INDEX IF NOT EXISTS ix_site_audits_followup_due ON site_audits (email_submitted_at)
            WHERE email IS NOT NULL AND followup_status IS NULL;
    END IF;
END $$;
