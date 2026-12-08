import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const desktopRoot = path.resolve(__dirname, "..", "..");

const {
  APP_DISPLAY_NAME,
  LINUX_DESKTOP_NAME,
  configureDesktopIdentity,
  resolveBrandIconPath,
} = require("../windowIcon.js");

test("resolveBrandIconPath prefers high-res Linux PNGs and falls back cleanly", () => {
  const assetsDir = path.join(desktopRoot, "assets");
  const resolved = resolveBrandIconPath({ platform: "linux", assetsDir });
  assert.equal(resolved, path.join(assetsDir, "icons", "512x512.png"));
  assert.ok(fs.existsSync(resolved), "512x512.png must exist in desktop/assets/icons/");

  // Verify fallback to 256x256 when 512x512 is missing
  const fallback256 = resolveBrandIconPath({
    platform: "linux",
    assetsDir: "/fake/assets",
    existsSync: (p) => p.endsWith(path.join("icons", "256x256.png")),
  });
  assert.equal(fallback256, path.join("/fake/assets", "icons", "256x256.png"));

  // Verify Windows prefers icon.ico
  const winIcon = resolveBrandIconPath({ platform: "win32", assetsDir });
  assert.equal(winIcon, path.join(assetsDir, "icon.ico"));
  assert.ok(fs.existsSync(winIcon), "icon.ico must exist in desktop/assets/");
});

test("desktop/assets/icons contains valid PNG icons across required sizes", () => {
  const sizes = ["16x16", "24x24", "32x32", "48x48", "64x64", "128x128", "256x256", "512x512"];
  for (const size of sizes) {
    const iconPath = path.join(desktopRoot, "assets", "icons", `${size}.png`);
    assert.ok(fs.existsSync(iconPath), `Missing Linux icon ${size}.png`);
    const buf = fs.readFileSync(iconPath);
    // PNG magic header: 89 50 4E 47
    assert.equal(buf[0], 0x89);
    assert.equal(buf[1], 0x50);
    assert.equal(buf[2], 0x4e);
    assert.equal(buf[3], 0x47);
  }
});

test("configureDesktopIdentity sets app name and Linux desktop name safely", () => {
  const calls = [];
  const fakeApp = {
    setName: (name) => calls.push(["setName", name]),
    setDesktopName: (name) => calls.push(["setDesktopName", name]),
  };

  configureDesktopIdentity(fakeApp, "linux");
  assert.deepEqual(calls, [
    ["setName", APP_DISPLAY_NAME],
    ["setDesktopName", LINUX_DESKTOP_NAME],
  ]);

  calls.length = 0;
  configureDesktopIdentity(fakeApp, "win32");
  assert.deepEqual(calls, [["setName", APP_DISPLAY_NAME]]);

  // Guarded when setDesktopName is absent
  const minimalApp = { setName: (name) => calls.push(["setName", name]) };
  assert.doesNotThrow(() => configureDesktopIdentity(minimalApp, "linux"));
});

test("launcher.html uses Obsidian Graphite tokens, inline X-and-ring SVG, and single-row local actions", () => {
  const html = fs.readFileSync(path.join(desktopRoot, "src", "launcher.html"), "utf8");

  // Obsidian Graphite palette tokens
  assert.match(html, /--bg:\s*#08090e/);
  assert.match(html, /--card:\s*#11141f/);
  assert.match(html, /--elevated:\s*#171b29/);
  assert.match(html, /--accent:\s*#2563eb/);

  // Inline X-and-ring SVG instead of static PNG header image
  assert.doesNotMatch(html, /<img[^>]+icon\.png/);
  assert.match(html, /<svg[^>]+class="brand-mark"/);

  // Single-row local actions at desktop width + narrow-viewport wrap fallback
  assert.match(html, /\.local-actions\s*\{[^}]*flex-wrap:\s*nowrap/s);
  assert.match(html, /@media\s*\(max-width:\s*480px\)\s*\{\s*\.local-actions\s*\{\s*flex-wrap:\s*wrap/s);
  assert.match(html, /class="row local-actions"/);
  assert.match(html, /id="btn-restart-local"[^>]*>Restart<\/button>/);

  // Mandatory public Minecraft disclaimer
  assert.match(html, /Not an official Minecraft product/i);
});
