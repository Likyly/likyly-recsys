-- 0016 - what an assistant connected through OAuth may do, chosen on likyly.com's consent page:
-- "read" (see the catalogs, placements and figures) or "write" (also connect catalogs and change
-- placements). And when the account removed it: an access token issued before then is refused at
-- once, without waiting for its hour of validity to run out.
ALTER TABLE oauth_workspace_grants ADD COLUMN IF NOT EXISTS access VARCHAR(8) NOT NULL DEFAULT 'write';
ALTER TABLE oauth_workspace_grants ADD COLUMN IF NOT EXISTS revoked_at TIMESTAMPTZ;
