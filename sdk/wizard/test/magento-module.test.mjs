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
  connectMagentoModule,
  installedMagentoModuleVersion,
  installMagentoModule,
  magentoCli,
  magentoModuleStatus,
  MG_MODULE_DIR,
  unpackMagentoModule,
  withSecret,
} from "../src/magentoModule.mjs";

function folder(files) {
  const dir = mkdtempSync(join(tmpdir(), "likyly-mg-"));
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

const store = (extra = {}) =>
  folder({
    "composer.json": JSON.stringify({ name: "magento/project-community-edition", require: { "magento/product-community-edition": "2.4.9" } }),
    "bin/magento": "",
    "app/etc/di.xml": "<config/>",
    "app/code/": "",
    ...extra,
  });

/** A module zip like bin/zip.sh makes: the module's files at the root, built with the system's zip. */
function magentoModuleZip(version) {
  const dir = folder({
    "registration.php": "<?php",
    "composer.json": "{}",
    "Model/Settings.php": `<?php class Settings {\n    public const VERSION = '${version}';\n}`,
    "Console/Command/IntegrationCommand.php": "<?php",
    "view/frontend/web/js/likyly.js": "x".repeat(5000),
  });
  const zip = join(dir, "likyly-magento.zip");
  execFileSync("zip", ["-qr", zip, "."], { cwd: dir });
  return zip;
}

/** bin/magento as the wizard runs it: each command's answer, and the calls made. */
function fakeMagento(answers = {}) {
  const calls = [];
  const run = async (cmd, onLine) => {
    const args = cmd.slice(2).join(" ");
    calls.push(args);
    const [ok, lines] = answers[args] ?? [true, []];
    for (const l of lines) onLine?.(l);
    return ok;
  };
  return { calls, run };
}

const PHP = { label: "php bin/magento", cmd: ["php", "bin/magento"], docker: false };

test("a Magento store gets the LIKYLY module from likyly.com, not files written by the wizard", () => {
  const p = detectProject(store());
  assert.equal(p.id, "magento");
  assert.equal(p.magentoModule, true);
  assert.equal(p.starter, null);
  assert.equal(p.keyFile, undefined);
  assert.equal(installMode({ install: true }, p), "magento");
  const plan = describePlan({ install: true }, p).map(([k, v]) => `${k} ${v}`).join("\n");
  assert.match(plan, /Module LIKYLY for Magento, from likyly.com → app\/code\/Likyly\/Recommendations/);
  assert.match(plan, /Stores > Configuration > Catalog > LIKYLY, or LIKYLY_SECRET_KEY/);
});

test("installs the module: unpacked in app/code, enabled, setup:upgrade; updated when newer; the earlier wizard's module replaced", async () => {
  const dir = store({ "app/code/Likyly/Recommendations/registration.php": "<?php // earlier wizard", "app/code/Likyly/Recommendations/etc/config.xml": "<config/>", "generated/code/Likyly/Recommendations/Model/Catalog/Proxy.php": "<?php" });
  assert.equal(installedMagentoModuleVersion(dir), "wizard");
  const first = fakeMagento({ "module:status Likyly_Recommendations": [true, ["Module is disabled"]] });
  const r = await installMagentoModule({ dir, cli: PHP, run: first.run, download: { source: magentoModuleZip("1.0.0") } });
  assert.equal(r.ok, true);
  assert.equal(r.status, "updated");
  assert.equal(r.previous, "wizard");
  assert.equal(r.action, "install");
  assert.deepEqual(first.calls, ["deploy:mode:show", "module:status Likyly_Recommendations", "module:enable Likyly_Recommendations", "setup:upgrade --keep-generated", "cache:flush"]);
  assert.equal(installedMagentoModuleVersion(dir), "1.0.0");
  assert.ok(!existsSync(join(dir, MG_MODULE_DIR, "etc/config.xml")), "nothing of the earlier module is left");
  assert.equal(readFileSync(join(dir, MG_MODULE_DIR, "view/frontend/web/js/likyly.js"), "utf8").length, 5000);
  assert.ok(!existsSync(join(dir, "generated/code/Likyly")), "code generated for the earlier files is gone");
  assert.ok(!existsSync(join(dir, ".likyly/magento-module.new")), "no copy left next to it");
  assert.equal(readFileSync(join(dir, ".likyly/bin-magento"), "utf8"), "php bin/magento\n");

  // The same version, enabled: only the cache.
  const same = fakeMagento({ "module:status Likyly_Recommendations": [true, ["Module is enabled"]] });
  const r2 = await installMagentoModule({ dir, cli: PHP, run: same.run, download: { source: magentoModuleZip("1.0.0") } });
  assert.equal(r2.status, "same");
  assert.equal(r2.action, null);
  assert.deepEqual(same.calls, ["deploy:mode:show", "module:status Likyly_Recommendations", "cache:flush"]);

  const newer = fakeMagento({ "module:status Likyly_Recommendations": [true, ["Module is enabled"]] });
  const r3 = await installMagentoModule({ dir, cli: PHP, run: newer.run, download: { source: magentoModuleZip("1.1.0") } });
  assert.equal(r3.action, "upgrade");
  assert.equal(r3.previous, "1.0.0");
  assert.ok(newer.calls.includes("setup:upgrade --keep-generated"));
});

test("production mode: nothing is unpacked; no bin/magento: unpacked, the commands said; a missing zip is reported", async () => {
  const dir = store();
  const prod = fakeMagento({ "deploy:mode:show": [true, ["Current application mode: production."]] });
  const r = await installMagentoModule({ dir, cli: PHP, run: prod.run, download: { source: magentoModuleZip("1.0.0") } });
  assert.equal(r.ok, false);
  assert.equal(r.production, true);
  assert.equal(installedMagentoModuleVersion(dir), null);

  const manual = await installMagentoModule({ dir, cli: null, run: async () => assert.fail("no bin/magento"), download: { source: magentoModuleZip("1.0.0") } });
  assert.equal(manual.ok, true);
  assert.equal(manual.manual, true);
  assert.equal(installedMagentoModuleVersion(dir), "1.0.0");

  const missing = await installMagentoModule({ dir, cli: PHP, run: fakeMagento().run, download: { source: join(dir, "nope.zip") } });
  assert.match(missing.error, /Could not get the LIKYLY module/);
  const broken = await installMagentoModule({ dir, cli: PHP, run: fakeMagento({ "deploy:mode:show": [false, ["SQLSTATE[HY000] Connection refused"]] }).run });
  assert.match(broken.error, /bin\/magento did not run \(SQLSTATE/);
});

test("a zip that is not the module is refused", async () => {
  const dir = folder({ "readme.txt": "hello" });
  const zip = join(dir, "x.zip");
  execFileSync("zip", ["-q", zip, "readme.txt"], { cwd: dir });
  await assert.rejects(unpackMagentoModule(store(), { source: zip }), /no registration.php/);
});

test("the public key goes to the module; with LIKYLY_SECRET_KEY it connects, the secret never on a docker command line", () => {
  const seen = [];
  const answer = (stdout, status = 0) => (bin, args, opts) => {
    seen.push({ cmd: [bin, ...args], env: opts.env.LIKYLY_SECRET_KEY });
    return { status, stdout, stderr: "" };
  };
  const dir = store();
  const key = connectMagentoModule({ dir, cli: PHP, publicKey: "pk_abc", secretKey: "", apiUrl: "https://api.likyly.com", spawn: answer("Public key saved. Paste the secret key (sk_...) in Stores > Configuration > Catalog > LIKYLY to connect the store\n") });
  assert.equal(key.connected, false);
  assert.equal(key.alreadyConnected, false);
  assert.deepEqual(seen[0].cmd, ["php", "bin/magento", "likyly:key", "--public-key=pk_abc"]);
  assert.equal(connectMagentoModule({ dir, cli: PHP, publicKey: "pk_abc", secretKey: "", spawn: answer("Public key saved.\n") }).alreadyConnected, true);

  const docker = { label: "docker", cmd: ["docker", "compose", "-f", "/x/docker-compose.yml", "exec", "-T", "-u", "www-data", "-w", "/var/www/magento", "magento", "php", "bin/magento"], docker: true };
  const r = connectMagentoModule({
    dir,
    cli: docker,
    publicKey: "pk_abc",
    secretKey: "sk_secret",
    apiUrl: "http://127.0.0.1:6161",
    spawn: answer("Connected. LIKYLY catalog: magento\n  100 of 120 products sent\nPlacements:\n  mg-product-similar-magento: created\nCatalog: 120 products sent, 0 refused\n"),
  });
  assert.equal(r.connected, true);
  assert.equal(r.sent, 120);
  assert.equal(r.refused, 0);
  const cmd = seen.at(-1).cmd;
  assert.deepEqual(cmd.slice(0, 7), ["docker", "compose", "-f", "/x/docker-compose.yml", "exec", "-e", "LIKYLY_SECRET_KEY"]);
  assert.deepEqual(cmd.slice(-3), ["likyly:connect", "--public-key=pk_abc", "--api-url=http://host.docker.internal:6161"]);
  assert.ok(!cmd.some((a) => a.includes("sk_secret")));
  assert.equal(seen.at(-1).env, "sk_secret");

  const refused = connectMagentoModule({ dir, cli: PHP, publicKey: "pk_abc", secretKey: "sk_secret", spawn: answer("LIKYLY refused the key: copy it again. The keys were not saved.\n", 1) });
  assert.equal(refused.ok, false);
  assert.match(refused.error, /refused the key/);
});

test("the secret key into the container: docker and warden with exec -e, ddev as an argument of its shell", () => {
  assert.deepEqual(withSecret(["warden", "env", "exec", "-T", "php-fpm", "bin/magento"], "sk_x"), ["warden", "env", "exec", "-e", "LIKYLY_SECRET_KEY", "-T", "php-fpm", "bin/magento"]);
  const ddev = withSecret(["ddev", "magento"], "sk_x");
  assert.deepEqual(ddev.slice(0, 5), ["ddev", "exec", "--", "sh", "-c"]);
  assert.equal(ddev[6], "sk_x");
  assert.deepEqual(withSecret(["php", "bin/magento"], "sk_x"), ["php", "bin/magento"], "PHP here: the environment is enough");
});

test("bin/magento: the command remembered first, else the one found", () => {
  const dir = store({ ".likyly/bin-magento": "docker compose exec -T -u www-data magento bin/magento\n" });
  const cli = magentoCli(dir);
  assert.equal(cli.docker, true);
  assert.deepEqual(cli.cmd.slice(-2), ["magento", "bin/magento"]);
  assert.deepEqual(magentoCli(store(), { commandExists: (c) => c === "php" }).cmd, ["php", "bin/magento"]);
  assert.equal(magentoCli(store(), { commandExists: () => false }), null);
});

test("the module's status, read from likyly:status --json; none for the earlier wizard's module", () => {
  const dir = store({ "app/code/Likyly/Recommendations/registration.php": "<?php", "app/code/Likyly/Recommendations/Model/Settings.php": "    public const VERSION = '1.0.0';" });
  const spawn = () => ({ status: 0, stdout: 'LIKYLY\n{"version":"1.0.0","connected":true,"catalog":"magento","sync":{"status":"done","sent":120,"total":120}}\n' });
  const s = magentoModuleStatus({ dir, cli: PHP, spawn });
  assert.equal(s.connected, true);
  assert.equal(s.sync.sent, 120);
  const earlier = store({ "app/code/Likyly/Recommendations/registration.php": "<?php" });
  assert.equal(magentoModuleStatus({ dir: earlier, cli: PHP, spawn: () => assert.fail("not asked") }), null);
});

test("uninstall: an enabled module is disabled with bin/magento before its folder goes; a disabled one just goes; without bin/magento it stays", async () => {
  const enabled = store({
    "app/code/Likyly/Recommendations/registration.php": "<?php",
    "app/etc/config.php": "<?php\nreturn ['modules' => ['Magento_Store' => 1, 'Likyly_Recommendations' => 1]];\n",
    ".likyly/bin-magento": "docker compose exec -T magento bin/magento\n",
  });
  const plan = planUninstall(enabled);
  assert.deepEqual(plan.steps.slice(0, 3).map((s) => s.cmd.slice(-2).join(" ")), ["module:disable Likyly_Recommendations", "setup:upgrade --keep-generated", "bin/magento cache:flush"]);
  assert.equal(plan.steps[0].cmd[0], "docker");
  assert.equal(plan.steps[3].label, `Delete ${MG_MODULE_DIR}`);
  assert.ok(plan.kept.some((k) => /Integration "LIKYLY"/.test(k)));
  // Once the module is disabled, its folder goes with its line in config.php and the empty app/code/Likyly.
  writeFileSync(join(enabled, "app/etc/config.php"), "<?php\nreturn ['modules' => [\n  'Magento_Store' => 1,\n  'Likyly_Recommendations' => 0,\n]];\n");
  plan.steps[3].run();
  assert.ok(!existsSync(join(enabled, "app/code/Likyly")));
  assert.doesNotMatch(readFileSync(join(enabled, "app/etc/config.php"), "utf8"), /Likyly/);

  // A failing module:disable stops everything: the module files stay.
  const { runUninstall } = await import("../src/uninstall.mjs");
  const results = await runUninstall(enabled, { steps: [{ ...plan.steps[0], cmd: ["false"] }, { label: "Delete x", run: () => assert.fail("must not run") }] });
  assert.match(results.at(-1).label, /Stopped/);

  const disabled = store({ "app/code/Likyly/Recommendations/registration.php": "<?php" });
  assert.equal(planUninstall(disabled).steps[0].label, `Delete ${MG_MODULE_DIR}`);

  const bare = store({ "app/code/Likyly/Recommendations/registration.php": "<?php", "app/etc/config.php": "<?php\nreturn ['modules' => ['Likyly_Recommendations' => 1]];\n" });
  const PATH = process.env.PATH;
  process.env.PATH = "/nonexistent";
  try {
    const p2 = planUninstall(bare);
    assert.ok(!p2.steps.some((s) => s.label === `Delete ${MG_MODULE_DIR}`));
    assert.ok(p2.kept.some((k) => /module is enabled - run bin\/magento module:disable/.test(k)));
  } finally {
    process.env.PATH = PATH;
  }
});
