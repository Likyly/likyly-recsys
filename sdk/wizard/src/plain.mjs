// Line-by-line renderer for CI and non-TTY runs (`--yes`, pipes): no prompts, stable output,
// non-zero exit when a step fails. An AI assistant runs it with --sign-in: the browser opens on
// likyly.com for the developer (sign in or create an account) and the keys come back on their own.

import { detectEditors, detectProject, findProjectsBelow } from "./frameworks.mjs";
import { KEY_ENV, hasDeveloperKey } from "./mcp.mjs";
import { applyDeveloperKey, applyKey, applyStarter, connectEditors, installSdk } from "./actions.mjs";
import { startBrowserAuth } from "./auth.mjs";
import { openUrl } from "./ui/system.mjs";
import { AGENT_PROMPT, DOCS_URL, KEYS_URL, TAGLINE } from "./constants.mjs";
import { PS_AGENT_PROMPT, PS_DOCS_URL } from "./prestashop.mjs";
import { MG_AGENT_PROMPT, MG_DOCS_URL } from "./magentoModule.mjs";

const color = !process.env.NO_COLOR && process.stdout.isTTY;
const paint = (code) => (s) => (color ? `\x1b[${code}m${s}\x1b[0m` : String(s));
const bold = paint("1");
const dim = paint("2");
const mark = { ok: paint("32")("✓"), info: dim("·"), warn: paint("33")("! To do:"), fail: paint("31")("✗ Error:") };

function report(results) {
  let failed = 0;
  for (const r of results) {
    if (r.level === "fail") failed++;
    console.log(`  ${mark[r.level]} ${r.text}${r.hint ? ` ${bold(r.hint)}` : ""}`);
  }
  return failed;
}

const step = (n, total, title) => console.log(`\n${dim(`[${n}/${total}]`)} ${bold(title)}`);

function chosenEditors(opts) {
  if (opts.editors) return opts.editors;
  const detected = detectEditors(opts.dir);
  return detected.length ? detected : ["claude-code"];
}

/** A shop whose LIKYLY module draws the blocks: no code to write, the assistant checks and tunes. */
const MODULE_PROMPTS = { prestashop: { prompt: PS_AGENT_PROMPT, docs: PS_DOCS_URL }, magento: { prompt: MG_AGENT_PROMPT, docs: MG_DOCS_URL } };

/**
 * --sign-in: the developer's browser opens on likyly.com, this process waits (15 minutes at most).
 * Returns the public key to write, and what to report. The keys are never printed.
 */
async function signIn(opts, project) {
  const auth = await startBrowserAuth({ project, dir: opts.dir });
  try {
    const opened = openUrl(auth.url);
    console.log(`  ${opened ? "Your browser opens on likyly.com" : "Open this link in your browser"}: sign in or create your account, then approve.`);
    console.log(`    ${auth.url}`);
    console.log(dim("    Waiting for your answer (15 minutes at most)..."));
    const r = await auth.result;
    const keys = applyDeveloperKey(opts, r.devKey, { account: r.account, workspace: r.workspace });
    if (r.key) return { key: r.key, results: [{ level: "ok", text: `Signed in${r.account ? ` as ${r.account}` : ""}${r.workspace ? ` · ${r.workspace}` : ""}` }, ...keys] };
    const text = r.timeout ? "Nobody signed in on likyly.com in time. Run the same command again" : "No public key received. Copy it from your account and run again with --public-key <pk_...>:";
    return { key: null, results: [...keys, { level: "fail", text, hint: r.timeout ? undefined : KEYS_URL }] };
  } finally {
    auth.close();
  }
}

function handOff(editors, project, signedIn = false) {
  const module = MODULE_PROMPTS[project?.id];
  if (module) {
    console.log(`\n${bold("The LIKYLY module shows the blocks: no code to write")}`);
    if (editors.length && signedIn) {
      console.log(`  Reload your AI assistant so it finds the LIKYLY tools, then paste:\n\n     "${module.prompt}"`);
    } else if (editors.length) {
      console.log(`  Your AI assistant can check them and tune them. Create a ${bold("developer key")} at ${KEYS_URL}, export it`);
      console.log(`  (${dim("$")} export ${KEY_ENV}=lk_...), restart your assistant and paste:`);
      console.log(`\n     "${module.prompt}"`);
    }
    console.log(`\n  Docs: ${module.docs}\n`);
    return;
  }
  console.log(`\n${bold("Last step: let your AI assistant finish the job")}`);
  if (editors.length && signedIn) console.log("  Reload your assistant so it finds the LIKYLY tools (Claude Code: /mcp, or restart it), then give it this prompt:");
  else if (editors.length) {
    console.log(`  1. Create a ${bold("developer key")} at ${KEYS_URL} and export it:`);
    console.log(`     ${dim("$")} export ${KEY_ENV}=lk_...`);
    console.log(`  2. Restart your assistant and paste this prompt:`);
  } else console.log("  Paste this prompt into your AI assistant:");
  console.log(`\n     "${AGENT_PROMPT}"\n\n  Docs: ${DOCS_URL}\n`);
}

export async function runPlain(opts) {
  console.log(`\n${bold("LIKYLY")} ${dim(`· ${TAGLINE}`)}`);
  if (opts.dryRun) console.log(paint("33")("  Dry run: nothing will be written or installed."));
  let failed = 0;
  const editors = chosenEditors(opts);

  if (opts.command === "mcp") {
    if (opts.signIn && !opts.dryRun && !hasDeveloperKey(opts.dir)) failed += report((await signIn(opts, null)).results);
    failed += report(connectEditors(opts, editors));
    handOff(editors, null, hasDeveloperKey(opts.dir));
    return failed ? 1 : 0;
  }

  const project = detectProject(opts.dir);
  step(1, 4, "Detect the project");
  if (!project) {
    const below = findProjectsBelow(opts.dir);
    if (below.length) {
      report([{ level: "warn", text: "No project in this folder. Are you in the right one? Found in the folders below it:" }]);
      for (const p of below) console.log(`    cd ${p.path}   ${dim(`# ${p.label}`)}`);
      console.log(dim("    then run the wizard again there."));
      return 1;
    }
    report([{ level: "warn", text: "No project recognised in this folder - are you at your project's root? (no package.json, composer.json, pyproject.toml, Gemfile, go.mod, Cargo.toml, .csproj, pom.xml, WordPress, Magento or Shopify theme). Run it there, or follow", hint: DOCS_URL }]);
    return 1;
  }
  report([{ level: "ok", text: `${project.label}${project.packageManager ? ` (${project.packageManager})` : ""}` }]);

  step(2, 4, "Install the SDK");
  failed += report(await installSdk(opts, project, (l) => console.log(dim(`    ${l}`))));

  step(3, 4, "Public key and starter file");
  let key = opts.publicKey;
  if (opts.signIn && !key && !opts.dryRun) {
    const signed = await signIn(opts, project);
    key = signed.key;
    failed += report(signed.results);
  }
  failed += report([...applyKey(opts, project, key), ...applyStarter(opts, project)]);

  step(4, 4, "Connect your AI assistant (MCP)");
  failed += report(connectEditors(opts, editors));

  handOff(editors, project, hasDeveloperKey(opts.dir));
  return failed ? 1 : 0;
}
