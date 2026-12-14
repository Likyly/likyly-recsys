// --sign-in: what an AI assistant runs. The browser is played by the test: it posts the keys back
// to the address the wizard prints.

import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const BIN = fileURLToPath(new URL("../bin/likyly-wizard.mjs", import.meta.url));

function nextProject() {
  const dir = mkdtempSync(join(tmpdir(), "likyly-sign-in-"));
  writeFileSync(join(dir, "package.json"), JSON.stringify({ name: "shop", dependencies: { next: "15.0.0", react: "19.0.0" } }));
  return dir;
}

/** Runs the wizard; `answer(url)` gives the form to post once the sign-in address is printed. */
function run(args, dir, answer) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [BIN, ...args, "--dir", dir], { cwd: dir, env: { ...process.env, BROWSER: "none", NO_COLOR: "1", LIKYLY_DEVELOPER_KEY: "", LIKYLY_API_KEY: "" } });
    let out = "";
    let asked = false;
    const read = (c) => {
      out += c;
      const link = out.match(/https:\/\/\S+\/cli\/auth\?\S+/);
      if (!link || asked) return;
      asked = true;
      const q = new URL(link[0]).searchParams;
      fetch(`http://127.0.0.1:${q.get("port")}/callback`, { method: "POST", body: new URLSearchParams({ state: q.get("state"), ...answer(q) }) });
    };
    child.stdout.on("data", read);
    child.stderr.on("data", read);
    child.on("close", (status) => resolve({ status, out }));
  });
}

test("--yes --sign-in waits for the browser, writes both keys and prints neither", async () => {
  const dir = nextProject();
  const r = await run(["--yes", "--sign-in", "--no-install", "--editor", "claude-code"], dir, () => ({ key: "pk_live_test123", dev_key: "lk_dev_test456", workspace: "Main", account: "dev@shop.test" }));
  assert.equal(r.status, 0, r.out);
  assert.match(r.out, /Signed in as dev@shop\.test/);
  assert.match(readFileSync(join(dir, ".env.local"), "utf8"), /NEXT_PUBLIC_LIKYLY_KEY=.*pk_live_test123/);
  assert.match(readFileSync(join(dir, ".likyly/credentials.env"), "utf8"), /lk_dev_test456/);
  assert.ok(existsSync(join(dir, ".mcp.json")));
  assert.doesNotMatch(r.out, /lk_dev_test456|pk_live_test123/);
  assert.match(r.out, /Reload your assistant/);
  assert.doesNotMatch(r.out, /export LIKYLY_DEVELOPER_KEY/);
});

test("mcp add --yes --sign-in stores the developer key", async () => {
  const dir = nextProject();
  const r = await run(["mcp", "add", "--yes", "--sign-in", "--editor", "claude-code"], dir, () => ({ key: "pk_live_test123", dev_key: "lk_dev_test456" }));
  assert.equal(r.status, 0, r.out);
  assert.match(readFileSync(join(dir, ".likyly/credentials.env"), "utf8"), /lk_dev_test456/);
});

test("no public key in the answer: says so, exits 1", async () => {
  const dir = nextProject();
  const r = await run(["--yes", "--sign-in", "--no-install", "--editor", "claude-code"], dir, () => ({ manual: "1" }));
  assert.equal(r.status, 1, r.out);
  assert.match(r.out, /No public key received/);
});

test("--dry-run --sign-in opens nothing", async () => {
  const dir = nextProject();
  const r = await run(["--yes", "--sign-in", "--dry-run", "--editor", "claude-code"], dir, () => ({}));
  assert.equal(r.status, 0, r.out);
  assert.doesNotMatch(r.out, /cli\/auth/);
});
