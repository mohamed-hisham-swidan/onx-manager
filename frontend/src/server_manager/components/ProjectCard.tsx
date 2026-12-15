import { Link, useNavigate } from "react-router-dom";
import { Icon } from "@/components/ui/Icon";
import {
  environmentLabels,
  getLoaderDisplay,
} from "@/server_manager/utils/compatibility";
import { formatDownloads, formatRelativeTime } from "@/server_manager/utils/format";
import type { PluginSearchResultResponse } from "@/types";

export interface ProjectCardProps {
  project: PluginSearchResultResponse;
  searchParams: URLSearchParams;
  onInstall: (project: PluginSearchResultResponse) => void;
  viewMode?: "grid" | "list";
  isInstalled?: boolean;
  detailBasePath?: string;
}

export function ProjectCard({
  project,
  searchParams,
  onInstall,
  viewMode = "grid",
  isInstalled = false,
  detailBasePath = "/marketplace",
}: ProjectCardProps) {
  const navigate = useNavigate();
  const detailQuery = searchParams.toString();
  const list = viewMode === "list";
  const loaders = (project.loaders ?? []).slice(0, 3);
  const environment = environmentLabels(project.client_side, project.server_side)[0];
  const updated = formatRelativeTime(project.date_modified);
  const detailPath = `${detailBasePath.replace(/\/+$/, "")}/${project.project_id}${detailQuery ? `?${detailQuery}` : ""}`;

  return (
    <li data-testid={`project-card-${project.project_id}`}
      onClick={() => navigate(detailPath)}
      className={`group grid min-w-0 grid-cols-[minmax(0,1fr)_auto] items-start gap-x-3 border border-border-subtle bg-surface-card transition-colors hover:border-accent-primary/40 cursor-pointer ${
        list ? "gap-y-1.5 rounded-lg p-3 lg:grid-cols-[minmax(0,1fr)_auto_auto] lg:gap-x-6 lg:px-4" : "grid-rows-[auto_1fr_auto] gap-y-3 rounded-xl p-4"
      }`}>
      <div className="flex min-w-0 items-start gap-3">
        <Link to={detailPath} aria-label={`View ${project.title} details`} onClick={(e) => e.stopPropagation()}
          className="flex size-11 shrink-0 items-center justify-center overflow-hidden rounded-lg bg-surface-muted text-text-muted">
          {project.icon_url ? <img loading="lazy" src={project.icon_url} alt="" className="size-full object-cover" /> : <Icon name="plugin" size={22} />}
        </Link>
        <div className="min-w-0">
          <h3 className="line-clamp-2 wrap-anywhere text-base font-semibold tracking-tight text-text-primary group-hover:text-text-accent">
            <Link to={detailPath} onClick={(e) => e.stopPropagation()} title={project.title}>{project.title}</Link>
          </h3>
          <p className="truncate text-xs text-text-muted">by {project.author}</p>
        </div>
      </div>
      <div className={`flex flex-col items-end gap-1 ${list ? "lg:col-start-3 lg:row-span-2" : ""}`}>
        {isInstalled && <span data-testid="installed-badge" className="inline-flex items-center gap-1 rounded-full bg-status-success-bg px-2 py-0.5 text-[11px] font-semibold text-status-success"><Icon name="check" size={12} />Installed</span>}
        <button type="button" onClick={(event) => { event.stopPropagation(); onInstall(project); }}
          className={`inline-flex h-8 items-center gap-1 rounded-lg px-3 text-xs font-semibold cursor-pointer ${isInstalled
            ? "border border-border-default text-text-secondary hover:bg-surface-hover"
            : "border border-accent-primary/25 bg-accent-primary/10 text-text-accent transition-colors hover:bg-accent-primary hover:text-accent-contrast-text"}`}>
          <Icon name={isInstalled ? "restart" : "plus"} size={14} />{isInstalled ? "Reinstall" : "Install"}
        </button>
      </div>
      <div className={`col-span-full flex h-full min-w-0 flex-col justify-between ${list ? "gap-1.5 lg:col-span-1 lg:col-start-1 lg:row-start-2 lg:pl-14" : "gap-3"}`}>
        <p className={`text-sm leading-5 text-text-secondary [overflow-wrap:anywhere] ${list ? "line-clamp-1 lg:line-clamp-2" : "line-clamp-2"}`}>{project.description}</p>
        <div className="flex flex-wrap items-center gap-1.5 text-xs text-text-secondary">
          {loaders.map((loader) => <span className="rounded-full border border-border-subtle bg-surface-muted text-text-secondary px-2 py-0.5" key={loader}>{getLoaderDisplay(loader).label}</span>)}
          {loaders.length < 3 && environment && <span className="text-text-muted">{environment}</span>}
          {loaders.length === 1 && project.categories?.[0] && <span className="text-text-muted">{project.categories[0]}</span>}
        </div>
      </div>
      <div className={`col-span-full flex flex-wrap items-center gap-x-3 gap-y-1 text-xs tabular-nums text-text-muted ${list ? "lg:col-span-1 lg:col-start-2 lg:row-start-1 lg:row-span-2 lg:grid lg:grid-cols-2" : "border-t border-border-subtle pt-3"}`}>
        <span title="Downloads" className="inline-flex items-center gap-1"><Icon name="download" size={13} />{formatDownloads(project.downloads)}</span>
        <span title="Followers" className="inline-flex items-center gap-1"><Icon name="heart" size={13} />{formatDownloads(project.follows)}</span>
        {updated && <span className={`inline-flex items-center gap-1 ${list ? "lg:col-span-2" : "ml-auto"}`}><Icon name="clock" size={12} />Updated {updated}</span>}
      </div>
    </li>
  );
}
