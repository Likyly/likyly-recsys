-- 0018 - the retention purge (retention.py) also deletes the site audits (www.likyly.com/audit)
-- whose last contact is older than 13 months: each run records how many.
ALTER TABLE retention_runs ADD COLUMN IF NOT EXISTS audits INTEGER;
