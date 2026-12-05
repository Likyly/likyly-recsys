-- 0015 - signed user ids for the public key (application/api/user_tokens.py): when the workspace's
-- integration first sent a valid user_token (from then on, a public-key call naming a user without
-- one is treated as anonymous), and whether the console asked for it right away.
ALTER TABLE clients ADD COLUMN IF NOT EXISTS user_tokens_since TIMESTAMPTZ;
ALTER TABLE clients ADD COLUMN IF NOT EXISTS require_user_token BOOLEAN NOT NULL DEFAULT false;
