import assert from "node:assert/strict";
import fs from "node:fs";
import { createRequire } from "node:module";
import os from "node:os";
import path from "node:path";
import test from "node:test";

const require = createRequire(import.meta.url);
const {
  LOCAL_PARTITION,
  LAUNCHER_PARTITION,
  DEFAULT_APPEARANCE,
  getRemotePartitionName,
  loadStore,
  normalizeAppearance,
  normalizePanelUrl,
  removeRemote,
  setActiveTarget,
  setAppearance,
  setAutoStartLocal,
  upsertRemote,
} = require("../connectionsStore");

test("normalizePanelUrl accepts canonical https and loopback http origins and strips trailing slashes", () => {
  assert.equal(normalizePanelUrl("https://mc.example.com/"), "https://mc.example.com");
  assert.equal(normalizePanelUrl("http://127.0.0.1:8000///"), "http://127.0.0.1:8000");
  assert.equal(normalizePanelUrl("https://1.2.3.4:8443"), "https://1.2.3.4:8443");
  assert.equal(normalizePanelUrl("panel.example.com"), "https://panel.example.com");
});

test("normalizePanelUrl defaults bare remote hosts to https:// and loopback hosts to http://", () => {
  assert.equal(normalizePanelUrl("1.2.3.4:8000"), "https://1.2.3.4:8000");
  assert.equal(normalizePanelUrl("192.168.1.10"), "https://192.168.1.10");
  assert.equal(normalizePanelUrl("mc.example.com:8443"), "https://mc.example.com:8443");
  assert.equal(normalizePanelUrl("mc.example.com"), "https://mc.example.com");
  assert.equal(normalizePanelUrl("mc.example.com:443"), "https://mc.example.com");
  assert.equal(normalizePanelUrl("[::1]:8000"), "http://[::1]:8000");
  assert.equal(normalizePanelUrl("localhost:8000"), "http://localhost:8000");
  assert.equal(normalizePanelUrl("localhost"), "http://localhost");
  assert.equal(normalizePanelUrl("127.0.0.1:8000"), "http://127.0.0.1:8000");
});

test("normalizePanelUrl rejects embedded credentials, subpaths, remote cleartext HTTP, and non-http schemes", () => {
  assert.throws(() => normalizePanelUrl(""), /empty/i);
  assert.throws(() => normalizePanelUrl("javascript:alert(1)"), /protocol/i);
  assert.throws(() => normalizePanelUrl("javascript:80"), /protocol/i);
  assert.throws(() => normalizePanelUrl("file:///etc/passwd"), /protocol/i);
  assert.throws(() => normalizePanelUrl("ftp://example.com"), /protocol/i);
  assert.throws(() => normalizePanelUrl("data:text/html,<h1>x</h1>"), /protocol/i);

  // Embedded credentials / userinfo
  assert.throws(() => normalizePanelUrl("https://admin:secret@mc.example.com"), /credentials/i);
  assert.throws(() => normalizePanelUrl("https://admin@mc.example.com"), /credentials/i);
  assert.throws(() => normalizePanelUrl("https://@mc.example.com"), /credentials/i);
  assert.throws(() => normalizePanelUrl("user:pass@mc.example.com"), /credentials/i);

  // Non-root subpaths
  assert.throws(() => normalizePanelUrl("https://mc.example.com/panel"), /subpath/i);
  assert.throws(() => normalizePanelUrl("https://mc.example.com/api/v1"), /subpath/i);

  // Cleartext remote HTTP
  assert.throws(() => normalizePanelUrl("http://mc.example.com"), /https:\/\//i);
  assert.throws(() => normalizePanelUrl("http://1.2.3.4:8000"), /https:\/\//i);
});

test("connections store keeps same-origin duplicate profiles isolated with distinct partition names", () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-desktop-store-dup-"));
  const storeFile = path.join(tmpDir, "connections.json");

  try {
    const first = upsertRemote(storeFile, {
      name: "Admin Profile",
      url: "https://mc.example.org/",
    });
    const second = upsertRemote(storeFile, {
      name: "Viewer Profile",
      url: "https://mc.example.org",
    });

    assert.notEqual(first.entry.id, second.entry.id);
    assert.notEqual(
      getRemotePartitionName(first.entry.id),
      getRemotePartitionName(second.entry.id),
    );
    assert.equal(LOCAL_PARTITION, "persist:local");
    assert.equal(LAUNCHER_PARTITION, "launcher");
    assert.equal(loadStore(storeFile).remotes.length, 2);

    // Updating by explicit ID updates that profile in place
    const updated = upsertRemote(storeFile, {
      id: first.entry.id,
      name: "Admin Renamed",
      url: "https://mc.example.org",
    });
    assert.equal(updated.entry.id, first.entry.id);
    assert.equal(updated.entry.name, "Admin Renamed");
    assert.equal(loadStore(storeFile).remotes.length, 2);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("loadStore reports explicit migrationErrors for legacy invalid persisted remotes without losing valid ones", () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-desktop-store-mig-"));
  const storeFile = path.join(tmpDir, "connections.json");

  try {
    fs.writeFileSync(
      storeFile,
      JSON.stringify({
        lastMode: "remote",
        lastRemoteId: "legacy-http",
        autoStartLocal: true,
        remotes: [
          { id: "legacy-http", name: "Old HTTP VPS", url: "http://legacy.example.com:8000" },
          { id: "legacy-creds", name: "Creds VPS", url: "https://user:pass@creds.example.com" },
          { id: "legacy-path", name: "Subpath VPS", url: "https://sub.example.com/onx" },
          { id: "valid-https", name: "Good VPS", url: "https://good.example.com" },
        ],
      }),
      "utf8",
    );

    const loaded = loadStore(storeFile);
    assert.equal(loaded.remotes.length, 1);
    assert.equal(loaded.remotes[0].id, "valid-https");
    assert.equal(loaded.migrationErrors.length, 3);
    assert.equal(loaded.lastMode, "local");
    assert.equal(loaded.lastRemoteId, null);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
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

test("connections store validates and persists appearance, rejecting invalid values", () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "onx-desktop-appearance-"));
  const storeFile = path.join(tmpDir, "connections.json");

  try {
    assert.deepEqual(DEFAULT_APPEARANCE, { mode: "dark", skin: "graphite", corners: "rounded" });
    assert.deepEqual(loadStore(storeFile).appearance, DEFAULT_APPEARANCE);
    assert.deepEqual(normalizeAppearance(null), DEFAULT_APPEARANCE);
    assert.deepEqual(normalizeAppearance({ skin: "emerald" }), {
      mode: "dark",
      skin: "emerald",
      corners: "rounded",
    });
    assert.deepEqual(
      normalizeAppearance({ mode: "evil", skin: "azure;alert(1)", corners: "round" }),
      DEFAULT_APPEARANCE,
    );

    const saved = setAppearance(storeFile, { mode: "light", skin: "azure", corners: "sharp" });
    assert.deepEqual(saved.appearance, { mode: "light", skin: "azure", corners: "sharp" });
    assert.deepEqual(loadStore(storeFile).appearance, {
      mode: "light",
      skin: "azure",
      corners: "sharp",
    });

    const rejected = setAppearance(storeFile, {
      mode: "system",
      skin: "../evil",
      corners: "round",
    });
    assert.deepEqual(rejected.appearance, DEFAULT_APPEARANCE);

    // Other store operations preserve the validated appearance.
    setAppearance(storeFile, { mode: "light", skin: "crimson", corners: "sharp" });
    upsertRemote(storeFile, { name: "VPS", url: "https://vps.example.com" });
    assert.deepEqual(loadStore(storeFile).appearance, {
      mode: "light",
      skin: "crimson",
      corners: "sharp",
    });

    // Invalid persisted appearance falls back to defaults on load.
    fs.writeFileSync(
      storeFile,
      JSON.stringify({
        lastMode: "local",
        lastRemoteId: null,
        autoStartLocal: true,
        appearance: { mode: "blue", skin: "neon", corners: "round" },
        remotes: [],
      }),
      "utf8",
    );
    assert.deepEqual(loadStore(storeFile).appearance, DEFAULT_APPEARANCE);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
