export const THEME_KEY = "onx_theme";
export const SKIN_KEY = "onx_skin";
export const ACCENT_KEY = "onx_accent";
export const CORNER_STYLE_KEY = "onx_corner_style";

export type Theme = "light" | "dark";
export type Skin = "graphite" | "azure" | "emerald" | "amethyst" | "amber" | "crimson";
export type ThemeSkin = Skin;
export type AccentColor = "theme" | "blue" | "emerald" | "violet" | "amber" | "rose" | "cyan";
export type CornerStyle = "rounded" | "sharp";

export const DEFAULT_THEME: Theme = "dark";
export const DEFAULT_SKIN: Skin = "graphite";
export const DEFAULT_ACCENT: AccentColor = "theme";
export const DEFAULT_CORNER_STYLE: CornerStyle = "rounded";

export interface ThemeSkinDefinition {
  id: Skin;
  name: string;
  tagline: string;
  accentColor: string;
  lightAccentColor: string;
}

export const THEME_SKINS: ThemeSkinDefinition[] = [
  {
    id: "graphite",
    name: "Obsidian Graphite",
    tagline: "Neutral charcoal & cobalt",
    accentColor: "rgb(37, 99, 235)",
    lightAccentColor: "rgb(37, 99, 235)",
  },
  {
    id: "azure",
    name: "Midnight Nord",
    tagline: "Slate charcoal & muted sky blue",
    accentColor: "rgb(127, 170, 209)",
    lightAccentColor: "rgb(3, 105, 161)",
  },
  {
    id: "emerald",
    name: "Cyber Matrix",
    tagline: "Neutral obsidian & jade",
    accentColor: "rgb(108, 177, 154)",
    lightAccentColor: "rgb(45, 119, 109)",
  },
  {
    id: "amethyst",
    name: "Tokyo Night",
    tagline: "Cool obsidian & soft violet",
    accentColor: "rgb(156, 153, 214)",
    lightAccentColor: "rgb(109, 40, 217)",
  },
  {
    id: "amber",
    name: "Titanium Monolith",
    tagline: "Neutral zinc & amber",
    accentColor: "rgb(203, 164, 103)",
    lightAccentColor: "rgb(137, 80, 25)",
  },
  {
    id: "crimson",
    name: "Deep Rosé / Wine",
    tagline: "Warm charcoal & muted rose",
    accentColor: "rgb(199, 125, 137)",
    lightAccentColor: "rgb(168, 62, 80)",
  },
];

export interface AccentPreset {
  id: AccentColor;
  name: string;
  swatch: string;
}

export const ACCENT_PRESETS: AccentPreset[] = [
  { id: "theme", name: "Default Theme", swatch: "transparent" },
  { id: "blue", name: "Sky Blue", swatch: "rgb(37, 99, 235)" },
  { id: "emerald", name: "Emerald", swatch: "rgb(5, 150, 105)" },
  { id: "violet", name: "Violet", swatch: "rgb(124, 58, 237)" },
  { id: "amber", name: "Amber", swatch: "rgb(217, 119, 6)" },
  { id: "rose", name: "Rose", swatch: "rgb(225, 29, 72)" },
  { id: "cyan", name: "Cyan", swatch: "rgb(8, 145, 178)" },
];

export function initPrePaintAttributes(): {
  mode: Theme;
  skin: Skin;
  accent: AccentColor;
  cornerStyle: CornerStyle;
} {
  let mode: Theme = DEFAULT_THEME;
  let skin: Skin = DEFAULT_SKIN;
  let accent: AccentColor = DEFAULT_ACCENT;
  let cornerStyle: CornerStyle = DEFAULT_CORNER_STYLE;

  try {
    const rawMode = localStorage.getItem(THEME_KEY);
    if (rawMode === "light" || rawMode === "dark") {
      mode = rawMode;
    }

    const rawSkin = localStorage.getItem(SKIN_KEY);
    if (
      rawSkin === "graphite" ||
      rawSkin === "azure" ||
      rawSkin === "emerald" ||
      rawSkin === "amethyst" ||
      rawSkin === "amber" ||
      rawSkin === "crimson"
    ) {
      skin = rawSkin;
    }

    const rawAccent = localStorage.getItem(ACCENT_KEY);
    if (
      rawAccent === "theme" ||
      rawAccent === "blue" ||
      rawAccent === "emerald" ||
      rawAccent === "violet" ||
      rawAccent === "amber" ||
      rawAccent === "rose" ||
      rawAccent === "cyan"
    ) {
      accent = rawAccent;
    }

    const rawCorners = localStorage.getItem(CORNER_STYLE_KEY);
    if (rawCorners === "rounded" || rawCorners === "sharp") {
      cornerStyle = rawCorners;
    }

    if (typeof document !== "undefined") {
      document.documentElement.setAttribute("data-mode", mode);
      document.documentElement.setAttribute("data-skin", skin);
      document.documentElement.setAttribute("data-accent", accent);
      document.documentElement.setAttribute("data-corners", cornerStyle);
      if (mode === "dark") {
        document.documentElement.classList.add("dark");
      } else {
        document.documentElement.classList.remove("dark");
      }
    }
  } catch {
    // Graceful fallback if localStorage is unavailable
  }

  const result = { mode, skin } as {
    mode: Theme;
    skin: Skin;
    accent: AccentColor;
    cornerStyle: CornerStyle;
  };
  Object.defineProperty(result, "accent", {
    value: accent,
    enumerable: false,
    writable: true,
    configurable: true,
  });
  Object.defineProperty(result, "cornerStyle", {
    value: cornerStyle,
    enumerable: false,
    writable: true,
    configurable: true,
  });

  return result;
}
