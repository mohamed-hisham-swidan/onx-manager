import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { AddonBranchBanner } from "./AddonBranchBanner";

const testIds = {
  protected: "protected-banner",
  switchBranch: "switch-branch-btn",
  createBranch: "create-branch-btn",
  uncommitted: "uncommitted-banner",
  commit: "commit-btn",
};

function renderBanner(overrides: Partial<Parameters<typeof AddonBranchBanner>[0]> = {}) {
  const onCommit = vi.fn();
  render(
    <AddonBranchBanner
      testIds={testIds}
      isMainProtected={false}
      protectedDescription="Protected description"
      firstWorkingBranch={null}
      onSwitchToWorkingBranch={vi.fn()}
      showCreateBranchControls={false}
      quickBranchName=""
      onQuickBranchNameChange={vi.fn()}
      onCreateWorkingBranch={vi.fn()}
      isCreatingBranch={false}
      quickBranchPlaceholder="branch-name"
      hasUncommitted
      activeBranch="feat-a"
      onCommit={onCommit}
      isCommitting={false}
      {...overrides}
    />,
  );
  return { onCommit };
}

describe("AddonBranchBanner", () => {
  it("shows uncommitted changes with a 'Commit changes' button (not 'Save & Commit')", () => {
    const { onCommit } = renderBanner();

    expect(screen.getByTestId("uncommitted-banner")).toHaveTextContent(
      "Uncommitted changes on “feat-a”",
    );
    const commitBtn = screen.getByTestId("commit-btn");
    expect(commitBtn).toHaveTextContent("Commit changes");
    expect(screen.queryByRole("button", { name: /Save & Commit/i })).not.toBeInTheDocument();

    fireEvent.click(commitBtn);
    expect(onCommit).toHaveBeenCalledTimes(1);
  });

  it("shows 'Committing...' and disables the button while committing", () => {
    renderBanner({ isCommitting: true });

    const commitBtn = screen.getByTestId("commit-btn");
    expect(commitBtn).toHaveTextContent("Committing...");
    expect(commitBtn).toBeDisabled();
  });

  it("hides the uncommitted banner when there are no uncommitted changes", () => {
    renderBanner({ hasUncommitted: false });

    expect(screen.queryByTestId("uncommitted-banner")).not.toBeInTheDocument();
  });
});
