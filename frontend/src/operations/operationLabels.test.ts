import { describe, it, expect } from "vitest";
import { formatOperationTypeLabel } from "./operationLabels";

describe("formatOperationTypeLabel", () => {
  it.each([
    ["PREPARE_UPGRADE_TEST", "Prepare Upgrade Test"],
    ["SERVER_UPGRADE", "Server Upgrade"],
    ["ROLLBACK_UPGRADE", "Rollback Upgrade"],
    ["MODPACK_INSTALL", "Modpack Install"],
    ["RUN_TEST", "Isolated Branch Test"],
    ["CREATE_DATA_TEMPLATE", "Create Data Template"],
    ["GITHUB_SYNC", "GitHub Sync"],
  ])("maps %s to %s", (type, label) => {
    expect(formatOperationTypeLabel(type)).toBe(label);
  });

  it("title-cases unknown types without leaking underscores", () => {
    expect(formatOperationTypeLabel("SOME_NEW_THING")).toBe("Some New Thing");
  });

  it("falls back to a generic label for empty input", () => {
    expect(formatOperationTypeLabel("")).toBe("Operation");
    expect(formatOperationTypeLabel(undefined)).toBe("Operation");
  });
});
