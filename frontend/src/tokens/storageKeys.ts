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
    name: "Graphite",
    tagline: "Neutral charcoal & cobalt",
    accentColor: "rgb(37, 99, 235)",
    lightAccentColor: "rgb(37, 99, 235)",
  },
  {
    id: "azure",
    name: "Midnight",
    tagline: "Slate charcoal & muted sky blue",
    accentColor: "rgb(40, 94, 140)",
    lightAccentColor: "rgb(40, 94, 140)",
  },
  {
    id: "emerald",
    name: "Evergreen",
    tagline: "Neutral obsidian & jade",
    accentColor: "rgb(36, 102, 78)",
    lightAccentColor: "rgb(36, 102, 78)",
  },
  {
    id: "amethyst",
    name: "Iris",
    tagline: "Cool obsidian & soft violet",
    accentColor: "rgb(98, 72, 175)",
    lightAccentColor: "rgb(98, 72, 175)",
  },
  {
    id: "amber",
    name: "Titanium",
    tagline: "Neutral zinc & amber",
    accentColor: "rgb(129, 85, 30)",
    lightAccentColor: "rgb(129, 85, 30)",
  },
  {
    id: "crimson",
    name: "Burgundy",
    tagline: "Warm charcoal & muted rose",
    accentColor: "rgb(147, 62, 90)",
    lightAccentColor: "rgb(147, 62, 90)",
  },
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
