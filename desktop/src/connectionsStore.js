"use strict";

const fs = require("node:fs");
const net = require("node:net");
const path = require("node:path");
const crypto = require("node:crypto");

const LOCAL_PARTITION = "persist:local";
const LAUNCHER_PARTITION = "launcher";

const BLOCKED_OPAQUE_SCHEMES = new Set([
  "javascript",
  "vbscript",
  "data",
  "file",
  "ftp",
  "mailto",
  "about",
  "blob",
  "tel",
]);

function isLoopbackHost(hostname) {
  if (typeof hostname !== "string" || !hostname) return false;
  const lowered = hostname.trim().toLowerCase();
  if (lowered === "localhost" || lowered === "::1" || lowered === "[::1]") {
    return true;
  }
  if (net.isIPv4(lowered)) {
    return lowered.startsWith("127.");
  }
  return false;
}

function hasExplicitScheme(input) {
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(input)) {
    return true;
  }
  const colonMatch = /^([a-zA-Z][a-zA-Z0-9+.-]*):(.*)$/.exec(input);
  if (!colonMatch) {
    return false;
  }
  const prefix = colonMatch[1].toLowerCase();
  const rest = colonMatch[2];
  if (BLOCKED_OPAQUE_SCHEMES.has(prefix)) {
    return true;
  }
  // Treat "host:port[/...]" or "user:pass@host" as schemeless rather than an opaque URL scheme.
  if (/^\d{1,5}(?:[/?#]|$)/.test(rest)) {
    return false;
  }
  const firstSep = rest.search(/[/?#]/);
  const authorityPart = firstSep >= 0 ? rest.slice(0, firstSep) : rest;
  if (authorityPart.includes("@")) {
    return false;
  }
  return true;
}

function chooseDefaultScheme(schemelessInput) {
  let probe;
  try {
    probe = new URL(`https://${schemelessInput}`);
  } catch {
    return "https://";
  }
  if (isLoopbackHost(probe.hostname)) {
    return "http://";
  }
  return "https://";
}

function hasRawUserinfo(urlWithScheme) {
  const afterSchemeIdx = urlWithScheme.indexOf("://");
  if (afterSchemeIdx < 0) return false;
  const rest = urlWithScheme.slice(afterSchemeIdx + 3);
  const authorityEnd = rest.search(/[/?#]/);
  const authority = authorityEnd >= 0 ? rest.slice(0, authorityEnd) : rest;
  return authority.includes("@");
}

function getRemotePartitionName(profileId) {
  if (typeof profileId !== "string" || !profileId.trim()) {
    throw new Error("Remote profile ID must be a non-empty string.");
  }
  const safeId = profileId.trim().replace(/[^a-zA-Z0-9_-]/g, "_");
  return `persist:remote-${safeId}`;
}

const APPEARANCE_MODES = Object.freeze(["dark", "light"]);
const APPEARANCE_SKINS = Object.freeze([
  "graphite",
  "azure",
  "emerald",
  "amethyst",
  "amber",
  "crimson",
]);
const APPEARANCE_CORNERS = Object.freeze(["rounded", "sharp"]);
const DEFAULT_APPEARANCE = Object.freeze({
  mode: "dark",
  skin: "graphite",
  corners: "rounded",
});

function normalizeAppearance(raw) {
  const source = raw && typeof raw === "object" ? raw : {};
  return {
    mode: APPEARANCE_MODES.includes(source.mode) ? source.mode : DEFAULT_APPEARANCE.mode,
    skin: APPEARANCE_SKINS.includes(source.skin) ? source.skin : DEFAULT_APPEARANCE.skin,
    corners: APPEARANCE_CORNERS.includes(source.corners)
      ? source.corners
      : DEFAULT_APPEARANCE.corners,
  };
}

const DEFAULT_STATE = Object.freeze({
  lastMode: "local",
  lastRemoteId: null,
  autoStartLocal: true,
  appearance: Object.freeze({ ...DEFAULT_APPEARANCE }),
  remotes: [],
  migrationErrors: [],
});

function defaultStore() {
  return {
    ...DEFAULT_STATE,
    appearance: { ...DEFAULT_APPEARANCE },
    remotes: [],
    migrationErrors: [],
  };
}

/**
 * Validate and normalize an ONX Manager HTTP/HTTPS connection URL.
 *
 * Security invariants:
 * - Rejects non-HTTP(S) schemes, empty strings, and malformed URLs.
 * - Rejects embedded credentials/userinfo (user:pass@host or @host).
 * - Rejects non-root subpaths (panel must be a canonical origin).
 * - Defaults bare remote hostnames to https:// and rejects cleartext http://
 *   for non-loopback remote hosts.
 */
function normalizePanelUrl(rawUrl) {
  if (typeof rawUrl !== "string") {
    throw new Error("Connection URL must be a string.");
  }
  const trimmed = rawUrl.trim();
  if (!trimmed) {
    throw new Error("Connection URL cannot be empty.");
  }
  const withScheme = hasExplicitScheme(trimmed)
    ? trimmed
    : `${chooseDefaultScheme(trimmed)}${trimmed}`;

  if (hasRawUserinfo(withScheme)) {
    throw new Error("Connection URL must not contain embedded credentials (username or password).");
  }

  let parsed;
  try {
    parsed = new URL(withScheme);
  } catch {
    throw new Error("Invalid connection URL. Enter the panel origin only.");
  }

  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error(`Unsupported URL protocol '${parsed.protocol}'. Use https:// (or http:// for local loopback).`);
  }
  if (!parsed.hostname) {
    throw new Error("Connection URL must include a hostname.");
  }
  if (parsed.username || parsed.password) {
    throw new Error("Connection URL must not contain embedded credentials (username or password).");
  }
  if (parsed.pathname && parsed.pathname !== "/" && !/^\/+$/.test(parsed.pathname)) {
    throw new Error(
      "Connection URL must be a root panel origin without a subpath.",
    );
  }
  if (parsed.search || parsed.hash) {
    throw new Error("Enter the panel origin without a query or fragment.");
  }
  if (parsed.protocol === "http:" && !isLoopbackHost(parsed.hostname)) {
    throw new Error(
      "Remote panels must use https:// (cleartext http:// is only permitted for local loopback addresses).",
    );
  }

  return parsed.origin;
}

function loadStore(filePath) {
  try {
    if (!fs.existsSync(filePath)) {
      return defaultStore();
    }
    const raw = JSON.parse(fs.readFileSync(filePath, "utf8"));
    if (!raw || typeof raw !== "object") {
      return defaultStore();
    }
    const remotes = [];
    const migrationErrors = [];
    if (Array.isArray(raw.remotes)) {
      for (const item of raw.remotes) {
        if (!item || typeof item.url !== "string" || typeof item.name !== "string") {
          continue;
        }
        try {
          const normalizedUrl = normalizePanelUrl(item.url);
          remotes.push({
            id: String(item.id || crypto.randomUUID()),
            name: String(item.name).trim() || normalizedUrl,
            url: normalizedUrl,
            lastUsedAt: item.lastUsedAt || null,
          });
        } catch (err) {
          migrationErrors.push({
            id: item.id ? String(item.id) : null,
            name: "Saved panel",
            error: err instanceof Error ? err.message : String(err),
          });
        }
      }
    }
    const validIds = new Set(remotes.map((r) => r.id));
    const rawLastRemoteId = raw.lastRemoteId ? String(raw.lastRemoteId) : null;
    const lastRemoteId = rawLastRemoteId && validIds.has(rawLastRemoteId) ? rawLastRemoteId : null;
    const lastMode = raw.lastMode === "remote" && lastRemoteId ? "remote" : "local";

    return {
      lastMode,
      lastRemoteId,
      autoStartLocal: raw.autoStartLocal !== false,
      appearance: normalizeAppearance(raw.appearance),
      remotes,
      migrationErrors,
    };
  } catch {
    return defaultStore();
  }
}

function saveStore(filePath, state) {
  const dir = path.dirname(filePath);
  fs.mkdirSync(dir, { recursive: true });
  const persisted = {
    lastMode: state.lastMode === "remote" ? "remote" : "local",
    lastRemoteId: state.lastRemoteId || null,
    autoStartLocal: state.autoStartLocal !== false,
    appearance: normalizeAppearance(state.appearance),
    remotes: Array.isArray(state.remotes) ? state.remotes : [],
  };
  const tmpPath = `${filePath}.tmp.${process.pid}.${crypto.randomBytes(4).toString("hex")}`;
  fs.writeFileSync(tmpPath, JSON.stringify(persisted, null, 2), { encoding: "utf8", mode: 0o600 });
  fs.renameSync(tmpPath, filePath);
  return {
    ...persisted,
    migrationErrors: Array.isArray(state.migrationErrors) ? state.migrationErrors : [],
  };
}

function upsertRemote(filePath, { id, name, url }) {
  const normalizedUrl = normalizePanelUrl(url);
  const displayName = (name && String(name).trim()) || new URL(normalizedUrl).host;
  const store = loadStore(filePath);
  const now = new Date().toISOString();

  // Match strictly by immutable profile ID so same-origin duplicate profiles stay isolated.
  let target = id ? store.remotes.find((r) => r.id === id) : null;

  if (target) {
    target.name = displayName;
    target.url = normalizedUrl;
    target.lastUsedAt = now;
  } else {
    target = {
      id: id || crypto.randomUUID(),
      name: displayName,
      url: normalizedUrl,
      lastUsedAt: now,
    };
    store.remotes.unshift(target);
  }

  const saved = saveStore(filePath, store);
  return { store: saved, entry: target };
}

function removeRemote(filePath, remoteId) {
  const store = loadStore(filePath);
  store.remotes = store.remotes.filter((r) => r.id !== remoteId);
  if (store.lastRemoteId === remoteId) {
    store.lastRemoteId = null;
    if (store.lastMode === "remote") {
      store.lastMode = "local";
    }
  }
  return saveStore(filePath, store);
}

function setActiveTarget(filePath, mode, remoteId = null) {
  const store = loadStore(filePath);
  store.lastMode = mode === "remote" ? "remote" : "local";
  store.lastRemoteId = mode === "remote" ? remoteId : null;
  if (remoteId) {
    const entry = store.remotes.find((r) => r.id === remoteId);
    if (entry) {
      entry.lastUsedAt = new Date().toISOString();
    }
  }
  return saveStore(filePath, store);
}

function setAutoStartLocal(filePath, enabled) {
  const store = loadStore(filePath);
  store.autoStartLocal = Boolean(enabled);
  return saveStore(filePath, store);
}

function setAppearance(filePath, appearance) {
  const store = loadStore(filePath);
  store.appearance = normalizeAppearance(appearance);
  return saveStore(filePath, store);
}

module.exports = {
  LOCAL_PARTITION,
  LAUNCHER_PARTITION,
  APPEARANCE_MODES,
  APPEARANCE_SKINS,
  APPEARANCE_CORNERS,
  DEFAULT_APPEARANCE,
  normalizeAppearance,
  getRemotePartitionName,
  isLoopbackHost,
  normalizePanelUrl,
  loadStore,
  saveStore,
  upsertRemote,
  removeRemote,
  setActiveTarget,
  setAutoStartLocal,
  setAppearance,
};
