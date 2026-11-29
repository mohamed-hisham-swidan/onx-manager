import { describe, expect, it } from "vitest";
import { formatUpgradeStatus } from "./versioningFormat";

describe("formatUpgradeStatus", () => {
  it("maps known statuses", () => {
    expect(formatUpgradeStatus("applying")).toBe("Applying");
    expect(formatUpgradeStatus("active_pinned")).toBe("Active (Pinned)");
  });
  it("title-cases unknown snake_case statuses", () => {
    expect(formatUpgradeStatus("some_new_state")).toBe("Some New State");
  });
});
