import { describe, it, expect } from "vitest";

interface NodeFs {
  readFileSync: (path: string, encoding: "utf8") => string;
  existsSync: (path: string) => boolean;
}

interface NodePath {
  resolve: (...args: string[]) => string;
  join: (...args: string[]) => string;
}

declare const require: (mod: string) => NodeFs & NodePath;
declare const process: { cwd: () => string };
const fs: NodeFs = require("node:fs");
const path: NodePath = require("node:path");

/**
 * WCAG 2.1 AA Contrast Ratio Computation Test (Real CSS Parser)
 *
 * Programmatically computes relative luminance according to the W3C WCAG 2.1 specifications:
 *   L = 0.2126 * R_lin + 0.7152 * G_lin + 0.0722 * B_lin
 * Contrast Ratio = (L_lighter + 0.05) / (L_darker + 0.05)
 *
 * Requirements:
 * - Text contrast >= 4.5:1 (WCAG AA normal text)
 * - Non-text UI boundaries & focus rings >= 3.0:1 (WCAG AA non-text contrast)
 * - Reads real tokens from frontend/src/index.css (no hardcoded palette mock)
 */

export function sRGBtoLinear(channel: number): number {
  const c = channel / 255;
  return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
}

export function parseHexToRgb(hex: string): [number, number, number] {
  if (!hex || typeof hex !== "string") {
    throw new Error(`Unparseable color value: ${hex}`);
  }
  let clean = hex.replace("#", "").trim();
  if (clean.length === 3) {
    clean = clean.split("").map((c) => c + c).join("");
  }
  if (!/^[0-9a-fA-F]{6}$/.test(clean)) {
    throw new Error(`Invalid hex color value: ${hex}`);
  }
  const r = parseInt(clean.substring(0, 2), 16);
  const g = parseInt(clean.substring(2, 4), 16);
  const b = parseInt(clean.substring(4, 6), 16);
  if (isNaN(r) || isNaN(g) || isNaN(b)) {
    throw new Error(`Could not parse RGB channels from hex: ${hex}`);
  }
  return [r, g, b];
}

export function calculateLuminance(hex: string): number {
  const [r, g, b] = parseHexToRgb(hex);
  return 0.2126 * sRGBtoLinear(r) + 0.7152 * sRGBtoLinear(g) + 0.0722 * sRGBtoLinear(b);
}

export function calculateContrastRatio(colorA: string, colorB: string): number {
  const lumA = calculateLuminance(colorA);
  const lumB = calculateLuminance(colorB);
  const lighter = Math.max(lumA, lumB);
  const darker = Math.min(lumA, lumB);
  return (lighter + 0.05) / (darker + 0.05);
}

export interface SkinPalette {
  page: string;
  card: string;
  elevated: string;
  hover: string;
  active: string;
  muted: string;
  textPrimary: string;
  textSecondary: string;
  textMuted: string;
  borderSubtle: string;
  borderDefault: string;
  borderStrong: string;
  borderFocus: string;
  accentPrimary: string;
  accentContrastText: string;
}

/**
 * Explicit exclusion list for decorative tokens per Task 2 requirements.
 */
export const DECORATIVE_EXCLUSIONS = [
  {
    token: "--border-subtle",
    reason: "Purely decorative container/table hairline divider with no state or boundary affordance requirement under WCAG 2.1 SC 1.4.11.",
  },
] as const;

/**
 * Explicit exclusion list for transient surfaces in border contrast evaluation.
 */
export const TRANSIENT_SURFACE_BORDER_EXCLUSIONS = [
  {
    surface: "hover",
    reason: "Transient interactive pointer-hover surface overlay; persistent boundary affordance is defined by base surface state.",
  },
  {
    surface: "active",
    reason: "Transient interactive pressed/active surface state; persistent boundary affordance is defined by base surface state.",
  },
] as const;

export function parseCssBlock(cssText: string, selectorPattern: string): Record<string, string> {
  const regex = new RegExp(selectorPattern + "\\s*\\{([^}]+)\\}", "m");
  const match = cssText.match(regex);
  if (!match) {
    throw new Error(`Failed to parse CSS block matching selector: ${selectorPattern}`);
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

const SELECTOR_PATTERNS = {
  "graphite:dark": '\\[data-skin=["\']graphite["\']\\]\\s*,\\s*\\[data-skin=["\']graphite["\']\\]\\[data-mode=["\']dark["\']\\]\\s*,\\s*\\[data-skin=["\']graphite["\']\\]\\.dark',
  "graphite:light": '\\[data-skin=["\']graphite["\']\\]\\[data-mode=["\']light["\']\\]',
  "azure:dark": '\\[data-skin=["\']azure["\']\\]\\s*,\\s*\\[data-skin=["\']azure["\']\\]\\[data-mode=["\']dark["\']\\]\\s*,\\s*\\[data-skin=["\']azure["\']\\]\\.dark',
  "azure:light": '\\[data-skin=["\']azure["\']\\]\\[data-mode=["\']light["\']\\]',
  "emerald:dark": '\\[data-skin=["\']emerald["\']\\]\\s*,\\s*\\[data-skin=["\']emerald["\']\\]\\[data-mode=["\']dark["\']\\]\\s*,\\s*\\[data-skin=["\']emerald["\']\\]\\.dark',
  "emerald:light": '\\[data-skin=["\']emerald["\']\\]\\[data-mode=["\']light["\']\\]',
  "amethyst:dark": '\\[data-skin=["\']amethyst["\']\\]\\s*,\\s*\\[data-skin=["\']amethyst["\']\\]\\[data-mode=["\']dark["\']\\]\\s*,\\s*\\[data-skin=["\']amethyst["\']\\]\\.dark',
  "amethyst:light": '\\[data-skin=["\']amethyst["\']\\]\\[data-mode=["\']light["\']\\]',
  "amber:dark": '\\[data-skin=["\']amber["\']\\]\\s*,\\s*\\[data-skin=["\']amber["\']\\]\\[data-mode=["\']dark["\']\\]\\s*,\\s*\\[data-skin=["\']amber["\']\\]\\.dark',
  "amber:light": '\\[data-skin=["\']amber["\']\\]\\[data-mode=["\']light["\']\\]',
  "crimson:dark": '\\[data-skin=["\']crimson["\']\\]\\s*,\\s*\\[data-skin=["\']crimson["\']\\]\\[data-mode=["\']dark["\']\\]\\s*,\\s*\\[data-skin=["\']crimson["\']\\]\\.dark',
  "crimson:light": '\\[data-skin=["\']crimson["\']\\]\\[data-mode=["\']light["\']\\]',
} as const;

export const FALLBACK_SELECTOR_PATTERNS = {
  ":root": ":root",
  ".dark": '\\.dark,\\s*\\[data-mode=["\']dark["\']\\]',
} as const;

export function loadPalettesFromCss(cssText: string): Record<keyof typeof SELECTOR_PATTERNS, SkinPalette> {
  const palettes: Partial<Record<keyof typeof SELECTOR_PATTERNS, SkinPalette>> = {};

  for (const [key, pattern] of Object.entries(SELECTOR_PATTERNS)) {
    const rawTokens = parseCssBlock(cssText, pattern);
    const requiredKeys = [
      "--surface-page",
      "--surface-card",
      "--surface-elevated",
      "--surface-hover",
      "--surface-active",
      "--surface-muted",
      "--text-primary",
      "--text-secondary",
      "--text-muted",
      "--border-subtle",
      "--border-default",
      "--border-strong",
      "--border-focus",
      "--accent-primary",
      "--accent-contrast-text",
    ];

    for (const req of requiredKeys) {
      if (!rawTokens[req]) {
        throw new Error(`Missing required token ${req} in CSS block for ${key}`);
      }
    }

    palettes[key as keyof typeof SELECTOR_PATTERNS] = {
      page: rawTokens["--surface-page"],
      card: rawTokens["--surface-card"],
      elevated: rawTokens["--surface-elevated"],
      hover: rawTokens["--surface-hover"],
      active: rawTokens["--surface-active"],
      muted: rawTokens["--surface-muted"],
      textPrimary: rawTokens["--text-primary"],
      textSecondary: rawTokens["--text-secondary"],
      textMuted: rawTokens["--text-muted"],
      borderSubtle: rawTokens["--border-subtle"],
      borderDefault: rawTokens["--border-default"],
      borderStrong: rawTokens["--border-strong"],
      borderFocus: rawTokens["--border-focus"],
      accentPrimary: rawTokens["--accent-primary"],
      accentContrastText: rawTokens["--accent-contrast-text"],
    };
  }

  return palettes as Record<keyof typeof SELECTOR_PATTERNS, SkinPalette>;
}

export function loadFallbackPalettesFromCss(cssText: string): Record<keyof typeof FALLBACK_SELECTOR_PATTERNS, SkinPalette> {
  const palettes: Partial<Record<keyof typeof FALLBACK_SELECTOR_PATTERNS, SkinPalette>> = {};

  for (const [key, pattern] of Object.entries(FALLBACK_SELECTOR_PATTERNS)) {
    const rawTokens = parseCssBlock(cssText, pattern);
    palettes[key as keyof typeof FALLBACK_SELECTOR_PATTERNS] = {
      page: rawTokens["--surface-page"],
      card: rawTokens["--surface-card"],
      elevated: rawTokens["--surface-elevated"],
      hover: rawTokens["--surface-hover"],
      active: rawTokens["--surface-active"],
      muted: rawTokens["--surface-muted"],
      textPrimary: rawTokens["--text-primary"],
      textSecondary: rawTokens["--text-secondary"],
      textMuted: rawTokens["--text-muted"],
      borderSubtle: rawTokens["--border-subtle"],
      borderDefault: rawTokens["--border-default"],
      borderStrong: rawTokens["--border-strong"],
      borderFocus: rawTokens["--border-focus"],
      accentPrimary: rawTokens["--accent-primary"],
      accentContrastText: rawTokens["--accent-contrast-text"],
    };
  }

  return palettes as Record<keyof typeof FALLBACK_SELECTOR_PATTERNS, SkinPalette>;
}

export function checkPaletteViolations(
  skinKey: string,
  palette: SkinPalette,
  options?: { ignorePairs?: Set<string> },
): string[] {
  const violations: string[] = [];
  const surfaces = [
    { name: "page", hex: palette.page },
    { name: "card", hex: palette.card },
    { name: "elevated", hex: palette.elevated },
    { name: "hover", hex: palette.hover },
    { name: "active", hex: palette.active },
    { name: "muted", hex: palette.muted },
  ];
  const texts = [
    { name: "textPrimary", hex: palette.textPrimary },
    { name: "textSecondary", hex: palette.textSecondary },
    { name: "textMuted", hex: palette.textMuted },
  ];

  // 1. Text contrast (>= 4.5:1) on EVERY surface
  for (const text of texts) {
    for (const surface of surfaces) {
      const pairId = `${skinKey}:${text.name}:${surface.name}`;
      if (options?.ignorePairs?.has(pairId)) continue;
      const ratio = calculateContrastRatio(text.hex, surface.hex);
      if (ratio < 4.5) {
        violations.push(
          `${skinKey}: ${text.name} (${text.hex}) on ${surface.name} (${surface.hex}) ratio ${ratio.toFixed(2)}:1 < 4.5:1`,
        );
      }
    }
  }

  // 2. Borders (>= 3.0:1) on page, card, elevated, and muted
  // Note: hover and active are transient interactive states and explicitly excluded (see TRANSIENT_SURFACE_BORDER_EXCLUSIONS).
  const borders = [
    { name: "borderDefault", hex: palette.borderDefault },
    { name: "borderStrong", hex: palette.borderStrong },
    { name: "borderFocus", hex: palette.borderFocus },
  ];
  const boundarySurfaces = [
    { name: "page", hex: palette.page },
    { name: "card", hex: palette.card },
    { name: "elevated", hex: palette.elevated },
    { name: "muted", hex: palette.muted },
  ];

  for (const border of borders) {
    for (const surface of boundarySurfaces) {
      const ratio = calculateContrastRatio(border.hex, surface.hex);
      if (ratio < 3.0) {
        violations.push(
          `${skinKey}: ${border.name} (${border.hex}) on ${surface.name} (${surface.hex}) ratio ${ratio.toFixed(2)}:1 < 3.0:1`,
        );
      }
    }
  }

  // 3. Accent text on accent background (>= 4.5:1)
  const accentRatio = calculateContrastRatio(palette.accentContrastText, palette.accentPrimary);
  if (accentRatio < 4.5) {
    violations.push(
      `${skinKey}: accent text (${palette.accentContrastText}) on accent bg (${palette.accentPrimary}) ratio ${accentRatio.toFixed(2)}:1 < 4.5:1`,
    );
  }

  // 4. Dark mode surface ladder strictly increasing
  if (skinKey.endsWith(":dark")) {
    const lumPage = calculateLuminance(palette.page);
    const lumCard = calculateLuminance(palette.card);
    const lumElevated = calculateLuminance(palette.elevated);

    if (!(lumPage < lumCard && lumCard < lumElevated)) {
      violations.push(
        `${skinKey}: dark mode surface ladder violation: page (${lumPage.toFixed(4)}) < card (${lumCard.toFixed(4)}) < elevated (${lumElevated.toFixed(4)})`,
      );
    }
    if (palette.page === "#000000" || palette.page === "#000") {
      violations.push(`${skinKey}: page surface must not be pure #000000`);
    }
    if (palette.textPrimary.toLowerCase() === "#ffffff" || palette.textPrimary.toLowerCase() === "#fff") {
      violations.push(`${skinKey}: textPrimary must not be pure #ffffff in dark mode`);
    }
  }

  return violations;
}

describe("WCAG 2.1 AA Contrast Computation (Real CSS Parser - Task 2)", () => {
  const cssPath = path.resolve(process.cwd(), "src/index.css");
  const cssContent = fs.readFileSync(cssPath, "utf8");
  const palettes = loadPalettesFromCss(cssContent);

  it("parses all 12 skin/mode combinations from index.css with 100% required tokens", () => {
    expect(Object.keys(palettes)).toEqual([
      "graphite:dark",
      "graphite:light",
      "azure:dark",
      "azure:light",
      "emerald:dark",
      "emerald:light",
      "amethyst:dark",
      "amethyst:light",
      "amber:dark",
      "amber:light",
      "crimson:dark",
      "crimson:light",
    ]);
  });

  it("documents explicit decorative token exclusion for border-subtle", () => {
    expect(DECORATIVE_EXCLUSIONS).toHaveLength(1);
    expect(DECORATIVE_EXCLUSIONS[0].token).toBe("--border-subtle");
    expect(DECORATIVE_EXCLUSIONS[0].reason).toContain("decorative");
  });

  it("enforces UI boundary and focus borders >= 3.0:1 on page, card, elevated, and muted across all palettes", () => {
    for (const [key, palette] of Object.entries(palettes)) {
      const borders = [
        { name: "borderDefault", hex: palette.borderDefault },
        { name: "borderStrong", hex: palette.borderStrong },
        { name: "borderFocus", hex: palette.borderFocus },
      ];
      const boundarySurfaces = [
        { name: "page", hex: palette.page },
        { name: "card", hex: palette.card },
        { name: "elevated", hex: palette.elevated },
        { name: "muted", hex: palette.muted },
      ];
      for (const border of borders) {
        for (const surface of boundarySurfaces) {
          const ratio = calculateContrastRatio(border.hex, surface.hex);
          expect(ratio, `${key} ${border.name} on ${surface.name}`).toBeGreaterThanOrEqual(3.0);
        }
      }
    }
  });

  it("enforces accent contrast text on accent primary >= 4.5:1 across all palettes", () => {
    for (const [key, palette] of Object.entries(palettes)) {
      const ratio = calculateContrastRatio(palette.accentContrastText, palette.accentPrimary);
      expect(ratio, `${key} accent contrast`).toBeGreaterThanOrEqual(4.5);
    }
  });

  it("enforces strictly increasing surface ladder in dark mode (page < card < elevated)", () => {
    for (const darkKey of [
      "graphite:dark",
      "azure:dark",
      "emerald:dark",
      "amethyst:dark",
      "amber:dark",
      "crimson:dark",
    ] as const) {
      const pal = palettes[darkKey];
      const lumPage = calculateLuminance(pal.page);
      const lumCard = calculateLuminance(pal.card);
      const lumElevated = calculateLuminance(pal.elevated);

      expect(lumPage, `${darkKey} page < card`).toBeLessThan(lumCard);
      expect(lumCard, `${darkKey} card < elevated`).toBeLessThan(lumElevated);
      expect(pal.page).not.toBe("#000000");
      expect(pal.textPrimary.toLowerCase()).not.toBe("#ffffff");
    }
  });

  it("enforces textPrimary, textSecondary, and textMuted >= 4.5:1 on ALL 6 surfaces across all palettes (Task 3 fix)", () => {
    for (const [key, palette] of Object.entries(palettes)) {
      const surfaces = [
        { name: "page", hex: palette.page },
        { name: "card", hex: palette.card },
        { name: "elevated", hex: palette.elevated },
        { name: "hover", hex: palette.hover },
        { name: "active", hex: palette.active },
        { name: "muted", hex: palette.muted },
      ];
      for (const surface of surfaces) {
        expect(
          calculateContrastRatio(palette.textPrimary, surface.hex),
          `${key} textPrimary on ${surface.name}`,
        ).toBeGreaterThanOrEqual(4.5);
        expect(
          calculateContrastRatio(palette.textSecondary, surface.hex),
          `${key} textSecondary on ${surface.name}`,
        ).toBeGreaterThanOrEqual(4.5);
        expect(
          calculateContrastRatio(palette.textMuted, surface.hex),
          `${key} textMuted on ${surface.name}`,
        ).toBeGreaterThanOrEqual(4.5);
      }
    }
  });

  it("enforces zero contrast violations across all palettes using checkPaletteViolations", () => {
    for (const [key, palette] of Object.entries(palettes)) {
      const violations = checkPaletteViolations(key, palette);
      expect(violations, `${key} had contrast violations:\n${violations.join("\n")}`).toEqual([]);
    }
  });

  it("mutation self-check: reports violation when a token is mutated to a failing value", () => {
    const testPalette = { ...palettes["azure:dark"] };
    // Mutate textPrimary to match card background exactly (1:1 ratio)
    testPalette.textPrimary = testPalette.card;

    const violations = checkPaletteViolations("azure:dark", testPalette);
    expect(violations.length).toBeGreaterThan(0);
    expect(violations.some((v) => v.includes("textPrimary"))).toBe(true);
  });

  it("mutation self-check: reports violation when border-default on elevated is mutated to failing contrast", () => {
    const testPalette = { ...palettes["graphite:dark"] };
    // Mutate borderDefault to a low-contrast value close to elevated (#262626)
    testPalette.borderDefault = "#2c2c2c";

    const violations = checkPaletteViolations("graphite:dark", testPalette);
    expect(violations.length).toBeGreaterThan(0);
    expect(violations.some((v) => v.includes("borderDefault") && v.includes("elevated"))).toBe(true);
  });

  describe("Fallback Blocks (:root and .dark)", () => {
    const fallbackPalettes = loadFallbackPalettesFromCss(cssContent);

    it("parses legacy .dark and :root fallback blocks with all required tokens", () => {
      expect(Object.keys(fallbackPalettes)).toEqual([":root", ".dark"]);
      expect(fallbackPalettes[":root"].textPrimary).toBe("#0f172a");
      expect(fallbackPalettes[".dark"].textPrimary).toBe("#f8fafc");
    });

    it("enforces textPrimary and textSecondary >= 4.5:1 across surfaces in legacy fallback blocks", () => {
      for (const [key, pal] of Object.entries(fallbackPalettes)) {
        const baseSurfaces = [
          { name: "page", hex: pal.page },
          { name: "card", hex: pal.card },
          { name: "elevated", hex: pal.elevated },
          { name: "muted", hex: pal.muted },
        ];
        for (const surface of baseSurfaces) {
          expect(
            calculateContrastRatio(pal.textPrimary, surface.hex),
            `${key} textPrimary on ${surface.name}`,
          ).toBeGreaterThanOrEqual(4.5);
          expect(
            calculateContrastRatio(pal.textSecondary, surface.hex),
            `${key} textSecondary on ${surface.name}`,
          ).toBeGreaterThanOrEqual(4.5);
        }
      }
    });

    it("enforces textMuted >= 4.5:1 on base surfaces including muted in legacy fallback blocks", () => {
      for (const [key, pal] of Object.entries(fallbackPalettes)) {
        const baseSurfaces = [
          { name: "page", hex: pal.page },
          { name: "card", hex: pal.card },
          { name: "elevated", hex: pal.elevated },
          { name: "muted", hex: pal.muted },
        ];
        for (const surface of baseSurfaces) {
          expect(
            calculateContrastRatio(pal.textMuted, surface.hex),
            `${key} textMuted on ${surface.name}`,
          ).toBeGreaterThanOrEqual(4.5);
        }
      }
    });

    it("enforces borderFocus >= 3.0:1 across base surfaces in legacy fallback blocks", () => {
      for (const [key, pal] of Object.entries(fallbackPalettes)) {
        const baseSurfaces = [
          { name: "page", hex: pal.page },
          { name: "card", hex: pal.card },
          { name: "elevated", hex: pal.elevated },
        ];
        for (const surface of baseSurfaces) {
          expect(
            calculateContrastRatio(pal.borderFocus, surface.hex),
            `${key} borderFocus on ${surface.name}`,
          ).toBeGreaterThanOrEqual(3.0);
        }
      }
    });

    it("mutation self-check: fails if textPrimary in :root is degraded", () => {
      const degraded = { ...fallbackPalettes[":root"], textPrimary: "#e2e8f0" };
      expect(calculateContrastRatio(degraded.textPrimary, degraded.card)).toBeLessThan(4.5);
    });

    it("mutation self-check: fails if textMuted in .dark is degraded below 4.5:1 on card", () => {
      const degraded = { ...fallbackPalettes[".dark"], textMuted: "#1e293b" };
      expect(calculateContrastRatio(degraded.textMuted, degraded.card)).toBeLessThan(4.5);
    });

    it("verifies global CSS variable aliases --bg-canvas and --bg-surface are defined in :root", () => {
      const rootTokens = parseCssBlock(cssContent, ":root");
      expect(rootTokens["--bg-canvas"]).toBe("var(--surface-page)");
      expect(rootTokens["--bg-surface"]).toBe("var(--surface-card)");
    });
  });

  describe("Wave 2b Hardening: Hover/Active States, Accent Overrides, Danger Solid & Checkbox", () => {
    it("enforces default accent text and button states >= 4.5:1 across all 12 skin/mode palettes", () => {
      for (const [key, pattern] of Object.entries(SELECTOR_PATTERNS)) {
        const raw = parseCssBlock(cssContent, pattern);
        const contrastText = raw["--accent-contrast-text"];
        expect(
          calculateContrastRatio(contrastText, raw["--accent-hover"]),
          `${key} accent-hover`,
        ).toBeGreaterThanOrEqual(4.5);
        expect(
          calculateContrastRatio(contrastText, raw["--accent-active"]),
          `${key} accent-active`,
        ).toBeGreaterThanOrEqual(4.5);
        for (const surface of ["page", "card", "elevated", "muted"]) {
          for (const token of ["--text-accent", "--status-info"]) {
            expect(
              calculateContrastRatio(raw[token], raw[`--surface-${surface}`]),
              `${key} ${token} on ${surface}`,
            ).toBeGreaterThanOrEqual(4.5);
          }
        }
      }
    });

    it("checks accent overrides against every skin and mode, including descendant scopes", () => {
      for (const accent of ["blue", "emerald", "violet", "amber", "rose", "cyan"]) {
        const basePattern = `\\[data-skin\\]\\.dark\\[data-accent="${accent}"\\]`;
        const darkPattern = `\\[data-skin\\]\\[data-mode="dark"\\]\\[data-accent="${accent}"\\]`;
        const base = parseCssBlock(cssContent, basePattern);
        const dark = { ...base, ...parseCssBlock(cssContent, darkPattern) };

        for (const [key, palette] of Object.entries(palettes)) {
          const tokens = key.endsWith(":dark") ? dark : base;
          const label = `${key} / ${accent}`;
          for (const state of ["primary", "hover", "active"]) {
            expect(
              calculateContrastRatio(tokens["--accent-contrast-text"], tokens[`--accent-${state}`]),
              `${label} button ${state}`,
            ).toBeGreaterThanOrEqual(4.5);
          }
          for (const surface of ["page", "card", "elevated", "muted"] as const) {
            expect(
              calculateContrastRatio(tokens["--border-focus"], palette[surface]),
              `${label} focus on ${surface}`,
            ).toBeGreaterThanOrEqual(3);
            for (const token of ["--text-accent", "--status-info"]) {
              expect(
                calculateContrastRatio(tokens[token], palette[surface]),
                `${label} ${token} on ${surface}`,
              ).toBeGreaterThanOrEqual(4.5);
            }
          }
        }
      }
    });

    it("enforces danger solid button white ink >= 4.5:1 in both :root and .dark", () => {
      for (const [key, pattern] of Object.entries(FALLBACK_SELECTOR_PATTERNS)) {
        const raw = parseCssBlock(cssContent, pattern);
        expect(
          calculateContrastRatio("#ffffff", raw["--status-danger-solid"]),
          `${key} danger-solid white ink`,
        ).toBeGreaterThanOrEqual(4.5);
        expect(
          calculateContrastRatio("#ffffff", raw["--status-danger-solid-hover"]),
          `${key} danger-solid-hover white ink`,
        ).toBeGreaterThanOrEqual(4.5);
      }
    });

    it("derives status-info tint/border via color-mix and uses accessible checkbox border & radius token", () => {
      const rootTokens = parseCssBlock(cssContent, ":root");
      expect(rootTokens["--status-info-bg"]).toContain("color-mix(");
      expect(rootTokens["--status-info-border"]).toContain("color-mix(");

      const checkboxBlock = parseCssBlock(cssContent, "\\.onx-checkbox");
      expect(checkboxBlock["border-radius"]).toBe("var(--radius-sm)");

      const lightCheckbox = parseCssBlock(cssContent, '\\[data-mode="light"\\]\\s*\\.onx-checkbox');
      expect(lightCheckbox["border-color"]).toBe("var(--border-default)");
    });
  });
});
