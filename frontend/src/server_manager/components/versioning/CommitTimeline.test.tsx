import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { CommitTimeline } from "./CommitTimeline";
import type { ServerCommit } from "@/server_manager/types";

vi.mock("@/server_manager/components/CommitDiffModal", () => ({
  CommitDiffModal: () => null,
}));

const manifest = {
  server_type: "paper",
  minecraft_version: "1.21.1",
  configs: {},
  mods: [],
  env_vars: {},
  java_args: "",
};

function makeCommit(overrides: Partial<ServerCommit>): ServerCommit {
  return {
    id: "aaaa11112222",
    server_id: "srv-1",
    branch_id: "b-main",
    parent_commit_id: null,
    author_id: "admin",
    message: "Snapshot",
    manifest,
    world_snapshot_id: null,
    created_at: "2026-12-01T00:00:00Z",
    ...overrides,
  } as ServerCommit;
}

function renderTimeline(
  commits: ServerCommit[],
  headCommitId?: string | null,
) {
  return render(
    <CommitTimeline
      serverId="srv-1"
      commits={commits}
      tags={[]}
      selectedBranch="main"
      headCommitId={headCommitId}
      isLoading={false}
      onTagCommit={vi.fn()}
    />,
  );
}

describe("CommitTimeline provenance pills", () => {
  it("renders from-branch and Restored pills on merge commits", () => {
    const commit = makeCommit({
      id: "bbbb22223333",
      message: "Merged trial",
      parent_commit_ids: ["aaaa11112222", "cccc33334444"],
      source_branch: "feat-trial",
      restored_from_sha: "dddd444455556666",
    });
    renderTimeline([commit], commit.id);

    expect(screen.getByText("from feat-trial")).toBeInTheDocument();
    const restored = screen.getByText("Restored");
    expect(restored).toBeInTheDocument();
    expect(restored).toHaveAttribute("title", "Restored from dddd4444");
  });

  it("marks HEAD by head_commit_id rather than list position", () => {
    const newer = makeCommit({ id: "eeee55556666", message: "Newer entry" });
    const head = makeCommit({ id: "ffff77778888", message: "Actual head" });
    renderTimeline([newer, head], head.id);

    const headBadges = screen.getAllByText("HEAD");
    expect(headBadges).toHaveLength(1);
    expect(screen.getByText("Actual head")).toBeInTheDocument();
    expect(
      screen.getByText("Actual head").closest("div")?.parentElement?.textContent,
    ).toContain("HEAD");
  });
});
