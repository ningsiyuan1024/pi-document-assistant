import { spawnSync } from "node:child_process";
import { cp, mkdtemp, rm, symlink } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { isAbsolute, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const web = fileURLToPath(new URL("../", import.meta.url));
// Next builds relative entry paths from the copied app to its linked node_modules.
// Windows cannot express that path across drives. Use a sibling of web in that case.
const temp = tmpdir();
const scratchParent = isAbsolute(relative(web, temp)) ? resolve(web, "..") : temp;
const scratch = await mkdtemp(join(scratchParent, "wenshu-browser-"));
const output = process.env.SMOKE_OUTPUT
  ? resolve(process.env.SMOKE_OUTPUT)
  : await mkdtemp(join(tmpdir(), "wenshu-browser-results-"));
async function reservePort() {
  const server = createServer();
  await new Promise((ok, fail) => server.once("error", fail).listen(0, "127.0.0.1", ok));
  return server;
}

try {
  for (const file of ["src", "next.config.mjs", "next-env.d.ts", "tsconfig.json", "package.json"]) {
    await cp(join(web, file), join(scratch, file), { recursive: true });
  }
  await symlink(join(web, "node_modules"), join(scratch, "node_modules"), "junction");
  const servers = await Promise.all([reservePort(), reservePort()]);
  const [api, ui] = servers.map(server => String(server.address().port));
  await Promise.all(servers.map(server => new Promise(ok => server.close(ok))));
  const cli = join(web, "node_modules", "@playwright", "test", "cli.js");
  const result = spawnSync(process.execPath, [cli, "test", "--config", "scripts/playwright.config.mjs", ...process.argv.slice(2)], {
    cwd: web, stdio: "inherit", windowsHide: true,
    env: { ...process.env, SMOKE_WEB: scratch, SMOKE_OUTPUT: output, SMOKE_WEB_PORT: ui, SMOKE_API_PORT: api },
  });
  if (result.error) throw result.error;
  process.exitCode = result.status ?? 1;
  if (process.exitCode) console.error("Browser diagnostics:", output);
} finally {
  await rm(scratch, { recursive: true, force: true, maxRetries: 4, retryDelay: 300 });
  if (!process.env.SMOKE_OUTPUT && process.exitCode === 0) await rm(output, { recursive: true, force: true });
}
