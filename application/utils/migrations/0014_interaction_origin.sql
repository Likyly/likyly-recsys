-- 0014 - where an event came from: "server" (the secret key - the store's own server, the Shopify
-- app's order webhook, the WordPress plugin, the console's CSV import) or "browser" (the public
-- key, which anyone can read in a site's pages). A purchase first sent by the browser and then
-- by the server under the same event_id becomes "server": confirmed. NULL: recorded before.
ALTER TABLE interactions ADD COLUMN IF NOT EXISTS via VARCHAR(8);
