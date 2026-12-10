import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { BrandIcon, type BrandName } from "./BrandIcon";

const BRAND_COLORS: Record<BrandName, string> = {
  discord: "#5865F2",
  github: "#181717",
  cloudflare: "#F6821F",
  playit: "#0091FF",
  kofi: "#FF5E5B",
};

const BRAND_NAMES = Object.keys(BRAND_COLORS) as BrandName[];

function filledElements(container: HTMLElement): Element[] {
  return Array.from(container.querySelectorAll("[fill]"));
}

describe("BrandIcon", () => {
  it.each(BRAND_NAMES)("renders a valid inline svg for %s", (name) => {
    const { container } = render(<BrandIcon name={name} />);
    const svg = container.querySelector("svg");
    expect(svg).not.toBeNull();
    expect(svg).toHaveAttribute("viewBox", "0 0 24 24");
    expect(svg).toHaveAttribute("width", "20");
    expect(svg).toHaveAttribute("height", "20");
  });

  it.each(BRAND_NAMES)("is decorative by default for %s", (name) => {
    const { container } = render(<BrandIcon name={name} />);
    const svg = container.querySelector("svg")!;
    expect(svg).toHaveAttribute("aria-hidden", "true");
    expect(svg).not.toHaveAttribute("role");
    expect(svg).not.toHaveAttribute("aria-label");
  });

  it.each(BRAND_NAMES)("uses currentColor in monochrome mode for %s", (name) => {
    const { container } = render(<BrandIcon name={name} />);
    const fills = filledElements(container);
    expect(fills.length).toBeGreaterThan(0);
    for (const element of fills) {
      expect(element).toHaveAttribute("fill", "currentColor");
    }
    expect(container.innerHTML).not.toContain(BRAND_COLORS[name]);
  });

  it.each(BRAND_NAMES)("uses the brand color in colored mode for %s", (name) => {
    const { container } = render(<BrandIcon name={name} colored />);
    const fills = filledElements(container);
    expect(fills.length).toBeGreaterThan(0);
    for (const element of fills) {
      expect(element).toHaveAttribute("fill", BRAND_COLORS[name]);
    }
  });

  it("exposes an accessible name when aria-label is passed", () => {
    const { container } = render(<BrandIcon name="discord" aria-label="Discord" />);
    const svg = container.querySelector("svg")!;
    expect(svg).toHaveAttribute("role", "img");
    expect(svg).toHaveAttribute("aria-label", "Discord");
    expect(svg).not.toHaveAttribute("aria-hidden");
  });

  it("applies size and className", () => {
    const { container } = render(
      <BrandIcon name="cloudflare" size={32} colored className="text-text-accent" />,
    );
    const svg = container.querySelector("svg")!;
    expect(svg).toHaveAttribute("width", "32");
    expect(svg).toHaveAttribute("height", "32");
    expect(svg).toHaveClass("text-text-accent");
  });
});
