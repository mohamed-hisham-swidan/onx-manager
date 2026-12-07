import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import backendManagerModule from "../backendManager.js";

const { LocalBackendManager } = backendManagerModule;
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SRC_DIR = path.resolve(__dirname, "..");

test("launcher.html enforces hardened CSP, has no inline handlers, and accepts schemeless remote URLs", () => {
  const html = fs.readFileSync(path.join(SRC_DIR, "launcher.html"), "utf8");
  assert.match(html, /default-src 'self'/);
  assert.match(html, /object-src 'none'/);
  assert.match(html, /base-uri 'none'/);
  assert.match(html, /form-action 'none'/);
  assert.match(html, /id="remote-url"[^>]*type="text"/);
  assert.doesNotMatch(html, /\son[a-z]+\s*=/i, "launcher.html must not contain inline event handlers");
  assert.doesNotMatch(html, /<script(?![^>]*\bsrc=)[^>]*>/i, "launcher.html must not contain inline <script> blocks");
  assert.match(html, /\.alert\.info/);
  assert.match(html, /id="local-setup-card"/);
  assert.match(html, /class="setup-cmd-box"/);
  assert.match(html, /id="btn-copy-setup-cmd"/);
  assert.match(html, /id="btn-stop-local"/);
  assert.match(html, /id="chk-auto-start-local"/);
  assert.match(html, /Start Local Panel automatically/);
  assert.match(html, /Install Local Panel \(one-time setup\)/);
  assert.doesNotMatch(html, /\bRestart Backend\b/i);
  assert.doesNotMatch(html, /\blocal backend\b/i);
});

test("main.js guards exact IPC channel allowlist to the local launcher and handles signals", () => {
  const mainJs = fs.readFileSync(path.join(SRC_DIR, "main.js"), "utf8");
  const preloadJs = fs.readFileSync(path.join(SRC_DIR, "preload.js"), "utf8");
  assert.match(mainJs, /function assertLauncherSender\(event\)/);
  assert.match(mainJs, /webContents\.on\("will-navigate"/);
  assert.match(mainJs, /process\.on\("SIGINT"/);
  assert.match(mainJs, /process\.on\("SIGTERM"/);

  const expectedChannels = [
    "desktop:get-state",
    "desktop:connect-local",
    "desktop:connect-remote",
    "desktop:probe-remote",
    "desktop:delete-remote",
    "desktop:restart-backend",
    "desktop:stop-local",
    "desktop:set-auto-start-local",
    "desktop:open-launcher",
    "desktop:get-backend-logs",
  ];
  const actualChannels = [...mainJs.matchAll(/ipcMain\.handle\("(desktop:[^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(
    actualChannels,
    expectedChannels,
    "IPC channel allowlist must match the audited desktop:* channels exactly",
  );
  const preloadChannels = [...preloadJs.matchAll(/ipcRenderer\.invoke\("(desktop:[^"]+)"/g)].map((m) => m[1]);
  assert.deepEqual(preloadChannels, expectedChannels);

  const guardMatches = [...mainJs.matchAll(/assertLauncherSender\(evt\)/g)];
  assert.equal(
    guardMatches.length,
    actualChannels.length,
    "every desktop:* IPC handler must call assertLauncherSender(evt)",
  );
});

test("LocalBackendManager snapshot honors custom probeHost and aborts cleanly on stop", async () => {
  const mgr = new LocalBackendManager({ installDir: path.resolve(SRC_DIR, "..", "..") });
  mgr.port = 8123;
  mgr.probeHost = "192.168.1.50";
  assert.equal(mgr.getSnapshot().url, "http://192.168.1.50:8123");

  await mgr.stop();
  assert.equal(mgr._aborted, true);
  assert.equal(mgr.status, "stopped");
});

test("LocalBackendManager configures 12s graceful shutdown window and detached POSIX group", () => {
  const bmJs = fs.readFileSync(path.join(SRC_DIR, "backendManager.js"), "utf8");
  assert.match(bmJs, /spawnOpts\.detached\s*=\s*true/);
  assert.match(bmJs, /process\.kill\(-proc\.pid,\s*sig\)/);
  assert.match(bmJs, /12000/);
  assert.match(bmJs, /"--loop",\s*"asyncio"/);
});

test("main.js recovers back to launcher.html on local crash or local/remote did-fail-load", () => {
  const mainJs = fs.readFileSync(path.join(SRC_DIR, "main.js"), "utf8");
  assert.match(mainJs, /webContents\.on\("did-fail-load"/);
  assert.match(mainJs, /activeTarget\.mode !== "local" && activeTarget\.mode !== "remote"/);
  assert.match(mainJs, /activeTarget\.mode === "remote"/);
  assert.match(mainJs, /lastRemoteError\s*=/);
  assert.match(mainJs, /isLoadingLauncher/);
  assert.match(mainJs, /snap\.status === "error"/);
  assert.match(mainJs, /loadLauncherScreen\(\)/);
});

test("desktop:get-state exposes hasLocalInstall, installDir, platform, and remoteError for first-run UX", () => {
  const mainJs = fs.readFileSync(path.join(SRC_DIR, "main.js"), "utf8");
  const launcherJs = fs.readFileSync(path.join(SRC_DIR, "launcher.js"), "utf8");
  assert.match(mainJs, /hasLocalInstall/);
  assert.match(mainJs, /installDir:\s*backendManager\.installDir/);
  assert.match(mainJs, /platform:\s*process\.platform/);
  assert.match(mainJs, /remoteError:\s*lastRemoteError/);
  assert.match(launcherJs, /navigator\.clipboard/);
  assert.match(launcherJs, /archive\/refs\/heads\/master\.zip/);
  assert.match(launcherJs, /raw\.githubusercontent\.com\/mohamed-hisham-swidan\/onx-manager\/master\/install\.sh/);
});

test("standalone packaged builds check /opt/onx-manager and respect autoStartLocal and stop/remote cancellation", () => {
  const bmJs = fs.readFileSync(path.join(SRC_DIR, "backendManager.js"), "utf8");
  const mainJs = fs.readFileSync(path.join(SRC_DIR, "main.js"), "utf8");
  const launcherJs = fs.readFileSync(path.join(SRC_DIR, "launcher.js"), "utf8");
  assert.match(bmJs, /\/opt\/onx-manager/);
  assert.match(mainJs, /!app\.isPackaged \|\| backendManager\.hasLocalInstallation\(\)/);
  assert.match(mainJs, /store\.autoStartLocal !== false/);
  assert.match(mainJs, /localConnectSeq/);
  assert.match(mainJs, /function stopLocalPanel/);
  assert.match(launcherJs, /api\.stopLocal/);
  assert.match(launcherJs, /api\.setAutoStartLocal/);
  assert.doesNotMatch(launcherJs, /Starting local backend/i);
  assert.doesNotMatch(launcherJs, /Backend crashed unexpectedly/i);
});
