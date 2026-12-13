import { describe, it, expect, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { AppearanceSettingsSection } from "./AppearanceSettingsSection";
import { useUIStore } from "@/stores/uiStore";
import { CORNER_STYLE_KEY, THEME_SKINS } from "@/tokens/storageKeys";

interface NodeFs {
  readFileSync: (path: string, encoding: "utf8" | "utf-8") => string;
}

interface NodePath {
  resolve: (...args: string[]) => string;
}

declare const require: (mod: string) => NodeFs & NodePath;
declare const process: { cwd: () => string };
const fs: NodeFs = require("node:fs");
const path: NodePath = require("node:path");

describe("AppearanceSettingsSection - Corner Style Setting", () => {
  beforeEach(() => {
    localStorage.clear();
    document.documentElement.className = "";
    document.documentElement.removeAttribute("data-mode");
    document.documentElement.removeAttribute("data-skin");
    document.documentElement.removeAttribute("data-accent");
    document.documentElement.removeAttribute("data-corners");
    useUIStore.setState({
      theme: "dark",
      skin: "graphite",
      cornerStyle: "rounded",
    });
  });

  it("switches to light mode and restores the default theme", () => {
    render(<AppearanceSettingsSection />);
    fireEvent.click(screen.getByText("Light"));
    expect(document.documentElement).toHaveAttribute("data-mode", "light");
    fireEvent.click(screen.getByText("Reset Defaults"));
    expect(document.documentElement).toHaveAttribute("data-mode", "dark");
  });

  it("1. Defaults corner style to 'rounded' and renders both option cards", () => {
    render(<AppearanceSettingsSection />);

    const cornerSection = screen.getByTestId("corner-style-section");
    expect(cornerSection).toBeInTheDocument();

    const roundedCard = screen.getByRole("radio", { name: /rounded/i });
    const sharpCard = screen.getByRole("radio", { name: /sharp/i });

    expect(roundedCard).toHaveAttribute("aria-checked", "true");
    expect(sharpCard).toHaveAttribute("aria-checked", "false");
    expect(useUIStore.getState().cornerStyle).toBe("rounded");
  });

  it("2. Clicking 'Sharp' updates the store, localStorage, and <html data-corners='sharp'>", () => {
    render(<AppearanceSettingsSection />);

    const sharpCard = screen.getByRole("radio", { name: /sharp/i });
    fireEvent.click(sharpCard);

    expect(useUIStore.getState().cornerStyle).toBe("sharp");
    expect(localStorage.getItem(CORNER_STYLE_KEY)).toBe("sharp");
    expect(document.documentElement.getAttribute("data-corners")).toBe("sharp");
    expect(sharpCard).toHaveAttribute("aria-checked", "true");
  });

  it("3. Clicking 'Rounded' updates the store, localStorage, and <html data-corners='rounded'>", () => {
    useUIStore.getState().setCornerStyle("sharp");
    render(<AppearanceSettingsSection />);

    const roundedCard = screen.getByRole("radio", { name: /rounded/i });
    fireEvent.click(roundedCard);

    expect(useUIStore.getState().cornerStyle).toBe("rounded");
    expect(localStorage.getItem(CORNER_STYLE_KEY)).toBe("rounded");
    expect(document.documentElement.getAttribute("data-corners")).toBe("rounded");
    expect(roundedCard).toHaveAttribute("aria-checked", "true");
  });

  it("4. Reset Default restores corner style to 'rounded' and accent to canonical 'theme'", () => {
    useUIStore.getState().setCornerStyle("sharp");
    useUIStore.getState().setAccent("blue");
    render(<AppearanceSettingsSection />);

    expect(useUIStore.getState().cornerStyle).toBe("sharp");
    expect(useUIStore.getState().accent).toBe("blue");

    const resetButton = screen.getByRole("button", { name: /Reset Default/i });
    fireEvent.click(resetButton);

    expect(useUIStore.getState().cornerStyle).toBe("rounded");
    expect(localStorage.getItem(CORNER_STYLE_KEY)).toBe("rounded");
    expect(document.documentElement.getAttribute("data-corners")).toBe("rounded");
    expect(useUIStore.getState().accent).toBe("theme");
    expect(localStorage.getItem("onx_accent")).toBe("theme");
    expect(document.documentElement.getAttribute("data-accent")).toBe("theme");
  });

  it("5. CSS contains radius token scale under @theme and [data-corners='sharp'] overrides", () => {
    const cssPath = path.resolve(process.cwd().endsWith("frontend") ? "src/index.css" : "frontend/src/index.css");
    const cssText = fs.readFileSync(cssPath, "utf-8");

    // Check @theme radius variables
    expect(cssText).toContain("--radius-xs: var(--radius-xs);");
    expect(cssText).toContain("--radius-sm: var(--radius-sm);");
    expect(cssText).toContain("--radius-md: var(--radius-md);");
    expect(cssText).toContain("--radius-lg: var(--radius-lg);");
    expect(cssText).toContain("--radius-xl: var(--radius-xl);");
    expect(cssText).toContain("--radius-2xl: var(--radius-2xl);");
    expect(cssText).toContain("--radius-3xl: var(--radius-3xl);");
    expect(cssText).toContain("--radius: var(--radius-md);");

    // Check sharp mode overrides
    const sharpMatch = cssText.match(/\[data-corners="sharp"\]\s*\{([^}]+)\}/);
    expect(sharpMatch, "Must define [data-corners='sharp'] block in index.css").not.toBeNull();
    const sharpBody = sharpMatch![1];
    expect(sharpBody).toContain("--radius-xs: 1px;");
    expect(sharpBody).toContain("--radius-sm: 2px;");
    expect(sharpBody).toContain("--radius-md: 2px;");
    expect(sharpBody).toContain("--radius-lg: 2px;");
    expect(sharpBody).toContain("--radius-xl: 3px;");
    expect(sharpBody).toContain("--radius-2xl: 3px;");
    expect(sharpBody).toContain("--radius-3xl: 4px;");
  });

  it("6. Does not render duplicate paletteBadge next to skin title in skin gallery cards", () => {
    render(<AppearanceSettingsSection />);
    // Each skin should have its name rendered exactly once per card, not duplicated as a badge
    for (const skinName of ["Graphite", "Midnight", "Evergreen", "Iris", "Titanium", "Burgundy"]) {
      expect(screen.getAllByText(skinName), skinName).toHaveLength(1);
    }
    expect(screen.queryByText("Obsidian Graphite")).not.toBeInTheDocument();
    expect(screen.queryByText("Midnight Nord")).not.toBeInTheDocument();
    expect(screen.queryByText("Cyber Matrix")).not.toBeInTheDocument();
    expect(screen.queryByText("Tokyo Night")).not.toBeInTheDocument();
    expect(screen.queryByText("Titanium Monolith")).not.toBeInTheDocument();
  });

  it("7. Selecting Skin Default uses canonical 'theme' accent and preview uses non-interactive chips", () => {
    useUIStore.getState().setAccent("emerald");
    render(<AppearanceSettingsSection />);

    fireEvent.click(screen.getByRole("button", { name: /Skin Default/i }));
    expect(useUIStore.getState().accent).toBe("theme");
    expect(localStorage.getItem("onx_accent")).toBe("theme");
    expect(document.documentElement.getAttribute("data-accent")).toBe("theme");

    expect(screen.queryByRole("button", { name: /Primary Accent Action/i })).not.toBeInTheDocument();
    expect(screen.getByText(/survival-main · Online/i)).toBeInTheDocument();
  });

  it("8. Skin Default accent swatch reflects every Visual Skin's default accent color", () => {
    render(<AppearanceSettingsSection />);
    for (const skinMeta of THEME_SKINS) {
      fireEvent.click(screen.getByRole("button", { name: new RegExp(skinMeta.name, "i") }));
      expect(screen.getByTestId("skin-default-swatch")).toHaveStyle({
        backgroundColor: skinMeta.accentColor,
      });
    }
  });

  it("9. Corner previews carry data-corners and use semantic radius tokens", () => {
    render(<AppearanceSettingsSection />);

    const roundedPreview = screen.getByTestId("corner-preview-rounded");
    const sharpPreview = screen.getByTestId("corner-preview-sharp");

    expect(roundedPreview).toHaveAttribute("data-corners", "rounded");
    expect(sharpPreview).toHaveAttribute("data-corners", "sharp");

    for (const preview of [roundedPreview, sharpPreview]) {
      expect(preview.className).not.toContain("rounded-[");
      expect(preview.className).not.toContain("rounded-full");
      preview.querySelectorAll("*").forEach((el) => {
        expect(el.className).not.toContain("rounded-[");
        expect(el.className).not.toContain("rounded-full");
      });
    }
  });

  it("switches color mode from Appearance without changing the selected skin or accent", () => {
    useUIStore.getState().setSkin("amber");
    useUIStore.getState().setAccent("rose");
    render(<AppearanceSettingsSection />);

    fireEvent.click(screen.getByRole("button", { name: "Light" }));
    expect(screen.getByRole("button", { name: "Light", pressed: true })).toBeInTheDocument();
    expect(document.documentElement).toHaveAttribute("data-mode", "light");
    expect(document.documentElement).toHaveAttribute("data-skin", "amber");
    expect(document.documentElement).toHaveAttribute("data-accent", "rose");
    expect(localStorage.getItem("onx_theme")).toBe("light");
  });

  it("shows human-readable preview names and a semantic checkmark on the selected accent", () => {
    useUIStore.setState({
      theme: "dark",
      skin: "graphite",
      accent: "theme",
      cornerStyle: "rounded",
    });
    render(<AppearanceSettingsSection />);

    expect(
      screen.getByText("Graphite · Dark · Skin Default · Rounded"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/dark · graphite · theme · rounded/i)).not.toBeInTheDocument();

    const selectedAccent = screen.getByRole("button", { name: /Skin Default/i });
    const checkIcon = selectedAccent.querySelector("svg");
    expect(checkIcon).not.toBeNull();
    expect(checkIcon?.getAttribute("class") ?? "").toContain("text-accent-contrast-text");
    expect(checkIcon?.getAttribute("class") ?? "").not.toContain("text-white");
  });
});
