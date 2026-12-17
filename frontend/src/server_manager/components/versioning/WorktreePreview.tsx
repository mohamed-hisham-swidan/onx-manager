import { useState, type ReactNode } from "react";
import type { UseQueryResult } from "@tanstack/react-query";
import { Button } from "@/components/ui/Button";
import { Icon } from "@/components/ui/Icon";
import { useWorktreeDiff } from "@/server_manager/hooks/useVersioning";
import type { ScanLiveChangesResponse, ServerBranch } from "@/server_manager/types";
import { DiffPanel } from "./DiffPanel";

type Target = { serverId: string; branch: string; serverType?: string };

function FilePreview({ serverId, branch, path }: Target & { path: string }) {
  const { data, error, isPending } = useWorktreeDiff(serverId, branch, path);
  const file = data?.file_diff;
  if (isPending) return <p role="status">Loading file…</p>;
  if (error || !file) return (
    <p className="w-full text-text-muted" role="status">
      {error && "status" in error && error.status === 403
        ? "File read permission is required to view these lines."
        : "File preview unavailable."}
    </p>
  );
  return (
    <div className="w-full min-w-0 space-y-2 rounded-lg border border-border-subtle bg-surface-page p-2 text-xs text-text-secondary">
      {file.redacted_lines > 0 && <span className="inline-flex items-center gap-1 text-text-muted">
        <Icon name="shield" size={13} />{file.redacted_lines} sensitive {file.redacted_lines === 1 ? "value" : "values"} hidden
      </span>}
      {file.is_binary ? <p>Binary file — no text preview.</p> : (
        <div className="max-h-72 overflow-auto font-mono leading-5">
          {file.lines.map((line, index) => (
            <div key={index} className={`grid min-w-max grid-cols-[5ch_5ch_2ch_1fr] whitespace-pre ${
              line.type === "add" ? "bg-status-success-bg text-status-success" :
              line.type === "remove" ? "bg-status-danger-bg text-status-danger" :
              line.type === "hunk" ? "bg-surface-elevated text-text-accent" : ""
            }`}>
              <span className="select-none text-text-muted">{line.old_line}</span>
              <span className="select-none text-text-muted">{line.new_line}</span>
              <span>{line.type === "add" ? "+" : line.type === "remove" ? "-" : " "}</span>
              <span>{line.content}</span>
            </div>
          ))}
        </div>
      )}
      {file.truncated && <p className="text-text-muted">Showing first 400 lines</p>}
    </div>
  );
}

function WorktreeDetails({ scan, ...target }: Target & { scan: ScanLiveChangesResponse }) {
  const [path, setPath] = useState<string>();
  return <div className="min-w-0 space-y-3">
    <DiffPanel inline diff={scan.diff} serverType={target.serverType}
      paths={scan.changes.map(change => change.path)} selectedFile={path}
      onSelectFile={next => setPath(next === path ? undefined : next)}
      filePreview={path && <FilePreview {...target} path={path} />} />
  </div>;
}

function Preview({ query, compact, ...target }: Target & {
  query: UseQueryResult<ScanLiveChangesResponse>;
  compact?: boolean;
}) {
  const [inspect, setInspect] = useState(false);
  const scan = query.data;
  if (query.isPending) return <p role="status">Checking changes…</p>;
  if (query.isError || !scan) return <p role="alert">Could not load changes. <Button type="button" size="xs" variant="ghost" onClick={() => void query.refetch()}>Try again</Button></p>;
  if (!scan.changes.length) return <p role="status">No uncommitted changes on this branch.</p>;
  if (!compact) return <WorktreeDetails scan={scan} {...target} />;
  const { added = [], removed = [], modified = [] } = scan.diff?.mods ?? {};
  return <div className="space-y-2">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <strong>{scan.changes.length} changed {scan.changes.length === 1 ? "file" : "files"}</strong>
      <Button type="button" size="xs" variant="ghost" aria-expanded={inspect} onClick={() => setInspect(!inspect)}>
        {inspect ? "Hide diff" : "Inspect diff"}
      </Button>
    </div>
    {inspect ? <WorktreeDetails scan={scan} {...target} /> : <>
      {added.length + removed.length + modified.length > 0 && (
        <p>Addons: {added.length} added, {removed.length} removed, {modified.length} updated</p>
      )}
      <ul className="max-h-32 overflow-auto">
        {scan.changes.map(change => <li key={change.path} className="flex gap-2 py-0.5">
          <span className="w-16 shrink-0 capitalize text-text-muted">{change.change}</span>
          <code className="break-all">{change.path}</code>
        </li>)}
      </ul>
    </>}
  </div>;
}

export function BranchChanges({ serverId, branch, writable, onCommit }: {
  serverId: string;
  branch: ServerBranch;
  writable: boolean;
  onCommit: (name: string) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const query = useWorktreeDiff(serverId, expanded ? branch.name : "");
  const count = branch.uncommitted_changes_count;
  return <div className="space-y-3 border-t border-border-subtle pt-2 text-xs text-text-secondary">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <button type="button" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}
        className="inline-flex items-center gap-2 py-1 font-medium text-status-warning">
        {count ? `${count} uncommitted ${count === 1 ? "change" : "changes"}` : "Uncommitted changes"}
        <span className="text-text-accent">{expanded ? "Hide diff" : "View diff"}</span>
        <Icon name="chevron-down" size={14} className={expanded ? "rotate-180" : ""} />
      </button>
      {writable && <Button size="xs" variant="secondary" icon="check" onClick={() => onCommit(branch.name)}>
        {count ? `Commit (${count})` : "Commit changes"}
      </Button>}
    </div>
    {expanded && <Preview query={query} serverId={serverId} branch={branch.name} serverType={branch.server_type ?? undefined} />}
  </div>;
}

export function CommitEditor({ disabled, children, onSubmit, ...target }: Target & {
  disabled: boolean;
  onSubmit?: (message: string) => void;
  children: (ready: boolean) => ReactNode;
}) {
  const query = useWorktreeDiff(target.serverId, target.branch);
  const [draft, setDraft] = useState<string | null>(null);
  const suggested = query.data?.suggested_message ?? "";
  const message = draft ?? suggested;
  const ready = !disabled && !query.isFetching && !query.isError && Boolean(query.data?.changes.length && message.trim());
  return <form className="space-y-3 text-xs text-text-secondary" onSubmit={event => {
    event.preventDefault();
    if (ready) onSubmit?.(message.trim());
  }}>
    <Preview compact query={query} {...target} />
    <div>
      <div className="mb-1 flex items-center justify-between">
        <label htmlFor="commit-message" className="font-medium">Commit message</label>
        {suggested && draft !== null && draft !== suggested && (
          <Button type="button" size="xs" variant="ghost" icon="restart" disabled={disabled} onClick={() => setDraft(null)}>Reset</Button>
        )}
      </div>
      <input id="commit-message" value={message} onChange={event => setDraft(event.target.value)}
        disabled={disabled} maxLength={500} placeholder="Describe your changes..."
        className="w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:border-border-focus" />
    </div>
    {children(ready)}
  </form>;
}
