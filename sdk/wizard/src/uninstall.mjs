// `npx @likyly/wizard uninstall`: take out what the wizard put in, nothing else. Files the
// developer (or their assistant) changed are kept and listed; code that calls LIKYLY is listed,
// never edited; the LIKYLY account (catalog, placements, keys) is untouched.

import { existsSync, readFileSync, readdirSync, rmSync, statSync, unlinkSync, writeFileSync } from "node:fs";
import { join, relative } from "node:path";
import { detectProject, EDITORS } from "./frameworks.mjs";
import { SKILL_DIRS, configPath, removalStep, unapproveStep } from "./mcp.mjs";
import { CLAUDE_COMMANDS, commandExists, runAsync, starterFiles } from "./setup.mjs";
import { magentoCli, MG_MODULE_DIR } from "./magentoModule.mjs";
import { detectPrestaShopCli, PS_MODULE_DIR } from "./prestashop.mjs";

const ENV_FILES = [".env", ".env.local"];
const KEY_LINE = /^\s*(NEXT_PUBLIC_|VITE_|PUBLIC_|NUXT_PUBLIC_|REACT_APP_)?LIKYLY_KEY\s*=.*$/;
const KEY_COMMENT = "# LIKYLY public key (safe in the browser)";
const SKIP_DIRS = new Set(["node_modules", ".git", ".next", "dist", "build", ".likyly", ".claude", "vendor", ".venv"]);

/** Source files that still import or call LIKYLY (reported, never edited). */
function codeUsingLikyly(dir, keep, skip = new Set()) {
  const found = [];
  const walk = (folder, depth) => {
    if (depth > 6 || found.length >= 20) return;
    let entries = [];
    try {
      entries = readdirSync(folder);
    } catch {
      return;
    }
    for (const name of entries) {
      const path = join(folder, name);
      if (SKIP_DIRS.has(name) || skip.has(path)) continue;
      let st;
      try {
        st = statSync(path);
      } catch {
        continue;
      }
      if (st.isDirectory()) walk(path, depth + 1);
      else if (/\.(m?[jt]sx?|vue|svelte|astro|php|phtml|xml|py|rb)$/.test(name) && st.size < 512_000 && !keep.has(path)) {
        if (/@likyly\/|from ["']likyly|LikylyProvider|likyly\.recommend|Likyly\\Recommendations/.test(readFileSync(path, "utf8"))) found.push(relative(dir, path));
      }
    }
  };
  walk(dir, 0);
  return found;
}

/**
 * What uninstall would do: `{ steps: [{ label, run }], kept: [text], code: [file] }`.
 * Each `run` is synchronous except the package removal.
 */
export function planUninstall(dir) {
  const steps = [];
  const kept = [];
  const project = detectProject(dir);

  // SDK packages, with the project's own package manager.
  const pkg = (() => {
    try {
      return JSON.parse(readFileSync(join(dir, "package.json"), "utf8"));
    } catch {
      return null;
    }
  })();
  const deps = pkg ? { ...pkg.dependencies, ...pkg.devDependencies } : {};
  const packages = ["@likyly/sdk", "@likyly/react"].filter((p) => deps[p]);
  if (packages.length) {
    const pm = project?.packageManager ?? "npm";
    const cmd = [pm, pm === "npm" ? "uninstall" : "remove", ...packages];
    steps.push({ label: `Remove ${packages.join(" + ")} (${cmd.join(" ")})`, cmd });
  }

  // The public key line(s) the wizard added.
  for (const file of ENV_FILES) {
    const path = join(dir, file);
    if (!existsSync(path)) continue;
    const lines = readFileSync(path, "utf8").split("\n");
    const rest = lines.filter((l) => !KEY_LINE.test(l) && l.trim() !== KEY_COMMENT);
    if (rest.length !== lines.length) {
      steps.push({ label: `Remove the LIKYLY key from ${file}`, run: () => writeFileSync(path, rest.join("\n")) });
    }
  }

  // The starter file(s), only if nobody changed them. A module folder goes as a whole, with its
  // key file, when every file is as the wizard wrote it.
  const keepFiles = new Set();
  const removed = new Set();
  let keyFileGone = false;
  if (project?.starter) {
    const files = starterFiles(project.starter).filter((f) => existsSync(join(dir, f.path)));
    const edited = files.filter((f) => readFileSync(join(dir, f.path), "utf8") !== f.content);
    const folder = files.length > 1 || project.starter.template === "magento-module";
    if (files.length && !edited.length) {
      const path = join(dir, project.starter.path);
      steps.push({ label: `Delete ${project.starter.path}`, run: () => (folder ? rmSync(path, { recursive: true, force: true }) : unlinkSync(path)) });
      removed.add(path);
      keyFileGone = folder && project.keyFile?.startsWith(`${project.starter.path}/`);
    } else if (edited.length) {
      kept.push(`${project.starter.path} (edited since the wizard wrote it)`);
      for (const f of files) keepFiles.add(join(dir, f.path));
    }
  }

  // The public key file (a Shopify theme's snippet, a Magento module's etc/config.xml): written by
  // the wizard, holds nothing else.
  if (project?.keyFile && !keyFileGone && existsSync(join(dir, project.keyFile))) {
    const path = join(dir, project.keyFile);
    steps.push({ label: `Delete ${project.keyFile}`, run: () => unlinkSync(path) });
  }

  // The likyly server in each assistant's MCP config; a file left with nothing else goes too.
  for (const editor of EDITORS) {
    const step = removalStep(dir, editor.id, relative(dir, configPath(dir, editor.id)));
    if (step?.kept) kept.push(step.kept);
    else if (step) steps.push(step);
  }

  const approval = unapproveStep(dir);
  if (approval) steps.push(approval);

  // The skill in every tool's skills folder, Claude Code's commands, and the credentials folder.
  for (const rel of [...SKILL_DIRS.map((d) => `${d}/likyly`), ...CLAUDE_COMMANDS.map((f) => `.claude/commands/${f}`), ".likyly"]) {
    const path = join(dir, rel);
    if (existsSync(path)) steps.push({ label: `Delete ${rel}${rel === ".likyly" ? " (your developer key for this project)" : ""}`, run: () => rmSync(path, { recursive: true, force: true }) });
  }

  // Magento: a module still enabled whose files vanish breaks bin/magento and the store (its
  // generated code and cached config still point at them). Disable it first, with the bin/magento
  // the wizard used; without one, keep the module and say what to run.
  if (project?.id === "magento") magentoSteps(dir, steps, kept, removed);
  if (project?.id === "prestashop") prestashopSteps(dir, steps, kept, removed);

  return { steps, kept, code: codeUsingLikyly(dir, keepFiles, removed) };
}

/** Run the plan. Returns [{ ok, label }]. */
export async function runUninstall(dir, plan, onLine) {
  const results = [];
  for (const step of plan.steps) {
    try {
      if (step.cmd) {
        const ok = commandExists(step.cmd[0]) && (await runAsync(dir, step.cmd, onLine));
        results.push({ ok, label: ok ? step.label : `${step.label} failed: run ${step.cmd.join(" ")} yourself` });
        // A step the rest depends on (disabling the Magento module before its files go): stop.
        if (!ok && step.stopOnFail) {
          results.push({ ok: false, label: "Stopped: nothing else was removed. Fix the cause above, then run the uninstall again." });
          break;
        }
      } else {
        step.run();
        results.push({ ok: true, label: step.label });
      }
    } catch (err) {
      results.push({ ok: false, label: `${step.label}: ${err.message}` });
    }
  }
  return results;
}

/**
 * PrestaShop: the module uninstalled with bin/console (its settings and tables go, the LIKYLY
 * account stays), then modules/likyly deleted. Without PHP here, the module is kept and the back
 * office step said.
 */
function prestashopSteps(dir, steps, kept, removed) {
  const moduleDir = join(dir, PS_MODULE_DIR);
  if (!existsSync(moduleDir)) return;
  const cli = detectPrestaShopCli(dir, { commandExists });
  if (!cli) {
    kept.push(`${PS_MODULE_DIR}: uninstall it in the back office (Modules > Module Manager > LIKYLY > Uninstall), then delete the folder`);
    return;
  }
  steps.unshift(
    { label: "Uninstall the LIKYLY module (bin/console prestashop:module uninstall likyly)", cmd: [...cli.cmd, "bin/console", "prestashop:module", "uninstall", "likyly"], stopOnFail: true },
    { label: `Delete ${PS_MODULE_DIR}`, run: () => rmSync(moduleDir, { recursive: true, force: true }) },
  );
  removed.add(moduleDir);
}

/**
 * Magento: the LIKYLY module folder (downloaded by the wizard, or written by an earlier one). A
 * module still enabled whose files vanish breaks bin/magento and the store (its generated code and
 * cached config still point at them): disabled first, with the bin/magento the wizard used; without
 * one, the module is kept and what to run is said. Its settings stay in the database.
 */
function magentoSteps(dir, steps, kept, removed) {
  const moduleDir = join(dir, MG_MODULE_DIR);
  if (!existsSync(moduleDir)) return;
  let config = "";
  try {
    config = readFileSync(join(dir, "app/etc/config.php"), "utf8");
  } catch {
    // no config.php: Magento not installed, nothing enabled
  }
  const enabled = /['"]Likyly_Recommendations['"]\s*=>\s*1/.test(config);
  // Once the files are gone: no empty app/code/Likyly, no disabled entry left in config.php.
  const remove = {
    label: `Delete ${MG_MODULE_DIR}`,
    run: () => {
      rmSync(moduleDir, { recursive: true, force: true });
      const vendorDir = join(moduleDir, "..");
      if (existsSync(vendorDir) && !readdirSync(vendorDir).length) rmSync(vendorDir, { recursive: true, force: true });
      const configPath = join(dir, "app/etc/config.php");
      if (!existsSync(configPath)) return;
      const current = readFileSync(configPath, "utf8");
      const cleaned = current.replace(/^[ \t]*['"]Likyly_Recommendations['"]\s*=>\s*0,?[ \t]*\r?\n/m, "");
      if (cleaned !== current) writeFileSync(configPath, cleaned);
    },
  };
  kept.push('The read-only Integration "LIKYLY" in Magento, if the wizard created one: revoke it in System → Extensions → Integrations');
  if (!enabled) {
    steps.unshift(remove);
    removed.add(moduleDir);
    return;
  }
  const cli = magentoCli(dir, { commandExists })?.cmd;
  if (!cli?.length) {
    kept.push(`${MG_MODULE_DIR}: the module is enabled - run bin/magento module:disable Likyly_Recommendations && bin/magento setup:upgrade, then uninstall again`);
    return;
  }
  steps.unshift(
    { label: "Disable the LIKYLY module (bin/magento module:disable Likyly_Recommendations)", cmd: [...cli, "module:disable", "Likyly_Recommendations"], stopOnFail: true },
    { label: "Update the store (bin/magento setup:upgrade)", cmd: [...cli, "setup:upgrade", "--keep-generated"], stopOnFail: true },
    { label: "Flush the cache (bin/magento cache:flush)", cmd: [...cli, "cache:flush"] },
    remove,
  );
  removed.add(moduleDir);
}
