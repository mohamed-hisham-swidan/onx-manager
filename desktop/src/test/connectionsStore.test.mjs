import assert from "node:assert/strict";
import fs from "node:fs";
import { createRequire } from "node:module";
import os from "node:os";
import path from "node:path";
import test from "node:test";

const require = createRequire(import.meta.url);
const {
  loadStore,
  normalizePanelUrl,
  removeRemote,
  setActiveTarget,
  setAutoStartLocal,
  upsertRemote,
} = require("../connectionsStore");

test("normalizePanelUrl accepts http/https and strips trailing slashes", () => {
  assert.equal(normalizePanelUrl("https://mc.example.com/"), "https://mc.example.com");
  assert.equal(normalizePanelUrl("http://127.0.0.1:8000///"), "http://127.0.0.1:8000");
  assert.equal(normalizePanelUrl("https://1.2.3.4:8443"), "https://1.2.3.4:8443");
  assert.equal(normalizePanelUrl("http://mc.example.com"), "http://mc.example.com");
  assert.equal(normalizePanelUrl("panel.example.com"), "https://panel.example.com");
});

test("normalizePanelUrl defaults schemeless IP/localhost/custom-port to http:// and bare domains to https://", () => {
  assert.equal(normalizePanelUrl("1.2.3.4:8000"), "http://1.2.3.4:8000");
  assert.equal(normalizePanelUrl("192.168.1.10"), "http://192.168.1.10");
  assert.equal(normalizePanelUrl("[::1]:8000"), "http://[::1]:8000");
  assert.equal(normalizePanelUrl("localhost:8000"), "http://localhost:8000");
  assert.equal(normalizePanelUrl("localhost"), "http://localhost");
  assert.equal(normalizePanelUrl("mc.example.com:8000"), "http://mc.example.com:8000");
  assert.equal(normalizePanelUrl("mc.example.com"), "https://mc.example.com");
  assert.equal(normalizePanelUrl("mc.example.com:443"), "https://mc.example.com");
});

test("normalizePanelUrl rejects non-http protocols and empty URLs", () => {
  assert.throws(() => normalizePanelUrl(""), /empty/i);
  assert.throws(() => normalizePanelUrl("javascript:alert(1)"), /protocol/i);
  assert.throws(() => normalizePanelUrl("javascript:80"), /protocol/i);
  assert.throws(() => normalizePanelUrl("file:///etc/passwd"), /protocol/i);
  assert.throws(() => normalizePanelUrl("ftp://example.com"), /protocol/i);
  assert.throws(() => normalizePanelUrl("data:text/html,<h1>x</h1>"), /protocol/i);
});

test("connections store persists remotes, updates active target, and removes cleanly", () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-desktop-store-"));
  const storeFile = path.join(tmpDir, "connections.json");

  try {
    const initial = loadStore(storeFile);
    assert.equal(initial.lastMode, "local");
    assert.deepEqual(initial.remotes, []);

    const { entry } = upsertRemote(storeFile, {
      name: "Survival VPS",
      url: "https://mc.example.org/",
    });
    assert.equal(entry.url, "https://mc.example.org");
    assert.equal(entry.name, "Survival VPS");

    const updated = setActiveTarget(storeFile, "remote", entry.id);
    assert.equal(updated.lastMode, "remote");
    assert.equal(updated.lastRemoteId, entry.id);

    const afterDelete = removeRemote(storeFile, entry.id);
    assert.equal(afterDelete.remotes.length, 0);
    assert.equal(afterDelete.lastMode, "local");
    assert.equal(afterDelete.lastRemoteId, null);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("connections store persists autoStartLocal preference (defaults to true, survives reloads)", () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-desktop-autostart-"));
  const storeFile = path.join(tmpDir, "connections.json");

  try {
    const initial = loadStore(storeFile);
    assert.equal(initial.autoStartLocal, true);

    const disabled = setAutoStartLocal(storeFile, false);
    assert.equal(disabled.autoStartLocal, false);
    assert.equal(loadStore(storeFile).autoStartLocal, false);

    // Updating remotes or active target must preserve autoStartLocal=false
    const { entry } = upsertRemote(storeFile, { name: "VPS", url: "https://vps.example.com" });
    setActiveTarget(storeFile, "remote", entry.id);
    assert.equal(loadStore(storeFile).autoStartLocal, false);

    const reEnabled = setAutoStartLocal(storeFile, true);
    assert.equal(reEnabled.autoStartLocal, true);
    assert.equal(loadStore(storeFile).autoStartLocal, true);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
