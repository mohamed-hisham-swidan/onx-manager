"use strict";

const fs = require("node:fs");
const path = require("node:path");

const { isLoopbackHost } = require("./connectionsStore");

const LOCAL_CAPABILITY_HEADER = "X-ONX-Local-Capability";
const LOCAL_CAPABILITY_TOKEN_RE = /^[A-Za-z0-9_-]{43}$/;
const MAX_CAPABILITY_FILE_BYTES = 64;

// Only allow safe minimal clipboard write by default; deny camera/mic/geo/notifications/USB/etc.
const ALLOWED_PERMISSIONS = new Set(["clipboard-sanitized-write"]);

function isAllowedPermission(permission) {
  return typeof permission === "string" && ALLOWED_PERMISSIONS.has(permission);
}

function isSafeExternalHttpUrl(rawUrl) {
  if (typeof rawUrl !== "string" || !rawUrl) return false;
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return false;
    }
    if (parsed.username || parsed.password) {
      return false;
    }
    return true;
  } catch {
    return false;
  }
}

function isSameOrigin(candidateUrl, expectedOriginUrl) {
  if (typeof candidateUrl !== "string" || typeof expectedOriginUrl !== "string") {
    return false;
  }
  if (!candidateUrl || !expectedOriginUrl) return false;
  try {
    const candidate = new URL(candidateUrl);
    const expected = new URL(expectedOriginUrl);
    return candidate.origin !== "null" && candidate.origin === expected.origin;
  } catch {
    return false;
  }
}

/**
 * Strictly validate that a privileged launcher IPC call originated from the exact
 * main frame of the launcher window loaded at LAUNCHER_FILE_URL.
 * Never falls back to top-level webContents.getURL().
 */
function validateLauncherSender(event, { launcherWindow, launcherFileUrl }) {
  if (!launcherWindow || typeof launcherWindow.isDestroyed !== "function" || launcherWindow.isDestroyed()) {
    throw new Error("Unauthorized IPC caller: launcher window is not active.");
  }
  if (!event || event.sender !== launcherWindow.webContents) {
    throw new Error("Unauthorized IPC caller: desktop bridge is restricted to the local launcher window.");
  }
  const frame = event.senderFrame;
  if (!frame || frame !== launcherWindow.webContents.mainFrame) {
    throw new Error("Unauthorized IPC caller: desktop bridge is restricted to the launcher main frame.");
  }
  if (frame.url !== launcherFileUrl) {
    throw new Error("Unauthorized IPC caller: desktop bridge is restricted to the exact local launcher URL.");
  }
}

/**
 * Strictly validate that a panel switch IPC call originated from the exact
 * main frame of the active panel window on its committed canonical origin.
 */
function validatePanelSender(event, { panelWindow, activeTarget }) {
  if (!panelWindow || typeof panelWindow.isDestroyed !== "function" || panelWindow.isDestroyed()) {
    throw new Error("Unauthorized IPC caller: panel window is not active.");
  }
  if (!event || event.sender !== panelWindow.webContents) {
    throw new Error("Unauthorized IPC caller: panel switch is restricted to the active panel window.");
  }
  const frame = event.senderFrame;
  if (!frame || frame !== panelWindow.webContents.mainFrame) {
    throw new Error("Unauthorized IPC caller: panel switch is restricted to the panel main frame.");
  }
  if (!activeTarget || (activeTarget.mode !== "local" && activeTarget.mode !== "remote") || !activeTarget.url) {
    throw new Error("Unauthorized IPC caller: no committed panel target is active.");
  }
  if (!isSameOrigin(frame.url, activeTarget.url)) {
    throw new Error("Unauthorized IPC caller: panel switch origin mismatch.");
  }
}

/**
 * Determine whether a request URL in the dedicated local partition may receive
 * the opt-in X-ONX-Local-Capability header.
 * Strictly bound to the active loopback origin (no cross-origin / redirect inheritance).
 */
function shouldAttachLocalCapability(requestUrl, activeLocalOrigin) {
  if (!requestUrl || !activeLocalOrigin) return false;
  try {
    const expected = new URL(activeLocalOrigin);
    if (expected.protocol !== "http:" || !isLoopbackHost(expected.hostname)) {
      return false;
    }
    return isSameOrigin(requestUrl, expected.origin);
  } catch {
    return false;
  }
}

/**
 * Read the host-private local capability token from
 * <installDir>/backend/config/local-authority/capability if present and valid.
 * Never logs or throws the token value; returns null when absent or unsafe.
 */
function readLocalCapabilityToken(installDir) {
  if (!installDir) return null;
  try {
    const configDir = path.join(installDir, "backend", "config");
    const capDir = path.join(configDir, "local-authority");
    const capFile = path.join(capDir, "capability");

    const cfgStat = fs.lstatSync(configDir);
    if (cfgStat.isSymbolicLink() || !cfgStat.isDirectory()) return null;

    const dirStat = fs.lstatSync(capDir);
    if (dirStat.isSymbolicLink() || !dirStat.isDirectory()) return null;

    const fileStat = fs.lstatSync(capFile);
    if (fileStat.isSymbolicLink() || !fileStat.isFile()) return null;
    if (fileStat.size <= 0 || fileStat.size > MAX_CAPABILITY_FILE_BYTES) return null;

    if (process.platform !== "win32") {
      if ((dirStat.mode & 0o777) !== 0o700) return null;
      if ((fileStat.mode & 0o777) !== 0o600) return null;
      if (typeof process.geteuid === "function") {
        const uid = process.geteuid();
        if (dirStat.uid !== uid || fileStat.uid !== uid) return null;
      }
    }

    const raw = fs.readFileSync(capFile, "ascii").replace(/\r?\n$/, "");
    if (!LOCAL_CAPABILITY_TOKEN_RE.test(raw)) {
      return null;
    }
    return raw;
  } catch {
    return null;
  }
}

module.exports = {
  ALLOWED_PERMISSIONS,
  LOCAL_CAPABILITY_HEADER,
  isAllowedPermission,
  isSameOrigin,
  isSafeExternalHttpUrl,
  readLocalCapabilityToken,
  shouldAttachLocalCapability,
  validateLauncherSender,
  validatePanelSender,
};
