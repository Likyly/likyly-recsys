// PrestaShop (1.7.8, 8, 9): the LIKYLY module (Likyly/likyly-prestashop), downloaded from
// likyly.com, unpacked in modules/likyly and installed with bin/console - what a merchant does with
// Modules > Module Manager > Upload a module. The wizard then saves the public key in it
// (modules/likyly/bin/likyly.php key); the secret key, which the wizard never gets, is pasted by
// the merchant on the module's page - or given as LIKYLY_SECRET_KEY, and the wizard connects the
// module itself (placements created, catalog sent).

import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join, resolve, sep } from "node:path";
import { inflateRawSync } from "node:zlib";
import { composeServiceFor } from "./magento.mjs";
import { API_URL } from "./verify.mjs";

export const PS_MODULE_ZIP = "https://www.likyly.com/downloads/likyly-prestashop.zip";
export const PS_MODULE_DIR = "modules/likyly";
export const PS_DOCS_URL = "https://www.likyly.com/docs/prestashop";
const DEFAULT_API_URL = "https://api.likyly.com";
/** What the assistant is asked once the module is in: nothing to wire, the blocks to check and tune. */
export const PS_AGENT_PROMPT =
  "Use the likyly skill and the LIKYLY MCP server: the LIKYLY PrestaShop module shows the blocks (placements ps-*). Check that they work (validate the integration, placement health), then tell me what to tune.";

/** A PrestaShop shop's root: config/defines.inc.php, classes/, modules/. */
export function isPrestaShop(dir) {
  return ["config/defines.inc.php", "classes/PrestaShopLogger.php", "modules"].every((p) => existsSync(join(dir, p)));
}

/** "9.0.3", "8.2.9", "1.7.8.11", or null. */
export function prestashopVersion(dir) {
  for (const [file, re] of [
    ["src/Core/Version.php", /const VERSION = '([\d.]+)'/],
    ["app/AppKernel.php", /const VERSION = '([\d.]+)'/],
    ["config/settings.inc.php", /_PS_VERSION_',\s*'([\d.]+)'/],
  ]) {
    try {
      const m = readFileSync(join(dir, file), "utf8").match(re);
      if (m) return m[1];
    } catch {
      // not this one
    }
  }
  return null;
}

/** The version of the module in modules/likyly (its `const VERSION`), or null. */
export function installedModuleVersion(dir) {
  try {
    return readFileSync(join(dir, PS_MODULE_DIR, "likyly.php"), "utf8").match(/const VERSION = '([^']+)'/)?.[1] ?? null;
  } catch {
    return null;
  }
}

/**
 * How PHP runs for this shop, as { label, cmd, docker }: cmd + a PHP script and its arguments, from
 * the shop's root. DDEV, the Docker Compose service mounting this folder, or PHP on this machine;
 * null when none is found.
 */
export function detectPrestaShopCli(dir, { commandExists = () => true } = {}) {
  if (existsSync(join(dir, ".ddev/config.yaml"))) return { label: "ddev exec php", cmd: ["ddev", "exec", "php"], docker: true };
  const compose = composeServiceFor(dir);
  if (compose) {
    return {
      label: `docker compose exec -u www-data ${compose.service} php`,
      cmd: ["docker", "compose", "-f", compose.file, "exec", "-T", "-u", "www-data", "-w", compose.path, compose.service, "php"],
      docker: true,
    };
  }
  if (commandExists("php")) return { label: "php", cmd: ["php"], docker: false };
  return null;
}

/**
 * The files of a zip, without any dependency: { name: Buffer } for every file under `prefix`.
 * Stored (0) and deflated (8) entries, as `zip` and every OS write them.
 */
export function unzip(buffer, prefix = "") {
  const files = {};
  let end = buffer.length - 22;
  while (end >= 0 && buffer.readUInt32LE(end) !== 0x06054b50) end--;
  if (end < 0) throw new Error("not a zip file");
  const count = buffer.readUInt16LE(end + 10);
  let at = buffer.readUInt32LE(end + 16);
  for (let i = 0; i < count; i++) {
    if (buffer.readUInt32LE(at) !== 0x02014b50) throw new Error("damaged zip file");
    const method = buffer.readUInt16LE(at + 10);
    const size = buffer.readUInt32LE(at + 20);
    const nameLength = buffer.readUInt16LE(at + 28);
    const extra = buffer.readUInt16LE(at + 30);
    const comment = buffer.readUInt16LE(at + 32);
    const local = buffer.readUInt32LE(at + 42);
    const name = buffer.toString("utf8", at + 46, at + 46 + nameLength);
    at += 46 + nameLength + extra + comment;
    if (name.endsWith("/") || !name.startsWith(prefix)) continue;
    const start = local + 30 + buffer.readUInt16LE(local + 26) + buffer.readUInt16LE(local + 28);
    const data = buffer.subarray(start, start + size);
    if (method === 0) files[name] = Buffer.from(data);
    else if (method === 8) files[name] = inflateRawSync(data);
    else throw new Error(`unsupported zip compression (${method}) for ${name}`);
  }
  return files;
}

/** The module's zip: from likyly.com, or LIKYLY_PRESTASHOP_ZIP (a URL or a file, for tests). */
async function downloadModule({ source = process.env.LIKYLY_PRESTASHOP_ZIP || PS_MODULE_ZIP, fetchImpl = fetch } = {}) {
  if (!/^https?:\/\//.test(source)) return readFileSync(source);
  const res = await fetchImpl(source);
  if (!res.ok) throw new Error(`${source}: HTTP ${res.status}`);
  return Buffer.from(await res.arrayBuffer());
}

/**
 * Put the module's files in modules/likyly: a folder from another version is replaced as a whole
 * (the module keeps nothing of its own in it). Resolves to { status: "created" | "updated" |
 * "same", version, previous }.
 */
export async function unpackModule(dir, opts = {}) {
  const files = unzip(await downloadModule(opts), "likyly/");
  const main = files["likyly/likyly.php"];
  if (!main) throw new Error("the zip holds no likyly/likyly.php");
  const version = main.toString("utf8").match(/const VERSION = '([^']+)'/)?.[1] ?? "?";
  const previous = installedModuleVersion(dir);
  if (previous === version) return { status: "same", version, previous };
  const target = join(dir, PS_MODULE_DIR);
  const staging = `${target}.likyly-new`;
  rmSync(staging, { recursive: true, force: true });
  for (const [name, data] of Object.entries(files)) {
    const path = resolve(staging, name.slice("likyly/".length));
    if (!path.startsWith(staging + sep)) throw new Error(`unsafe path in the zip: ${name}`);
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, data);
  }
  rmSync(target, { recursive: true, force: true });
  renameSync(staging, target);
  return { status: previous ? "updated" : "created", version, previous };
}

/** The API address as the shop reaches it: a LIKYLY on this machine is the host, seen from Docker. */
export function shopApiUrl(cli, apiUrl = API_URL) {
  if (apiUrl === DEFAULT_API_URL) return null;
  return cli?.docker ? apiUrl.replace(/\/\/(localhost|127\.0\.0\.1)(?=[:/]|$)/, "//host.docker.internal") : apiUrl;
}

/**
 * Install the module, from the shop's root: unpack it, then `bin/console prestashop:module install`
 * (or `upgrade` for a new version of a module already installed). `run(cmd, onLine)` resolves to
 * true on success (setup.runAsync). Resolves to { ok, version, status, error }.
 */
export async function installPrestaShopModule({ dir, cli, run, onLine = () => {}, download = {} }) {
  let unpacked;
  try {
    unpacked = await unpackModule(dir, download);
  } catch (err) {
    return { ok: false, error: `Could not get the LIKYLY module: ${err.message}` };
  }
  if (!cli) return { ok: true, ...unpacked, manual: true };
  const lines = [];
  const capture = (l) => {
    lines.push(l);
    onLine(l);
  };
  const installed = await run([...cli.cmd, `${PS_MODULE_DIR}/bin/likyly.php`, "status", "--json"], () => {});
  const action = installed ? (unpacked.status === "updated" ? "upgrade" : null) : "install";
  if (action && !(await run([...cli.cmd, "bin/console", "prestashop:module", action, "likyly"], capture))) {
    return { ok: false, ...unpacked, error: `bin/console prestashop:module ${action} likyly failed: ${lines.slice(-3).join(" · ").slice(0, 300) || "no output"}` };
  }
  return { ok: true, ...unpacked, action };
}

/**
 * Save the public key in the module, and connect it when the secret key is given (LIKYLY_SECRET_KEY):
 * the module checks both keys, creates its placements and sends the catalog. Synchronous (the key
 * step is). Returns { ok, connected, output, error }.
 */
export function connectPrestaShopModule({ dir, cli, publicKey, secretKey = process.env.LIKYLY_SECRET_KEY, apiUrl = API_URL, spawn = spawnSync }) {
  const api = shopApiUrl(cli, apiUrl);
  const script = `${PS_MODULE_DIR}/bin/likyly.php`;
  const secret = String(secretKey ?? "").trim();
  const connect = secret.startsWith("sk_");
  const args = connect ? ["connect", `--public-key=${publicKey}`] : ["key", `--public-key=${publicKey}`];
  if (api) args.push(`--api-url=${api}`);
  let cmd = [...cli.cmd, script, ...args];
  // The secret key goes through the environment, never on a command line others can read; into
  // a Docker Compose container with `exec -e NAME` (the value is taken from this process).
  if (connect && cli.cmd[0] === "docker") cmd = [...cli.cmd.slice(0, 5), "-e", "LIKYLY_SECRET_KEY", ...cli.cmd.slice(5), script, ...args]; // after `exec`
  else if (connect && cli.cmd[0] === "ddev") cmd.push(`--secret-key=${secret}`);
  const res = spawn(cmd[0], cmd.slice(1), {
    cwd: dir,
    encoding: "utf8",
    env: { ...process.env, LIKYLY_SECRET_KEY: secret },
    timeout: 10 * 60 * 1000,
    shell: process.platform === "win32",
  });
  const output = `${res.stdout ?? ""}\n${res.stderr ?? ""}`
    .split(/\r?\n|\r/)
    .map((l) => l.trim())
    .filter(Boolean);
  if (res.status !== 0) return { ok: false, connected: false, output, error: output.slice(-2).join(" · ") || res.error?.message || "the module's command failed" };
  return { ok: true, connected: connect, output };
}
