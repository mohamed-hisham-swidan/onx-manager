import { describe, it, expect } from "vitest";
import { render } from "@testing-library/react";
import { Sparkline, resolveSparklineDomain } from "./Sparkline";

function extractYCoords(container: HTMLElement): number[] {
  const polyline = container.querySelector("polyline");
  expect(polyline).not.toBeNull();
  const pointsAttr = polyline!.getAttribute("points") ?? "";
  return pointsAttr
    .trim()
    .split(/\s+/)
    .map((pair) => Number(pair.split(",")[1]));
}

describe("resolveSparklineDomain", () => {
  it("auto-scales around the visible data with padding so moderate fluctuations are clear", () => {
    const [min, max] = resolveSparklineDomain([18, 25, 32, 24], {
      clampMin: 0,
      minSpan: 10,
    });
    expect(min).toBeGreaterThan(10);
    expect(min).toBeLessThan(18);
    expect(max).toBeGreaterThan(32);
    expect(max).toBeLessThan(40);
  });

  it("enforces minSpan so tiny idle jitter does not masquerade as huge spikes", () => {
    const [min, max] = resolveSparklineDomain([2.0, 2.2, 2.1, 2.0], {
      clampMin: 0,
      minSpan: 10,
    });
    expect(min).toBe(0);
    expect(max).toBe(10);
  });

  it("clamps auto-scaled RAM domain within [0, maxMemoryMb]", () => {
    const [min, max] = resolveSparklineDomain([3950, 4050, 4080], {
      clampMin: 0,
      clampMax: 4096,
      minSpan: 320,
    });
    expect(max).toBeLessThanOrEqual(4096);
    expect(min).toBeGreaterThanOrEqual(0);
    expect(max - min).toBeCloseTo(320, 4);
  });

  it("honors explicit minDomain and maxDomain when both are provided", () => {
    const [min, max] = resolveSparklineDomain([19.8, 20, 19.5], {
      minDomain: 0,
      maxDomain: 20,
    });
    expect(min).toBe(0);
    expect(max).toBe(20);
  });
});

describe("Sparkline", () => {
  it("uses clear vertical travel for auto-scaled series and keeps stroke crisp", () => {
    const { container } = render(
      <Sparkline
        data={[18, 32, 20, 30]}
        height={36}
        clampMin={0}
        minSpan={10}
      />,
    );
    const ys = extractYCoords(container);
    const verticalTravel = Math.max(...ys) - Math.min(...ys);
    // Usable height is 30px (36 - 6); with 15% padding top/bottom, travel is ~77% (~23px)
    expect(verticalTravel).toBeGreaterThan(20);

    const polyline = container.querySelector("polyline");
    expect(polyline?.getAttribute("vector-effect")).toBe("non-scaling-stroke");
  });

  it("renders a centered line instead of bottom-pinned when all values are identical without minSpan", () => {
    const { container } = render(<Sparkline data={[25, 25, 25]} height={36} />);
    const ys = extractYCoords(container);
    expect(ys.every((y) => Math.abs(y - 18) < 0.1)).toBe(true);
  });
});
