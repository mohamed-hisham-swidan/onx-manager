import type { PluginResponse } from "@/types";

export const CUSTOM_MOD_ICONS_STORAGE_KEY = "onx_custom_mod_icons_v1";
export const MAX_CUSTOM_MOD_ICONS = 200;
export const MAX_CUSTOM_ICON_FILE_BYTES = 5 * 1024 * 1024;

const ALLOWED_RASTER_MIME_TYPES = new Set([
  "image/png",
  "image/jpeg",
  "image/webp",
  "image/gif",
]);
const ALLOWED_RASTER_EXTENSIONS = /\.(png|jpe?g|webp|gif)$/i;

export function buildCustomModIconKey(
  serverId: string,
  mod: Pick<PluginResponse, "filename" | "mod_id" | "plugin_id">,
): string {
  const normalizedFilename = mod.filename
    ? mod.filename.replace(/\.disabled$/i, "").trim()
    : "";
  const identifier = normalizedFilename || (mod.mod_id || "").trim() || mod.plugin_id;
  return serverId ? `${serverId}:${identifier}` : identifier;
}

export function loadCustomModIcons(): Record<string, string> {
  try {
    const raw = localStorage.getItem(CUSTOM_MOD_ICONS_STORAGE_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return {};
    }
    const clean: Record<string, string> = {};
    for (const [k, v] of Object.entries(parsed)) {
      if (typeof k === "string" && typeof v === "string" && v.startsWith("data:image/")) {
        clean[k] = v;
      }
    }
    return clean;
  } catch {
    return {};
  }
}

function persistCustomModIcons(map: Record<string, string>): Record<string, string> {
  const entries = Object.entries(map);
  const trimmed =
    entries.length > MAX_CUSTOM_MOD_ICONS
      ? entries.slice(entries.length - MAX_CUSTOM_MOD_ICONS)
      : entries;

  let current = trimmed;
  while (current.length > 0) {
    const obj = Object.fromEntries(current);
    try {
      localStorage.setItem(CUSTOM_MOD_ICONS_STORAGE_KEY, JSON.stringify(obj));
      return obj;
    } catch {
      // QuotaExceededError or storage limit: evict oldest entry and retry
      current = current.slice(1);
    }
  }

  try {
    localStorage.setItem(CUSTOM_MOD_ICONS_STORAGE_KEY, "{}");
  } catch {
    // Ignore when storage is completely unavailable
  }
  return {};
}

export function saveCustomModIcon(
  modKey: string,
  dataUrl: string,
): Record<string, string> {
  if (!modKey || !dataUrl.startsWith("data:image/")) {
    return loadCustomModIcons();
  }
  const existing = loadCustomModIcons();
  // Re-insert so the updated key moves to the newest position
  const next: Record<string, string> = {};
  for (const [k, v] of Object.entries(existing)) {
    if (k !== modKey) {
      next[k] = v;
    }
  }
  next[modKey] = dataUrl;
  return persistCustomModIcons(next);
}

export function removeCustomModIcon(modKey: string): Record<string, string> {
  const existing = loadCustomModIcons();
  if (!(modKey in existing)) {
    return existing;
  }
  const next = { ...existing };
  delete next[modKey];
  return persistCustomModIcons(next);
}

function readFileAsDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === "string") {
        resolve(reader.result);
      } else {
        reject(new Error("Could not read image file."));
      }
    };
    reader.onerror = () => reject(new Error("Could not read image file."));
    reader.readAsDataURL(file);
  });
}

export async function resizeImageFileToDataUrl(file: File, size = 64): Promise<string> {
  if (!file || file.size <= 0) {
    throw new Error("Selected icon file is empty.");
  }
  if (file.size > MAX_CUSTOM_ICON_FILE_BYTES) {
    throw new Error("Icon image must be 5 MB or smaller.");
  }

  const mime = (file.type || "").toLowerCase();
  if (mime) {
    if (!ALLOWED_RASTER_MIME_TYPES.has(mime)) {
      throw new Error("Only PNG, JPEG, WebP, or GIF images are supported.");
    }
  } else if (!ALLOWED_RASTER_EXTENSIONS.test(file.name)) {
    throw new Error("Only PNG, JPEG, WebP, or GIF images are supported.");
  }

  const hasObjectUrl =
    typeof URL !== "undefined" && typeof URL.createObjectURL === "function";
  const srcUrl = hasObjectUrl
    ? URL.createObjectURL(file)
    : await readFileAsDataUrl(file);

  try {
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const image = new Image();
      image.onload = () => resolve(image);
      image.onerror = () => reject(new Error("Failed to decode image file."));
      image.src = srcUrl;
    });

    const canvas = document.createElement("canvas");
    canvas.width = size;
    canvas.height = size;
    const ctx = canvas.getContext("2d");
    if (!ctx) {
      throw new Error("Canvas 2D context is unavailable.");
    }
    ctx.clearRect(0, 0, size, size);
    ctx.drawImage(img, 0, 0, size, size);

    const webpUrl = canvas.toDataURL("image/webp", 0.9);
    if (webpUrl.startsWith("data:image/webp")) {
      return webpUrl;
    }
    return canvas.toDataURL("image/png");
  } finally {
    if (hasObjectUrl) {
      URL.revokeObjectURL(srcUrl);
    }
  }
}
