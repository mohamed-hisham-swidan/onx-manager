import { describe, it, expect } from "vitest";

interface NodeFs {
  readFileSync: (path: string, encoding: "utf8") => string;
}

interface NodePath {
  resolve: (...args: string[]) => string;
}

declare const require: (mod: string) => NodeFs & NodePath;
declare const process: { cwd: () => string };
const fs: NodeFs = require("node:fs");
const path: NodePath = require("node:path");

export const SURFACE_TOKENS = [
  "--surface-page",
  "--surface-card",
  "--surface-hover",
  "--surface-active",
  "--surface-elevated",
  "--surface-muted",
] as const;

function parseBlockTokens(cssText: string, selectorPattern: string): Record<string, string> {
  const regex = new RegExp(selectorPattern + "\\s*\\{([^}]+)\\}", "m");
  const match = cssText.match(regex);
  if (!match) {
    throw new Error(`Failed to find CSS block matching: ${selectorPattern}`);
  }
  const block = match[1];
  const tokens: Record<string, string> = {};
  for (const line of block.split("\n")) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("/*")) continue;
    const colonIdx = trimmed.indexOf(":");
    if (colonIdx === -1) continue;
    const prop = trimmed.slice(0, colonIdx).trim();
    let val = trimmed.slice(colonIdx + 1).trim();
    if (val.endsWith(";")) val = val.slice(0, -1).trim();
    tokens[prop] = val;
  }
  return tokens;
}

function parseHexRgb(hex: string): [number, number, number] {
  let clean = hex.replace("#", "").trim();
  if (clean.length === 3) {
    clean = clean.split("").map((c) => c + c).join("");
  }
  const r = parseInt(clean.substring(0, 2), 16);
  const g = parseInt(clean.substring(2, 4), 16);
  const b = parseInt(clean.substring(4, 6), 16);
  return [r, g, b];
}

export function calculateHslSaturation(hex: string): number {
  const [r255, g255, b255] = parseHexRgb(hex);
  const r = r255 / 255;
  const g = g255 / 255;
  const b = b255 / 255;
  const max = Math.max(r, g, b);
  const min = Math.min(r, g, b);
  const delta = max - min;
  if (delta === 0) return 0;
  const l = (max + min) / 2;
  return l > 0.5 ? delta / (2 - 2 * l) : delta / (2 * l);
}

describe("Skin neutrality", () => {
  const cssPath = path.resolve(
    process.cwd().endsWith("frontend") ? "src/index.css" : "frontend/src/index.css",
  );
  const css = fs.readFileSync(cssPath, "utf8");

  const darkSkins = ["graphite", "azure", "emerald", "amethyst", "amber", "crimson"] as const;
  const readSkin = (skin: string, mode: "dark" | "light") => {
    const selector = `\\[data-skin="${skin}"\\]`;
    return parseBlockTokens(css, mode === "dark"
      ? `${selector}\\s*,\\s*${selector}\\[data-mode="dark"\\]\\s*,\\s*${selector}\\.dark`
      : `${selector}\\[data-mode="light"\\]`);
  };

  it.each(darkSkins)("%s dark surfaces stay low-chroma", (skin) => {
    const tokens = readSkin(skin, "dark");
    for (const token of SURFACE_TOKENS) {
      const channels = parseHexRgb(tokens[token]);
      const maxChroma = skin === "graphite" ? 18 : 13;
      expect(Math.max(...channels) - Math.min(...channels), token).toBeLessThanOrEqual(maxChroma);
      expect(Math.max(...channels), token).toBeLessThanOrEqual(56);
    }
  });

  it.each(["emerald", "crimson"])("%s light surfaces stay low-chroma", (skin) => {
    const tokens = readSkin(skin, "light");
    for (const token of SURFACE_TOKENS) {
      const channels = parseHexRgb(tokens[token]);
      expect(Math.max(...channels) - Math.min(...channels), token).toBeLessThanOrEqual(16);
    }
  });

  it.each(["emerald", "crimson"])("%s accents stay muted in both modes", (skin) => {
    for (const mode of ["dark", "light"] as const) {
      const accent = readSkin(skin, mode)["--accent-primary"];
      expect(calculateHslSaturation(accent), mode).toBeLessThan(0.55);
    }
  });

  it.each(["dark", "light"] as const)("Titanium Monolith uses a warm amber accent in %s mode", (mode) => {
    const [r, g, b] = parseHexRgb(readSkin("amber", mode)["--accent-primary"]);
    expect(r).toBeGreaterThan(g);
    expect(g).toBeGreaterThan(b);
  });
});
