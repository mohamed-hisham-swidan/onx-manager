import { useState } from "react";
import { CommitDiffModal } from "@/server_manager/components/CommitDiffModal";
import { Icon } from "@/components/ui/Icon";
import { formatDateTime } from "@/server_manager/utils/format";
import {
  formatCommitAuthor,
  formatServerTypeLabel,
} from "@/server_manager/utils/versioningFormat";
import type { ServerCommit, ServerTag } from "@/server_manager/types";

interface CommitTimelineProps {
  serverId: string;
  commits: ServerCommit[];
  tags: ServerTag[];
  selectedBranch: string;
  unmergedCommitsCount?: number;
  headCommitId?: string | null;
  liveCommitSha?: string | null;
  canEdit?: boolean;
  isLoading: boolean;
  onTagCommit: (commitId: string) => void;
  onRestoreToLive?: (commit: ServerCommit) => void;
  onCreateBranchFromCommit?: (commit: ServerCommit) => void;
}

export function CommitTimeline({
  serverId,
  commits,
  tags,
  selectedBranch,
  unmergedCommitsCount,
  headCommitId: headCommitIdProp,
  liveCommitSha,
  canEdit = true,
  isLoading,
  onTagCommit,
  onRestoreToLive,
  onCreateBranchFromCommit,
}: CommitTimelineProps) {
  const headCommitId = headCommitIdProp ?? commits[0]?.id ?? null;
  const [expandedCommit, setExpandedCommit] = useState<string | null>(null);

  return (
    <div className="h-full rounded-xl border border-border-subtle bg-surface-card shadow-2xs overflow-hidden flex flex-col">
      {/* Header */}
      <div className="border-b border-border-subtle px-5 py-3.5 flex flex-wrap gap-2 items-center justify-between bg-surface-elevated/40">
        <div className="flex items-center gap-2">
          <Icon name="version-branch" size={16} className="text-text-accent" />
          <h2 className="text-xs font-bold uppercase tracking-wider text-text-primary">
            Snapshot History · <span className="font-mono wrap-anywhere">{selectedBranch}</span>
          </h2>
        </div>
        <span className="font-mono text-xs tabular-nums text-text-muted">
          {selectedBranch !== "main" && typeof unmergedCommitsCount === "number"
            ? unmergedCommitsCount === 0
              ? `0 unmerged · ${commits.length} inherited from main`
              : `${unmergedCommitsCount} ahead of main · ${commits.length} total`
            : `${commits.length} snapshot${commits.length === 1 ? "" : "s"}`}
        </span>
      </div>
      <p className="border-b border-border-subtle px-5 py-2 text-xs text-text-secondary">Configuration and add-on lockfile history. Use Backups for world data; snapshots do not contain JARs.</p>

      {isLoading && commits.length === 0 ? (
        <div className="p-8 text-center text-sm text-text-muted">
          Loading snapshots...
        </div>
      ) : commits.length === 0 ? (
        <div className="p-8 text-center text-sm text-text-muted">
          {selectedBranch === "main"
            ? "No commits on main yet. Commit changes on a working branch and merge it to main."
            : `No commits yet on branch '${selectedBranch}'. Click "Commit changes" to save your work.`}
        </div>
      ) : (
        <div className="relative divide-y divide-border-subtle/50 flex-1">
          {commits.map((commit, index) => {
            const commitTags = tags.filter((t) => t.commit_id === commit.id);
            const parentIds =
              commit.parent_commit_ids && commit.parent_commit_ids.length > 0
                ? commit.parent_commit_ids
                : commit.parent_commit_id
                  ? [commit.parent_commit_id]
                  : commit.parent_id
                    ? [commit.parent_id]
                    : [];
            const primaryParentId = parentIds[0] ?? null;
            const isMerge = parentIds.length > 1;
            const isHead = headCommitIdProp
              ? commit.id === headCommitIdProp
              : index === 0;
            const isLive = Boolean(liveCommitSha && commit.id === liveCommitSha);
            const serverTypeLabel = formatServerTypeLabel(
              commit.manifest?.server_type,
            );
            const mcVersion = commit.manifest?.minecraft_version?.trim() || "";
            const authorLabel = formatCommitAuthor(commit.author_id);
            const expanded = expandedCommit === commit.id;
            const compareFrom = primaryParentId ?? (headCommitId !== commit.id ? commit.id : null);
            const compareTo = primaryParentId ? commit.id : headCommitId;

            return (
              <div
                key={commit.id}
                className="group relative flex items-start gap-4 p-4 transition-colors hover:bg-surface-hover/40"
              >
                {/* Timeline Graph Rail */}
                <div className="relative flex flex-col items-center shrink-0 self-stretch w-6">
                  {index < commits.length - 1 && (
                    <div className="absolute top-6 bottom-0 w-0.5 bg-border-strong/40 group-hover:bg-accent-primary/40 transition-colors" />
                  )}
                  {index > 0 && (
                    <div className="absolute top-0 h-3 w-0.5 bg-border-strong/40" />
                  )}

                  <div
                    className={`relative z-10 mt-1 flex h-4 w-4 items-center justify-center rounded-full border-2 transition-transform duration-150 group-hover:scale-110 ${
                      isLive
                        ? "border-status-success bg-surface-card ring-2 ring-status-success/30 shadow-xs"
                        : isHead
                          ? "border-accent-primary bg-surface-card ring-2 ring-accent-primary/35 shadow-xs"
                          : "border-border-strong bg-surface-elevated ring-1 ring-border-subtle"
                    }`}
                  >
                    <div
                      className={`h-1.5 w-1.5 rounded-full ${
                        isLive
                          ? "bg-status-success"
                          : isHead
                            ? "bg-accent-primary"
                            : "bg-text-muted"
                      }`}
                    />
                  </div>
                </div>

                {/* Commit Content */}
                <div className="flex-1 min-w-0 space-y-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      aria-expanded={expanded}
                      onClick={() => setExpandedCommit(expanded ? null : commit.id)}
                      className="inline-flex min-w-0 items-start gap-1.5 text-left text-sm font-semibold text-text-primary hover:text-text-accent cursor-pointer"
                    >
                      <Icon name={expanded ? "chevron-up" : "chevron-down"} size={15} className="shrink-0 mt-0.5" />
                      <span className="break-words [overflow-wrap:anywhere]">{commit.message || "Saved snapshot"}</span>
                    </button>
                    <span title={commit.id} className="font-mono text-[11px] tabular-nums bg-surface-muted text-text-muted px-2 py-0.5 rounded border border-border-subtle">
                      {commit.id.slice(0, 8)}
                    </span>

                    {isLive && (
                      <span
                        data-testid={`commit-live-badge-${commit.id}`}
                        className="inline-flex items-center gap-1 rounded bg-status-success-bg border border-status-success-border px-1.5 py-0.5 text-[10px] font-bold uppercase tracking-wider text-status-success"
                      >
                        <span className="h-1.5 w-1.5 rounded-full bg-status-success" />
                        LIVE
                      </span>
                    )}

                    {isHead && (
                      <div className="inline-flex items-center gap-1">
                        <span className="rounded bg-accent-primary/15 border border-accent-primary/30 px-1.5 py-0.5 text-[10px] font-bold uppercase tracking-wider text-text-accent">
                          HEAD
                        </span>
                        <span className="rounded bg-surface-elevated border border-border-subtle px-1.5 py-0.5 text-[10px] font-semibold text-text-secondary flex items-center gap-1">
                          <Icon
                            name="version-branch"
                            size={10}
                            className="text-text-accent"
                          />
                        <span className="wrap-anywhere">{selectedBranch}</span>
                        </span>
                      </div>
                    )}

                    {isMerge && (
                      <span className="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-accent-primary/15 text-text-accent border border-accent-primary/25">
                        MERGE ({parentIds.length} parents)
                      </span>
                    )}

                    {commit.source_branch && (
                      <span className="px-1.5 py-0.5 rounded text-[10px] font-medium bg-surface-elevated text-text-secondary border border-border-subtle">
                        from {commit.source_branch}
                      </span>
                    )}

                    {commit.restored_from_sha && (
                      <span
                        title={`Restored from ${commit.restored_from_sha.slice(0, 8)}`}
                        className="px-1.5 py-0.5 rounded text-[10px] font-medium bg-surface-elevated text-text-secondary border border-border-subtle"
                      >
                        Restored
                      </span>
                    )}

                    {commitTags.map((tag) => (
                      <span
                        key={tag.name}
                        className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold bg-accent-primary/15 text-text-accent border border-accent-primary/30"
                      >
                        <Icon name="tag" size={10} />
                        {tag.name}
                      </span>
                    ))}


                  </div>

                  {/* Metadata Row */}
                  <div className="flex flex-wrap items-center gap-2 text-xs text-text-muted">
                    {(serverTypeLabel || mcVersion) && (
                      <>
                        <span className="inline-flex items-center gap-1 rounded border border-border-subtle bg-surface-page px-1.5 py-0.5 text-[11px] font-medium text-text-secondary">
                          {[serverTypeLabel, mcVersion].filter(Boolean).join(" ")}
                        </span>
                        <span className="text-border-subtle">•</span>
                      </>
                    )}
                    <span>{formatDateTime(commit.created_at)}</span>
                    {authorLabel && (
                      <>
                        <span className="text-border-subtle">•</span>
                        <span>by {authorLabel}</span>
                      </>
                    )}
                  </div>

                  {expanded && (
                    <div className="space-y-3 pt-2">
                      {compareFrom && compareTo ? (
                        <CommitDiffModal
                          inline
                          isOpen
                          onClose={() => setExpandedCommit(null)}
                          serverId={serverId}
                          fromCommitId={compareFrom}
                          toCommitId={compareTo}
                          serverType={commit.manifest?.server_type}
                          minecraftVersion={mcVersion}
                          parentCommitIds={parentIds}
                          headCommitId={headCommitId}
                        />
                      ) : (
                        <p className="text-xs text-text-muted">Initial snapshot. No earlier snapshot to compare.</p>
                      )}
                      <div className="flex flex-wrap items-center gap-2">
                    {canEdit && onRestoreToLive && !isLive && (
                      <button
                        type="button"
                        onClick={() => onRestoreToLive(commit)}
                        className="inline-flex items-center gap-1.5 rounded-lg border border-accent-primary/40 bg-accent-primary/10 px-2.5 py-1 text-xs font-semibold text-text-accent hover:bg-accent-primary/20 transition-colors cursor-pointer"
                      >
                        <Icon name="restart" size={12} />
                        <span>Restore</span>
                      </button>
                    )}

                    {canEdit && onCreateBranchFromCommit && (
                      <button
                        type="button"
                        title="Create a new branch starting from this commit"
                        onClick={() => onCreateBranchFromCommit(commit)}
                        className="inline-flex items-center gap-1.5 rounded-lg border border-border-default bg-surface-page px-2.5 py-1 text-xs font-medium text-text-secondary hover:bg-surface-hover hover:text-text-primary transition-colors cursor-pointer"
                      >
                        <Icon name="version-branch" size={12} />
                        <span>Branch Here</span>
                      </button>
                    )}

                    {canEdit && (
                      <button
                        type="button"
                        onClick={() => onTagCommit(commit.id)}
                        className="inline-flex items-center gap-1.5 rounded-lg border border-border-default bg-surface-page px-2.5 py-1 text-xs font-medium text-text-secondary hover:bg-surface-hover hover:text-text-primary transition-colors cursor-pointer"
                      >
                        <Icon name="tag" size={12} />
                        <span>Tag</span>
                      </button>
                    )}
                      </div>
                    </div>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
