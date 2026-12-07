// The wizard's steps as plain functions returning results, so the Ink UI and the plain CI
// renderer run exactly the same code. A result is { level: "ok" | "warn" | "fail", text, hint? }.

import { relative } from "node:path";
import { EDITORS, editorById } from "./frameworks.mjs";
import { approveClaudeServer, configPath, removalStep, unapproveStep, writeMcpConfig } from "./mcp.mjs";
import { CLAUDE_COMMANDS, commandExists, runAsync, writeClaudeCommands, writeCredentials, writeEnv, writeKeyFile, writeSkill, writeStarter } from "./setup.mjs";
import { checkCompat, describeCompat } from "./compat.mjs";
import { checkKey, installedPackages } from "./verify.mjs";
import { existsSync, readdirSync, rmdirSync, rmSync } from "node:fs";
import { dirname, join } from "node:path";
import { DOCS_URL, KEYS_URL, WP_PLUGIN_URL } from "./constants.mjs";
import { APP_URL } from "./auth.mjs";
import { connectPrestaShopModule, detectPrestaShopCli, installPrestaShopModule, PS_DOCS_URL, PS_MODULE_DIR } from "./prestashop.mjs";
import { connectMagentoModule, installMagentoModule, magentoCli, MG_DOCS_URL, MG_MODULE_DIR, MG_SETTINGS } from "./magentoModule.mjs";

const ok = (text, hint) => ({ level: "ok", text, hint });
const warn = (text, hint) => ({ level: "warn", text, hint });
const fail = (text, hint) => ({ level: "fail", text, hint });
/** Nothing to do: already in place. Neutral, so it never reads as a problem. */
const info = (text, hint) => ({ level: "info", text, hint });

export const editorLabel = (id) => EDITORS.find((e) => e.id === id)?.label ?? id;

/** What the SDK step will do, before doing it: "run" | "manual" | "plugin" | "none". */
export function installMode(opts, project) {
  if (project.plugin) return "plugin";
  if (project.prestashopModule) return "prestashop";
  if (project.magentoModule) return "magento";
  if (!project.install) return "none";
  if (!project.install.run || !opts.install) return "manual";
  if (!opts.dryRun && !commandExists(project.install.cmd[0])) return "missing";
  return "run";
}

/** Install the SDK packages. `onLine` receives the package manager's output. */
export async function installSdk(opts, project, onLine) {
  const line = project.install?.cmd.join(" ");
  switch (installMode(opts, project)) {
    case "plugin":
      return [warn("WordPress: install the LIKYLY plugin, then paste your two keys in the LIKYLY menu of your admin.", WP_PLUGIN_URL)];
    case "prestashop":
      return installModule(opts, onLine);
    case "magento":
      return installMagento(opts, onLine);
    case "none":
      if (project.notes) return project.notes.map((n) => info(n));
      return project.next ? [info("Nothing to install. Then run:", project.next)] : [];
    case "manual":
      return [warn("Run it yourself:", line)];
    case "missing":
      return [warn(`${project.install.cmd[0]} not found. Run it yourself:`, line)];
  }
  if (opts.dryRun) return [ok(`Would run ${line}`)];
  const output = [];
  const success = await runAsync(opts.dir, project.install.cmd, (l) => {
    output.push(l);
    onLine?.(l);
  });
  if (success) return [ok(`Installed ${project.packages.join(" + ")}`), ...(project.next ? [info("Then run:", project.next)] : [])];
  // The live log is gone once the step ends: keep the package manager's own reason.
  const reason = output.find((l) => /error code|ERR!|ERESOLVE|E404|ENOTFOUND|error:/i.test(l));
  return [fail("Install failed. Run it again:", line), ...(reason ? [warn(reason.replace(/^npm error\s*/i, "").trim().slice(0, 140))] : [])];
}

/** PrestaShop: the LIKYLY module from likyly.com in modules/likyly, installed with bin/console. */
async function installModule(opts, onLine) {
  if (opts.dryRun) return [ok(`Would download the LIKYLY module into ${PS_MODULE_DIR} and install it (bin/console prestashop:module install likyly)`)];
  const cli = detectPrestaShopCli(opts.dir, { commandExists });
  const r = await installPrestaShopModule({ dir: opts.dir, cli, run: (cmd, line) => runAsync(opts.dir, cmd, line), onLine });
  if (!r.ok) return [fail(r.error, PS_DOCS_URL)];
  const files =
    r.status === "same"
      ? info(`${PS_MODULE_DIR}: the LIKYLY module ${r.version} is already there`)
      : ok(`LIKYLY module ${r.version} → ${PS_MODULE_DIR}${r.status === "updated" ? ` (was ${r.previous})` : ""}`);
  if (r.manual) return [files, warn("PHP not found here: install it in the back office, Modules > Module Manager > LIKYLY > Install", PS_DOCS_URL)];
  if (r.action === "install") return [files, ok(`Module installed (${cli.label} bin/console prestashop:module install likyly)`)];
  if (r.action === "upgrade") return [files, ok(`Module upgraded (${cli.label} bin/console prestashop:module upgrade likyly)`)];
  return [files, info("Module already installed")];
}

const MG_INSTALL = `unzip likyly-magento.zip -d ${MG_MODULE_DIR}, then bin/magento module:enable Likyly_Recommendations && bin/magento setup:upgrade`;

/** Magento: the LIKYLY module from likyly.com in app/code/Likyly/Recommendations, enabled with bin/magento. */
async function installMagento(opts, onLine) {
  if (opts.dryRun) return [ok(`Would download the LIKYLY module into ${MG_MODULE_DIR} and enable it (bin/magento module:enable, setup:upgrade)`)];
  const cli = magentoCli(opts.dir, { commandExists });
  const r = await installMagentoModule({ dir: opts.dir, cli, run: (cmd, line) => runAsync(opts.dir, cmd, line), onLine });
  if (r.production) return [warn(`${r.error}. Install the module with your deploy (${MG_INSTALL}, setup:di:compile, setup:static-content:deploy):`, MG_DOCS_URL)];
  if (!r.ok) return [fail(r.error, MG_DOCS_URL)];
  const previous = r.previous === "wizard" ? "the earlier wizard's module" : r.previous;
  const files =
    r.status === "same"
      ? info(`${MG_MODULE_DIR}: the LIKYLY module ${r.version} is already there`)
      : ok(`LIKYLY module ${r.version} → ${MG_MODULE_DIR}${r.status === "updated" ? ` (replaces ${previous})` : ""}`);
  if (r.manual) return [files, warn("bin/magento not found from here: run bin/magento module:enable Likyly_Recommendations && bin/magento setup:upgrade", MG_DOCS_URL)];
  if (r.action === "install") return [files, ok(`Module enabled (${cli.label} module:enable, setup:upgrade, cache:flush)`)];
  if (r.action === "upgrade") return [files, ok(`Module updated (${cli.label} setup:upgrade, cache:flush)`)];
  return [files, info("Module already enabled")];
}

/** Magento: the public key into the module; with LIKYLY_SECRET_KEY, the module connected. */
function applyMagentoKey(opts, key) {
  if (!key) return [warn(`Paste your two keys in the Magento admin: ${MG_SETTINGS}`, MG_DOCS_URL)];
  if (opts.dryRun) return [ok("Would save the public key in the LIKYLY module (bin/magento likyly:key)")];
  const cli = magentoCli(opts.dir, { commandExists });
  if (!cli) return [warn(`bin/magento not found from here: paste your two keys in the Magento admin, ${MG_SETTINGS}`, MG_DOCS_URL)];
  const r = connectMagentoModule({ dir: opts.dir, cli, publicKey: key });
  if (!r.ok) return [fail(`The LIKYLY module did not take the key: ${r.error}`, `Paste your two keys in the Magento admin: ${MG_SETTINGS}`)];
  if (r.connected) {
    const placements = ok("Module connected: its placements are in your LIKYLY account");
    if (r.refused > 0) {
      const reason = r.output.find((l) => /LIKYLY answered|refused/i.test(l) && !/^Catalog: \d+ products sent/.test(l));
      const several = /several catalogs/.test(reason ?? "");
      return [
        placements,
        warn(
          `${r.sent} products sent, ${r.refused} refused${reason ? `: ${reason.replace(/^.*?(LIKYLY answered)/, "$1")}` : ""}`,
          several ? `Give this store its own catalog name: ${MG_SETTINGS} > Catalog, then Save Config` : MG_DOCS_URL,
        ),
      ];
    }
    const later = r.output.some((l) => /the cron sends the rest/.test(l));
    return [placements, ok(`Catalog sent: ${r.sent} products${later ? " (Magento's cron sends the rest)" : ""}`)];
  }
  if (r.alreadyConnected) return [ok("Public key → the LIKYLY module, already connected")];
  return [
    ok("Public key → the LIKYLY module"),
    warn(`Last step, in the Magento admin: ${MG_SETTINGS}, paste your secret key (sk_...) and Save Config. The module sends your catalog and shows the blocks.`, KEYS_URL),
  ];
}

/** PrestaShop: the public key into the module; with LIKYLY_SECRET_KEY, the module connected. */
function applyModuleKey(opts, key) {
  const where = "Modules > Module Manager > LIKYLY > Configure";
  if (!key) return [warn(`Paste your two keys in the back office: ${where}`, PS_DOCS_URL)];
  if (opts.dryRun) return [ok(`Would save the public key in the LIKYLY module (${PS_MODULE_DIR}/bin/likyly.php key)`)];
  const cli = detectPrestaShopCli(opts.dir, { commandExists });
  if (!cli) return [warn(`PHP not found here: paste your two keys in the back office, ${where}`, PS_DOCS_URL)];
  const r = connectPrestaShopModule({ dir: opts.dir, cli, publicKey: key });
  if (!r.ok) return [fail(`The LIKYLY module did not take the key: ${r.error}`, `Paste your two keys in the back office: ${where}`)];
  if (r.connected) {
    const [, sent = "0", refused = "0"] = r.output.findLast((l) => /^\d+ products sent, \d+ refused$/.test(l))?.match(/^(\d+) products sent, (\d+) refused$/) ?? [];
    const placements = ok("Module connected: its placements are in your LIKYLY account");
    if (Number(refused) > 0) {
      const reason = r.output.find((l) => /LIKYLY answered|refused:/i.test(l) && !/^\d+ products sent/.test(l));
      const several = /several catalogs/.test(reason ?? "");
      return [
        placements,
        warn(
          `${sent} products sent, ${refused} refused${reason ? `: ${reason.replace(/^.*?(LIKYLY answered)/, "$1")}` : ""}`,
          several ? "Give this shop its own catalog name: Modules > Module Manager > LIKYLY > Configure > Advanced, then Save" : PS_DOCS_URL,
        ),
      ];
    }
    return [placements, ok(`Catalog sent: ${sent} products`)];
  }
  // The module says whether it already holds a secret key (connected before, by the merchant).
  if (!r.output.some((l) => /Paste the secret key/.test(l))) return [ok("Public key → the LIKYLY module, already connected")];
  return [
    ok("Public key → the LIKYLY module"),
    warn(`Last step, in the back office: ${where}, paste your secret key (sk_...) and click Connect. The module sends your catalog and shows the blocks.`, KEYS_URL),
  ];
}

/** Write the public key to the env file the framework exposes to the browser. */
export function applyKey(opts, project, key) {
  if (project.id === "prestashop") return applyModuleKey(opts, key);
  if (project.magentoModule) return applyMagentoKey(opts, key);
  if (project.id === "shopify-app") return [info("The public key goes in the app's own settings (the merchant pastes it in the app's admin)")];
  if (project.keyFile) {
    if (!key) return [warn(`Add it later: put your public key (pk_...) alone in ${project.keyFile}`)];
    const res = writeKeyFile(opts.dir, project.keyFile, key, { dryRun: opts.dryRun, format: project.keyFormat });
    // A theme's checkout is Shopify's page: purchases need the pixel, pasted once in the admin.
    const purchases = project.id === "shopify" ? [info("Purchases and revenue: paste the LIKYLY pixel in Shopify admin → Settings → Customer events", "npx @likyly/wizard pixel")] : [];
    if (res.status === "same") return [info(`${project.keyFile} already holds this key`), ...purchases];
    return [ok(`Public key → ${project.keyFile}${res.status === "updated" ? " (updated)" : ""}`), ...purchases];
  }
  if (!project.envFile || !project.envVar) return [warn("Add your public key to the app configuration.", DOCS_URL)];
  if (!key) return [warn(`Add it later to ${project.envFile}:`, `${project.envVar}=pk_...`)];
  const res = writeEnv(opts.dir, project.envFile, project.envVar, key, { dryRun: opts.dryRun });
  const mask = (k) => (k.length > 14 ? `${k.slice(0, 8)}…${k.slice(-4)}` : k);
  if (res.status === "same") return [info(`${project.envVar} in ${project.envFile} already holds this key`)];
  if (res.status === "updated") return [ok(`${project.envVar} updated in ${project.envFile}`, `(replaces ${mask(res.previous)}, no longer valid)`)];
  return [ok(`${project.envVar} → ${project.envFile}`)];
}

/** Write the framework's starter file (provider, plugin, module), never over an existing file. */
export function applyStarter(opts, project) {
  const starter = writeStarter(opts.dir, project.starter, { dryRun: opts.dryRun });
  if (!starter) return [];
  const rel = relative(opts.dir, starter.path);
  const what = project.starter.template === "magento-module" ? "Module" : "Starter file";
  if (starter.status === "created") return [ok(`${what} ${rel}`)];
  if (starter.status === "updated") return [ok(`${what} ${rel}: brought up to date (previous copy in ${relative(opts.dir, starter.backup)})`)];
  if (starter.status === "completed") return [ok(`${what} ${rel}: missing files added, the others left as is`)];
  return [info(`${rel} already in place, left as is`)];
}

/** Connect each chosen AI assistant to the LIKYLY MCP server, and give it the LIKYLY skill. */
export function connectEditors(opts, editors) {
  const results = [];
  for (const id of editors) {
    try {
      const { path, replaced } = writeMcpConfig(opts.dir, id, { hosted: opts.hosted, dryRun: opts.dryRun });
      results.push(ok(`${editorLabel(id)} → ${relative(opts.dir, path)}${replaced ? " (updated)" : ""}`));
      if (editorById(id)?.trust) results.push(info(`${editorLabel(id)} reads it once you trust this folder (it asks the first time it opens here)`));
    } catch (err) {
      results.push(fail(err.message));
    }
  }
  // One copy of the skill per folder those tools read (.agents/skills serves several of them).
  const skillDirs = [...new Set(editors.map((id) => editorById(id)?.skillDir).filter(Boolean))];
  for (const skillDir of skillDirs) {
    const skill = writeSkill(opts.dir, { dryRun: opts.dryRun, skillDir });
    if (skill) results.push(ok(`LIKYLY skill → ${relative(opts.dir, skill.path)}`));
  }
  if (editors.includes("claude-code")) {
    const approval = approveClaudeServer(opts.dir, { dryRun: opts.dryRun });
    if (approval.status === "added") results.push(ok(`Claude Code starts the likyly server without asking → ${relative(opts.dir, approval.path)}`));
    else if (approval.status === "invalid") results.push(warn(`${relative(opts.dir, approval.path)} is not valid JSON: Claude Code will ask once before starting the likyly server`));
    const command = writeClaudeCommands(opts.dir, { dryRun: opts.dryRun });
    results.push(ok(`Claude Code commands ${command.names.join(", ")} → ${relative(opts.dir, command.path)}`));
  }
  return results;
}

/**
 * Take back the connection of assistants the developer unticked when changing their choice: the
 * likyly server in their MCP config (a file left empty goes), the skill in a folder no remaining
 * assistant reads, Claude Code's approval and commands.
 */
export function disconnectEditors(opts, removed, kept = []) {
  const results = [];
  for (const id of removed) {
    const rel = relative(opts.dir, configPath(opts.dir, id));
    const step = removalStep(opts.dir, id, rel);
    if (step?.kept) results.push(warn(step.kept));
    else if (step) {
      if (!opts.dryRun) step.run();
      results.push(info(`${editorLabel(id)} disconnected (${rel})`));
    }
  }
  const keptDirs = new Set(kept.map((id) => editorById(id)?.skillDir));
  for (const skillDir of new Set(removed.map((id) => editorById(id)?.skillDir).filter(Boolean))) {
    const path = join(opts.dir, skillDir, "likyly");
    if (keptDirs.has(skillDir) || !existsSync(path)) continue;
    if (!opts.dryRun) rmSync(path, { recursive: true, force: true });
    results.push(info(`LIKYLY skill removed from ${skillDir}`));
  }
  if (removed.includes("claude-code") && !kept.includes("claude-code")) {
    const approval = unapproveStep(opts.dir);
    if (approval && !opts.dryRun) approval.run();
    for (const f of CLAUDE_COMMANDS) if (!opts.dryRun) rmSync(join(opts.dir, ".claude/commands", f), { force: true });
  }
  // The folders this left empty (.codex, .agents/skills...), up to the project: no trace of a
  // choice taken back. A folder with anything else in it stays.
  if (!opts.dryRun) {
    const folders = removed.flatMap((id) => [dirname(configPath(opts.dir, id)), join(opts.dir, editorById(id)?.skillDir ?? ".")]);
    if (removed.includes("claude-code")) folders.push(join(opts.dir, ".claude/commands"));
    for (let dir of folders) {
      while (dir.startsWith(opts.dir + "/") && existsSync(dir) && !readdirSync(dir).length) {
        rmdirSync(dir);
        dir = dirname(dir);
      }
    }
  }
  return results;
}

/** Files and commands the install will touch, shown before the developer confirms. */
export function describePlan(opts, project) {
  const rows = [];
  const mode = installMode(opts, project);
  if (mode === "run") rows.push(["Run", project.install.cmd.join(" ")]);
  else if (mode === "manual" || mode === "missing") rows.push(["Show", project.install.cmd.join(" ")]);
  else if (mode === "plugin") rows.push(["Plugin", "LIKYLY for WordPress / WooCommerce"]);
  else if (mode === "prestashop") {
    rows.push(["Module", `LIKYLY for PrestaShop, from likyly.com → ${PS_MODULE_DIR}, then bin/console prestashop:module install likyly`]);
    rows.push(["Key", "your public key → the module (the secret key: on the module's page, or LIKYLY_SECRET_KEY)"]);
  } else if (mode === "magento") {
    rows.push(["Module", `LIKYLY for Magento, from likyly.com → ${MG_MODULE_DIR}, then bin/magento module:enable, setup:upgrade`]);
    rows.push(["Key", `your public key → the module (the secret key: ${MG_SETTINGS}, or LIKYLY_SECRET_KEY)`]);
  }
  if (project.envFile && project.envVar) rows.push(["Key", `${project.envVar} → ${project.envFile}`]);
  if (project.keyFile) rows.push(["Key", project.keyFile]);
  if (project.starter) rows.push(["Create", project.starter.path]);
  rows.push(["Connect", "your AI assistant to the LIKYLY MCP server"]);
  return rows;
}

/** Store the developer key where the MCP server finds it, outside git. */
export function applyDeveloperKey(opts, devKey, origin = {}) {
  if (!devKey) return [];
  const { path } = writeCredentials(opts.dir, devKey, { dryRun: opts.dryRun, ...origin, console: APP_URL });
  return [ok(`Developer key → ${relative(opts.dir, path)}`, "(never committed)")];
}

const KEY_CHECK = {
  public: ["Public key accepted by the LIKYLY API", "The LIKYLY API rejected the public key", "public key"],
  developer: ["Developer key accepted: your assistant can manage catalogs and placements", "The LIKYLY API rejected the developer key", "developer key"],
};

/** The final check: SDK installed, stack supported, keys accepted, assistants connected. */
export async function verifyInstall(opts, project, { publicKey, devKey, editors = [] }) {
  const results = [];
  if (project?.language === "typescript" && project.packages.length && !opts.dryRun) {
    const pkgs = installedPackages(opts.dir, project.packages);
    const missing = pkgs.filter((p) => !p.version);
    results.push(
      missing.length
        ? warn(`Not installed yet: ${missing.map((p) => p.name).join(", ")}. Run:`, project.install.cmd.join(" "))
        : ok(`SDK installed: ${pkgs.map((p) => `${p.name} ${p.version}`).join(", ")}`),
    );
  }
  if (project) {
    const compat = checkCompat(opts.dir, project);
    for (const i of compat.items) if (!i.ok) results.push(fail(`${i.label} ${i.version} is not supported (needs ${i.need})`));
    if (compat.ok) results.push(ok(`Compatible: ${describeCompat(compat.items)}`));
  }
  for (const [key, kind] of [
    [publicKey, "public"],
    [devKey, "developer"],
  ]) {
    if (!key) continue;
    const [good, bad, name] = KEY_CHECK[kind];
    const status = await checkKey(key, kind, project?.id);
    results.push(status === "ok" ? ok(good) : status === "rejected" ? fail(bad) : warn(`Could not reach the LIKYLY API to check the ${name}`));
  }
  for (const editor of editors) {
    if (opts.dryRun || existsSync(configPath(opts.dir, editor))) results.push(ok(`${editorLabel(editor)} is connected to the LIKYLY MCP server`));
  }
  return results;
}
