import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import {
  THEME_KEY,
  SKIN_KEY,
  initPrePaintAttributes,
} from "./storageKeys";

describe("Pre-paint theme and skin persistence", () => {
  beforeEach(() => {
    localStorage.clear();
    document.documentElement.removeAttribute("data-mode");
    document.documentElement.removeAttribute("data-skin");
    document.documentElement.classList.remove("dark");
  });

  afterEach(() => vi.unstubAllGlobals());

  it("synchronously sets data-skin/data-mode matching stored onx_* keys", () => {
    localStorage.setItem(SKIN_KEY, "azure");
    localStorage.setItem(THEME_KEY, "light");

    const result = initPrePaintAttributes();

    expect(result).toEqual({
      mode: "light",
      skin: "azure",
    });

    expect(document.documentElement.getAttribute("data-skin")).toBe("azure");
    expect(document.documentElement.getAttribute("data-mode")).toBe("light");
    expect(document.documentElement.classList.contains("dark")).toBe(false);
  });

  it("sets dark class on <html> when stored mode is dark", () => {
    localStorage.setItem(SKIN_KEY, "graphite");
    localStorage.setItem(THEME_KEY, "dark");

    const result = initPrePaintAttributes();

    expect(result.mode).toBe("dark");
    expect(document.documentElement.getAttribute("data-mode")).toBe("dark");
    expect(document.documentElement.classList.contains("dark")).toBe(true);
  });

  it("falls back to safe defaults when stored keys have invalid or corrupt values", () => {
    localStorage.setItem(SKIN_KEY, "neon-cyan");
    localStorage.setItem(THEME_KEY, "sepia");

    const result = initPrePaintAttributes();

    expect(result.mode).toBe("dark");
    expect(result.skin).toBe("graphite");
    expect(document.documentElement.getAttribute("data-skin")).toBe("graphite");
  });

  it("defaults to Dark and Obsidian Graphite even on a light OS", () => {
    vi.stubGlobal("matchMedia", (query: string) => ({
      matches: query === "(prefers-color-scheme: light)",
    }));
    const result = initPrePaintAttributes();

    expect(result.mode).toBe("dark");
    expect(document.documentElement).toHaveAttribute("data-mode", "dark");
    expect(document.documentElement).toHaveClass("dark");
    expect(result.skin).toBe("graphite");
    expect(document.documentElement.getAttribute("data-skin")).toBe("graphite");
  });
});
