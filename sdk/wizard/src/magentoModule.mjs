// Magento 2 (Open Source, Mage-OS, Adobe Commerce 2.4.4+): the LIKYLY module (Likyly/likyly-magento),
// downloaded from likyly.com into app/code/Likyly/Recommendations and enabled with bin/magento -
// what the merchant does by hand from /docs/magento. The wizard then saves the public key in it
// (bin/magento likyly:key); the secret key, which the wizard never gets, is pasted by the merchant
// in Stores > Configuration > Catalog > LIKYLY - or given as LIKYLY_SECRET_KEY, and the wizard
// connects the module itself (bin/magento likyly:connect: placements created, catalog sent).
// A store set up by an earlier wizard (its own module, written file by file) gets this one instead.

import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join, resolve, sep } from "node:path";
import { detectMagentoCli, rememberMagentoCli, splitCommand } from "./magento.mjs";
import { shopApiUrl, unzip } from "./prestashop.mjs";
import { API_URL } from "./verify.mjs";

export const MG_MODULE_ZIP = "https://www.likyly.com/downloads/likyly-magento.zip";
export const MG_MODULE_DIR = "app/code/Likyly/Recommendations";
export const MG_DOCS_URL = "https://www.likyly.com/docs/magento";
export const MG_SETTINGS = "Stores > Configuration > Catalog > LIKYLY";
/** What the assistant is asked once the module is connected: nothing to wire, the blocks to check and tune. */
export const MG_AGENT_PROMPT =
  "Use the likyly skill and the LIKYLY MCP server: the LIKYLY Magento module shows the blocks (placements mg-*). Check that they work (validate the integration, placement health), then tell me what to tune.";

const VERSION_RE = /public const VERSION = '([^']+)'/;
const DOCKER_TOOLS = new Set(["docker", "ddev", "warden"]);

/**
 * The version of the module in app/code/Likyly/Recommendations (Model/Settings.php's VERSION), "wizard"
 * for the module an earlier wizard wrote (no Settings.php), or null when there is none.
 */
export function installedMagentoModuleVersion(dir) {
  const folder = join(dir, MG_MODULE_DIR);
  if (!existsSync(join(folder, "registration.php"))) return null;
  try {
    return readFileSync(join(folder, "Model/Settings.php"), "utf8").match(VERSION_RE)?.[1] ?? "wizard";
  } catch {
    return "wizard";
  }
}

/**
 * How bin/magento runs here, as { label, cmd, docker }: the command the developer gave once
 * (.likyly/bin-magento), else DDEV, Warden, the Docker Compose service mounting the store, or PHP.
 */
export function magentoCli(dir, { commandExists = () => true } = {}) {
  try {
    const cmd = splitCommand(readFileSync(join(dir, ".likyly/bin-magento"), "utf8").trim());
    // Shown as the wizard found it ("docker compose exec -u www-data magento bin/magento"), not word for word.
    const found = detectMagentoCli(dir, { commandExists });
    const label = found && found.cmd.join(" ") === cmd.join(" ") ? found.label : cmd.join(" ");
    if (cmd.length) return { label, cmd, docker: DOCKER_TOOLS.has(cmd[0]) };
  } catch {
    // not remembered
  }
  const found = detectMagentoCli(dir, { commandExists });
  return found ? { ...found, docker: DOCKER_TOOLS.has(found.cmd[0]) } : null;
}

/** The module's zip: from likyly.com, or LIKYLY_MAGENTO_ZIP (a URL or a file, for tests). */
async function downloadModule({ source = process.env.LIKYLY_MAGENTO_ZIP || MG_MODULE_ZIP, fetchImpl = fetch } = {}) {
  if (!/^https?:\/\//.test(source)) return readFileSync(source);
  const res = await fetchImpl(source);
  if (!res.ok) throw new Error(`${source}: HTTP ${res.status}`);
  return Buffer.from(await res.arrayBuffer());
}

/**
 * Put the module's files in app/code/Likyly/Recommendations (the zip holds them at its root). A
 * folder from another version - or the earlier wizard's module - is replaced as a whole: the module
 * keeps its settings in the database, nothing in its folder. Unpacked first in .likyly/, out of
 * app/code where Magento would see a second Likyly_Recommendations. Resolves to { status:
 * "created" | "updated" | "same", version, previous }.
 */
export async function unpackMagentoModule(dir, opts = {}) {
  const files = unzip(await downloadModule(opts));
  const settings = files["Model/Settings.php"];
  if (!files["registration.php"] || !settings) throw new Error("the zip holds no registration.php and Model/Settings.php");
  const version = settings.toString("utf8").match(VERSION_RE)?.[1] ?? "?";
  const previous = installedMagentoModuleVersion(dir);
  if (previous === version) return { status: "same", version, previous };
  const scratch = join(dir, ".likyly");
  mkdirSync(scratch, { recursive: true });
  if (!existsSync(join(scratch, ".gitignore"))) writeFileSync(join(scratch, ".gitignore"), "# Written by @likyly/wizard: nothing in this folder is ever committed.\n*\n");
  const staging = join(scratch, "magento-module.new");
  rmSync(staging, { recursive: true, force: true });
  for (const [name, data] of Object.entries(files)) {
    const path = resolve(staging, name);
    if (!path.startsWith(staging + sep)) throw new Error(`unsafe path in the zip: ${name}`);
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, data);
  }
  const target = join(dir, MG_MODULE_DIR);
  rmSync(target, { recursive: true, force: true });
  mkdirSync(dirname(target), { recursive: true });
  renameSync(staging, target);
  return { status: previous ? "updated" : "created", version, previous };
}

/**
 * Install the module, from the store's root: refuse production mode (a module there needs a full
 * deploy), unpack it, then module:enable, setup:upgrade and cache:flush. `run(cmd, onLine)` resolves
 * to true on success (setup.runAsync). Resolves to { ok, version, status, previous, action, manual,
 * production, error }.
 */
export async function installMagentoModule({ dir, cli, run, onLine = () => {}, download = {} }) {
  const lines = [];
  const step = (args, quiet = false) => {
    lines.length = 0;
    return run([...cli.cmd, ...args], (l) => {
      lines.push(l);
      if (!quiet) onLine(l);
    });
  };
  const tail = () => lines.slice(-3).join(" · ").slice(0, 300) || "no output";
  if (cli) {
    if (!(await step(["deploy:mode:show"], true))) return { ok: false, error: `bin/magento did not run (${tail()})` };
    if (/production/i.test(lines.join("\n"))) return { ok: false, production: true, error: "This store runs in production mode: a module there needs a full deploy" };
  }
  let unpacked;
  try {
    unpacked = await unpackMagentoModule(dir, download);
  } catch (err) {
    return { ok: false, error: `Could not get the LIKYLY module: ${err.message}` };
  }
  if (!cli) return { ok: true, ...unpacked, manual: true };
  // Code generated for the earlier files (proxies, factories) would hide the new ones.
  if (unpacked.status === "updated") rmSync(join(dir, "generated/code/Likyly"), { recursive: true, force: true });
  await step(["module:status", "Likyly_Recommendations"], true);
  const enabled = /enabled/i.test(lines.join("\n")) && !/disabled/i.test(lines.join("\n"));
  if (!enabled && !(await step(["module:enable", "Likyly_Recommendations"]))) return { ok: false, ...unpacked, error: `bin/magento module:enable failed: ${tail()}` };
  // setup:upgrade lists every module of the store: only its last lines are kept, for a failure.
  if ((!enabled || unpacked.status !== "same") && !(await step(["setup:upgrade", "--keep-generated"], true))) {
    return { ok: false, ...unpacked, error: `bin/magento setup:upgrade failed: ${tail()}` };
  }
  if (!(await step(["cache:flush"], true))) return { ok: false, ...unpacked, error: `bin/magento cache:flush failed: ${tail()}` };
  rememberMagentoCli(dir, cli.cmd);
  return { ok: true, ...unpacked, action: !enabled ? "install" : unpacked.status === "same" ? null : "upgrade" };
}

/**
 * The command line with the secret key in the environment, never on a command line others can
 * read: into a Docker Compose / Warden container with `exec -e NAME` (the value is taken from this
 * process); DDEV has no such option: an argument of `ddev exec sh -c`, as PrestaShop's --secret-key.
 */
export function withSecret(cmd, secret) {
  const exec = cmd.indexOf("exec");
  if ((cmd[0] === "docker" || cmd[0] === "warden") && exec > 0) return [...cmd.slice(0, exec + 1), "-e", "LIKYLY_SECRET_KEY", ...cmd.slice(exec + 1)];
  if (cmd[0] === "ddev" && cmd[1] === "magento") return ["ddev", "exec", "--", "sh", "-c", 'LIKYLY_SECRET_KEY="$0" bin/magento "$@"', secret, ...cmd.slice(2)];
  return cmd;
}

/**
 * Save the public key in the module, and connect it when the secret key is given (LIKYLY_SECRET_KEY):
 * the module checks both keys, creates its placements and sends the catalog. Returns { ok,
 * connected, alreadyConnected, sent, refused, output, error }.
 */
export function connectMagentoModule({ dir, cli, publicKey, secretKey = process.env.LIKYLY_SECRET_KEY, apiUrl = API_URL, spawn = spawnSync }) {
  const api = shopApiUrl(cli, apiUrl);
  const secret = String(secretKey ?? "").trim();
  const connect = secret.startsWith("sk_");
  const args = [connect ? "likyly:connect" : "likyly:key", `--public-key=${publicKey}`];
  if (api) args.push(`--api-url=${api}`);
  const env = { ...process.env, LIKYLY_SECRET_KEY: secret };
  const base = connect ? withSecret(cli.cmd, secret) : cli.cmd;
  const cmd = [...base, ...args];
  const res = spawn(cmd[0], cmd.slice(1), { cwd: dir, encoding: "utf8", env, timeout: 10 * 60 * 1000, shell: process.platform === "win32" });
  const output = `${res.stdout ?? ""}\n${res.stderr ?? ""}`
    .split(/\r?\n|\r/)
    .map((l) => l.trim())
    .filter(Boolean);
  if (res.status !== 0) return { ok: false, connected: false, output, error: output.filter((l) => !/^\s*\d+ of \d+ products sent$/.test(l)).slice(-2).join(" · ") || res.error?.message || "bin/magento failed" };
  const [, sent = "0", refused = "0"] = output.findLast((l) => /^Catalog: \d+ products sent, \d+ refused/.test(l))?.match(/^Catalog: (\d+) products sent, (\d+) refused/) ?? [];
  return {
    ok: true,
    connected: connect,
    // likyly:key says "Public key saved." alone when the module already holds a secret key.
    alreadyConnected: !connect && !output.some((l) => /Paste the secret key/.test(l)),
    sent: Number(sent),
    refused: Number(refused),
    output,
  };
}

/** `bin/magento likyly:status --json`: { connected, public_key, catalog, sync, placements } or null. */
export function magentoModuleStatus({ dir, cli, spawn = spawnSync }) {
  if (!cli || !installedMagentoModuleVersion(dir) || installedMagentoModuleVersion(dir) === "wizard") return null;
  const cmd = [...cli.cmd, "likyly:status", "--json"];
  const res = spawn(cmd[0], cmd.slice(1), { cwd: dir, encoding: "utf8", timeout: 60 * 1000, shell: process.platform === "win32" });
  if (res.status !== 0) return null;
  const line = String(res.stdout ?? "")
    .split(/\r?\n/)
    .findLast((l) => l.trim().startsWith("{"));
  try {
    return line ? JSON.parse(line) : null;
  } catch {
    return null;
  }
}
