import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { formatBytes, formatDateTime, formatRelativeTime, parseServerDate } from "./format";
import { notice } from "./notice";

describe("formatBytes", () => {
  it("formats zero as 0 B", () => {
    expect(formatBytes(0)).toBe("0 B");
    expect(formatBytes(null)).toBe("0 B");
    expect(formatBytes(undefined)).toBe("0 B");
  });

  it("formats bytes with units", () => {
    expect(formatBytes(1024)).toBe("1.0 KB");
    expect(formatBytes(1048576)).toBe("1.0 MB");
  });
});

describe("formatDateTime", () => {
  it("returns a placeholder for missing dates", () => {
    expect(formatDateTime(null)).toBe("—");
    expect(formatDateTime("")).toBe("—");
  });

  it("returns a placeholder for invalid dates", () => {
    expect(formatDateTime("not-a-date")).toBe("—");
  });

  it("formats valid dates", () => {
    expect(formatDateTime("2024-01-01T00:00:00Z")).toContain("2024");
  });
});

describe("formatRelativeTime", () => {
  it("returns empty string for missing or invalid dates", () => {
    expect(formatRelativeTime(null)).toBe("");
    expect(formatRelativeTime("")).toBe("");
    expect(formatRelativeTime("invalid-date")).toBe("");
  });

  it("formats recent dates as relative time", () => {
    const recent = new Date(Date.now() - 30_000).toISOString();
    expect(formatRelativeTime(recent)).toBe("just now");

    const tenMinutesAgo = new Date(Date.now() - 10 * 60_000).toISOString();
    expect(formatRelativeTime(tenMinutesAgo)).toBe("10m ago");
  });
});

describe("formatRelativeTime with frozen time", () => {
  const frozenNow = new Date("2026-12-12T12:00:00Z");

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(frozenNow);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("formats future dates as upcoming relative time", () => {
    const in30Seconds = new Date(frozenNow.getTime() + 30_000).toISOString();
    expect(formatRelativeTime(in30Seconds)).toBe("in less than a minute");

    const in35Minutes = new Date(frozenNow.getTime() + 35 * 60_000).toISOString();
    expect(formatRelativeTime(in35Minutes)).toBe("in 35m");

    const in12Hours = new Date(frozenNow.getTime() + 12 * 3_600_000).toISOString();
    expect(formatRelativeTime(in12Hours)).toBe("in 12h");

    const in1Day = new Date(frozenNow.getTime() + 86_400_000).toISOString();
    expect(formatRelativeTime(in1Day)).toBe("in 1d");

    const in2Days = new Date(frozenNow.getTime() + 2 * 86_400_000).toISOString();
    expect(formatRelativeTime(in2Days)).toBe("in 2d");
  });

  it("keeps past dates as elapsed relative time", () => {
    const tenMinutesAgo = new Date(frozenNow.getTime() - 10 * 60_000).toISOString();
    expect(formatRelativeTime(tenMinutesAgo)).toBe("10m ago");

    const twoHoursAgo = new Date(frozenNow.getTime() - 2 * 3_600_000).toISOString();
    expect(formatRelativeTime(twoHoursAgo)).toBe("2h ago");

    const threeDaysAgo = new Date(frozenNow.getTime() - 3 * 86_400_000).toISOString();
    expect(formatRelativeTime(threeDaysAgo)).toBe("3d ago");
  });

  it("never reports a future date as just now", () => {
    const tomorrow = new Date(frozenNow.getTime() + 86_400_000).toISOString();
    expect(formatRelativeTime(tomorrow)).not.toBe("just now");
    expect(formatRelativeTime(tomorrow)).toBe("in 1d");
  });
});

describe("parseServerDate", () => {
  it("returns null for empty, null, or undefined values", () => {
    expect(parseServerDate(null)).toBeNull();
    expect(parseServerDate(undefined)).toBeNull();
    expect(parseServerDate("")).toBeNull();
    expect(parseServerDate("   ")).toBeNull();
  });

  it("returns null for unparseable strings", () => {
    expect(parseServerDate("invalid-date-string")).toBeNull();
  });

  it("treats naive ISO datetimes as UTC", () => {
    const d = parseServerDate("2026-10-03T11:00:00");
    expect(d).not.toBeNull();
    expect(d!.toISOString()).toBe("2026-10-03T11:00:00.000Z");
  });

  it("treats space-separated datetimes as UTC", () => {
    const d = parseServerDate("2026-10-03 11:00:00");
    expect(d).not.toBeNull();
    expect(d!.toISOString()).toBe("2026-10-03T11:00:00.000Z");
  });

  it("preserves explicit Z without double appending", () => {
    const d = parseServerDate("2026-10-03T11:00:00Z");
    expect(d).not.toBeNull();
    expect(d!.toISOString()).toBe("2026-10-03T11:00:00.000Z");
  });

  it("preserves explicit timezone offsets", () => {
    const d = parseServerDate("2026-10-03T14:00:00+03:00");
    expect(d).not.toBeNull();
    expect(d!.toISOString()).toBe("2026-10-03T11:00:00.000Z");
  });

  it("treats date-only strings as UTC midnight", () => {
    const d = parseServerDate("2026-10-03");
    expect(d).not.toBeNull();
    expect(d!.toISOString()).toBe("2026-10-03T00:00:00.000Z");
  });

  it("handles numeric epoch in seconds and milliseconds", () => {
    const epochSec = 1762110000;
    const dSec = parseServerDate(epochSec);
    expect(dSec).not.toBeNull();
    expect(dSec!.getTime()).toBe(epochSec * 1000);

    const epochMs = 1762110000000;
    const dMs = parseServerDate(epochMs);
    expect(dMs).not.toBeNull();
    expect(dMs!.getTime()).toBe(epochMs);

    const strSec = parseServerDate("1762110000");
    expect(strSec).not.toBeNull();
    expect(strSec!.getTime()).toBe(epochSec * 1000);
  });

  it("handles existing Date objects", () => {
    const original = new Date("2026-10-03T11:00:00Z");
    const d = parseServerDate(original);
    expect(d).toBe(original);
  });
});

describe("notice", () => {
  it("preserves short human messages and trims them", () => {
    expect(notice("Port registration failed")).toBe("Port registration failed");
    expect(notice(new Error("Saved cleanly"))).toBe("Saved cleanly");
    expect(notice("  padded message  ")).toBe("padded message");
  });

  it("falls back for empty or non-string input", () => {
    expect(notice("")).toBe("Check the server and try again.");
    expect(notice("   ")).toBe("Check the server and try again.");
    expect(notice(null)).toBe("Check the server and try again.");
    expect(notice(42)).toBe("Check the server and try again.");
    expect(notice("", "Custom fallback.")).toBe("Custom fallback.");
  });

  it("falls back for diagnostic codes, class-name errors, multiline traces, and long text", () => {
    expect(notice("PROVIDER_CODE_BROKEN happened", "Custom fallback.")).toBe("Custom fallback.");
    expect(notice(new Error("ServerStartedEvent blew up"), "Custom fallback.")).toBe(
      "Custom fallback.",
    );
    expect(notice("line one\nline two", "Custom fallback.")).toBe("Custom fallback.");
    expect(notice("x".repeat(151), "Custom fallback.")).toBe("Custom fallback.");
    expect(notice("y".repeat(150))).toBe("y".repeat(150));
  });
});
