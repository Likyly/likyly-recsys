import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { detectProject } from "../src/frameworks.mjs";
import { describePlan, installMode } from "../src/actions.mjs";
import { planUninstall } from "../src/uninstall.mjs";
import {
  connectPrestaShopModule,
  detectPrestaShopCli,
  installedModuleVersion,
  installPrestaShopModule,
  shopApiUrl,
  unzip,
} from "../src/prestashop.mjs";

function folder(files) {
  const dir = mkdtempSync(join(tmpdir(), "likyly-ps-"));
  for (const [name, content] of Object.entries(files)) {
    const path = join(dir, name);
    if (name.endsWith("/")) mkdirSync(path, { recursive: true });
    else {
      mkdirSync(join(path, ".."), { recursive: true });
      writeFileSync(path, content);
    }
  }
  return dir;
}

const shop = (version = "9.0.3", extra = {}) =>
  folder({
    "config/defines.inc.php": "<?php",
    "classes/PrestaShopLogger.php": "<?php",
    "modules/": "",
    "src/Core/Version.php": `<?php class Version { public const VERSION = '${version}'; }`,
    // Its theme tooling and Symfony: still PrestaShop, not a JS or a generic PHP project.
    "package.json": JSON.stringify({ name: "theme", devDependencies: { webpack: "5" } }),
    "composer.json": JSON.stringify({ require: { "symfony/symfony": "^6.4" } }),
    ...extra,
  });

/** A module zip like bin/zip.sh makes (likyly/...), built with the system's zip. */
function moduleZip(version) {
  const dir = folder({ "likyly/likyly.php": `<?php class Likyly { const VERSION = '${version}'; }`, "likyly/bin/likyly.php": "<?php", "likyly/views/js/likyly.js": "x".repeat(5000) });
  const zip = join(dir, "likyly.zip");
  execFileSync("zip", ["-qr", zip, "likyly"], { cwd: dir });
  return zip;
}

test("detects a PrestaShop shop and its version, before its package.json and composer.json", () => {
  const p = detectProject(shop("8.2.9"));
  assert.equal(p.id, "prestashop");
  assert.equal(p.label, "PrestaShop 8.2.9");
  assert.equal(installMode({ install: true }, p), "prestashop");
  const plan = describePlan({ install: true }, p).map(([k, v]) => `${k} ${v}`).join("\n");
  assert.match(plan, /Module LIKYLY for PrestaShop/);
  assert.match(plan, /prestashop:module install likyly/);
  // 1.7: no src/Core/Version.php, the kernel's constant.
  const old = folder({ "config/defines.inc.php": "", "classes/PrestaShopLogger.php": "", "modules/": "", "app/AppKernel.php": "const VERSION = '1.7.8.11';" });
  assert.equal(detectProject(old).label, "PrestaShop 1.7.8.11");
});

test("unzip reads deflated and stored entries under a prefix", () => {
  const files = unzip(readFileSync(moduleZip("1.2.3")), "likyly/");
  assert.match(files["likyly/likyly.php"].toString(), /VERSION = '1.2.3'/);
  assert.equal(files["likyly/views/js/likyly.js"].length, 5000);
  assert.throws(() => unzip(Buffer.from("not a zip")), /not a zip/);
});

test("installs the module: unpacked in modules/likyly, then bin/console install; upgraded when newer", async () => {
  const dir = shop();
  const calls = [];
  let installed = false;
  const run = async (cmd) => {
    calls.push(cmd.slice(1).join(" "));
    if (cmd.includes("status")) return installed;
    installed = true;
    return true;
  };
  const cli = { label: "php", cmd: ["php"], docker: false };
  const first = await installPrestaShopModule({ dir, cli, run, download: { source: moduleZip("1.0.0") } });
  assert.equal(first.ok, true);
  assert.equal(first.status, "created");
  assert.equal(first.action, "install");
  assert.equal(installedModuleVersion(dir), "1.0.0");
  assert.ok(existsSync(join(dir, "modules/likyly/bin/likyly.php")));
  assert.deepEqual(calls, ["modules/likyly/bin/likyly.php status --json", "bin/console prestashop:module install likyly"]);

  calls.length = 0;
  const same = await installPrestaShopModule({ dir, cli, run, download: { source: moduleZip("1.0.0") } });
  assert.equal(same.status, "same");
  assert.equal(same.action, null);
  assert.deepEqual(calls, ["modules/likyly/bin/likyly.php status --json"]);

  const newer = await installPrestaShopModule({ dir, cli, run, download: { source: moduleZip("1.1.0") } });
  assert.equal(newer.status, "updated");
  assert.equal(newer.previous, "1.0.0");
  assert.equal(newer.action, "upgrade");
  assert.equal(installedModuleVersion(dir), "1.1.0");
});

test("a failing bin/console is reported, a missing zip too", async () => {
  const dir = shop();
  const cli = { label: "php", cmd: ["php"], docker: false };
  const r = await installPrestaShopModule({ dir, cli, run: async (cmd, line) => (cmd.includes("install") ? (line?.("Module likyly: database error"), false) : false), download: { source: moduleZip("1.0.0") } });
  assert.equal(r.ok, false);
  assert.match(r.error, /prestashop:module install likyly failed: Module likyly: database error/);
  const missing = await installPrestaShopModule({ dir, cli, run: async () => true, download: { source: join(dir, "nope.zip") } });
  assert.equal(missing.ok, false);
  assert.match(missing.error, /Could not get the LIKYLY module/);
});

test("the public key goes to the module; with LIKYLY_SECRET_KEY it connects, the secret never on the command line", () => {
  const seen = [];
  const spawn = (bin, args, opts) => {
    seen.push({ cmd: [bin, ...args], env: opts.env.LIKYLY_SECRET_KEY });
    return { status: 0, stdout: "Connected\n120 products sent, 0 refused\n", stderr: "" };
  };
  const dir = shop();
  const local = { label: "php", cmd: ["php"], docker: false };
  const key = connectPrestaShopModule({ dir, cli: local, publicKey: "pk_abc", secretKey: "", apiUrl: "https://api.likyly.com", spawn });
  assert.equal(key.connected, false);
  assert.deepEqual(seen[0].cmd, ["php", "modules/likyly/bin/likyly.php", "key", "--public-key=pk_abc"]);

  const docker = { label: "docker", cmd: ["docker", "compose", "-f", "/x/docker-compose.yml", "exec", "-T", "-u", "www-data", "-w", "/var/www/html", "prestashop", "php"], docker: true };
  const r = connectPrestaShopModule({ dir, cli: docker, publicKey: "pk_abc", secretKey: "sk_secret", apiUrl: "http://127.0.0.1:6161", spawn });
  assert.equal(r.connected, true);
  const cmd = seen[1].cmd;
  assert.deepEqual(cmd.slice(0, 7), ["docker", "compose", "-f", "/x/docker-compose.yml", "exec", "-e", "LIKYLY_SECRET_KEY"]);
  assert.ok(cmd.includes("connect") && cmd.includes("--api-url=http://host.docker.internal:6161"));
  assert.ok(!cmd.some((a) => a.includes("sk_secret")));
  assert.equal(seen[1].env, "sk_secret");

  const failed = connectPrestaShopModule({ dir, cli: local, publicKey: "pk_abc", secretKey: "", spawn: () => ({ status: 1, stdout: "", stderr: "The LIKYLY module is not installed" }) });
  assert.equal(failed.ok, false);
  assert.match(failed.error, /not installed/);
});

test("API address: the default is never passed, a local one is the host from Docker", () => {
  assert.equal(shopApiUrl({ docker: true }, "https://api.likyly.com"), null);
  assert.equal(shopApiUrl({ docker: true }, "http://localhost:6161"), "http://host.docker.internal:6161");
  assert.equal(shopApiUrl({ docker: false }, "http://localhost:6161"), "http://localhost:6161");
});

test("PHP for the shop: the Docker Compose service mounting it, else PHP here", () => {
  const root = folder({ "docker-compose.yml": "services:\n  prestashop:\n    image: prestashop/prestashop:9.0\n    volumes:\n      - ./site:/var/www/html\n" });
  const dir = join(root, "site");
  mkdirSync(dir);
  const cli = detectPrestaShopCli(dir);
  assert.equal(cli.docker, true);
  assert.deepEqual(cli.cmd.slice(-4), ["-w", "/var/www/html", "prestashop", "php"]);
  assert.deepEqual(detectPrestaShopCli(shop(), { commandExists: () => true }).cmd, ["php"]);
  assert.equal(detectPrestaShopCli(shop(), { commandExists: () => false }), null);
});

test("uninstall: bin/console uninstall first, then the module's folder", () => {
  const dir = shop("9.0.3", { "modules/likyly/likyly.php": "<?php" });
  const plan = planUninstall(dir);
  const labels = plan.steps.map((s) => s.label);
  assert.match(labels[0], /prestashop:module uninstall likyly/);
  assert.ok(plan.steps[0].stopOnFail);
  assert.equal(labels[1], "Delete modules/likyly");
});
