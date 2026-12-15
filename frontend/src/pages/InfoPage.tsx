import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { useClipboard } from "@/hooks/useClipboard";
import { useHostResources } from "@/server_manager/hooks/useHostResources";
import { formatUptime, formatMemoryMb } from "@/server_manager/components/servers/serversUtils";
import { formatBytes } from "@/server_manager/utils/format";
import { isDatabaseReady } from "@/server_manager/utils/telemetryAdapter";
import { queryKeys } from "@/services/queryClient";
import { useUIStore } from "@/stores/uiStore";
import { THEME_SKINS } from "@/tokens/storageKeys";
import { BrandLogo } from "@/components/brand/BrandLogo";
import { BrandIcon } from "@/components/ui/BrandIcon";
import { Icon } from "@/components/ui/Icon";
import { createAuthenticatedApi } from "@/services/api";
import {
  DISCORD_URL,
  DOCUMENTATION_URL,
  GITHUB_URL,
  SUPPORT_DONATION_URL,
} from "./communityLinks";

interface InfoPageProps {
  supportDonationUrl?: string | null;
}

const RESOURCE_LINK_CLASS =
  "flex items-center gap-4 px-5 py-4 transition-colors hover:bg-surface-hover focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-border-focus";

export function InfoPage({ supportDonationUrl = SUPPORT_DONATION_URL }: InfoPageProps) {
  const { data: status, isPending } = useQuery({
    queryKey: ["systemStatus"],
    queryFn: () => createAuthenticatedApi().getSetupStatus(),
    staleTime: 30_000,
  });

  const { data: health } = useQuery({
    queryKey: queryKeys.health.daemon(),
    queryFn: () => createAuthenticatedApi().health(),
    refetchInterval: 60_000,
    retry: false,
  });
  const { data: host } = useHostResources();
  const { copy } = useClipboard();
  const skin = useUIStore((state) => state.skin);
  const theme = useUIStore((state) => state.theme);
  const accent = useUIStore((state) => state.accent);
  const palette = THEME_SKINS.find((entry) => entry.id === skin)?.name;
  const unavailable = "Unavailable";
  const profile = status?.deployment_profile === "local"
    ? "Local Panel"
    : status?.deployment_profile === "vps" ? "VPS Panel" : unavailable;
  const version = status?.version ?? health?.version;
  const disk = host?.disk_total_bytes;
  const free = host?.disk_free_bytes;

  // Only copy display values from this allowlist, never response objects or host paths.
  const runtime = [
    ["Panel version", version && /^v?\d+\.\d+\.\d+$/i.test(version) ? `v${version.replace(/^v/i, "")}` : unavailable],
    ["Deployment", profile],
    ["License", "AGPL-3.0"],
    ["Docker", typeof health?.docker === "boolean" ? health.docker ? "Connected" : "Offline" : unavailable],
    ["Database", !health?.database ? unavailable : isDatabaseReady(health.database) ? "Ready" : "Degraded"],
    ["Uptime", formatUptime(health?.uptime_seconds) ?? unavailable],
  ];
  const resources = [
    ["CPU", host && Number.isFinite(host.total_cpus) ? `${host.total_cpus} cores` : unavailable],
    ["Memory", host && Number.isFinite(host.total_ram_mb) ? formatMemoryMb(host.total_ram_mb) : unavailable],
    ["Disk", typeof disk === "number" && disk > 0 && Number.isFinite(disk) ? formatBytes(disk) : unavailable],
  ];
  const diskFree = typeof free === "number" && Number.isFinite(free) && free >= 0 ? formatBytes(free) : unavailable;
  const shortcuts = [
    { to: "/settings?tab=appearance", icon: "palette", label: "Appearance & Settings", detail: `${palette} · ${theme === "dark" ? "Dark" : "Light"}${accent && accent !== "theme" ? ` · ${accent}` : ""}` },
    { to: "/backups", icon: "backup", label: "Backups", detail: "Snapshots and schedules" },
    { to: "/servers", icon: "server", label: "Servers", detail: "Manage your fleet" },
  ] as const;

  return (
    <div className="w-full space-y-5">
      <header className="flex flex-wrap items-center gap-4">
        <BrandLogo variant="mark" size={48} className="shrink-0" />
        <div className="min-w-0 flex-1 basis-56">
          <h1 className="text-2xl font-semibold tracking-tight">ONX Manager</h1>
          <p className="mt-0.5 text-sm text-text-muted">A self-hosted panel for running Minecraft servers in Docker.</p>
          <p className="mt-1 text-xs text-text-muted">Diagnostics copy the displayed runtime and host resource values, including free disk space.</p>
        </div>
        <button type="button" disabled={!status && !health && !host}
          onClick={() => void copy(
            [...runtime, ...resources, ["Disk free", diskFree]].map(([key, value]) => `${key}: ${value}`).join("\n"),
            "Diagnostics copied",
          )}
          className="inline-flex items-center gap-2 rounded-lg bg-accent-primary px-4 py-2 text-sm font-medium text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50">
          <Icon name="copy" size={15} />Copy diagnostics
        </button>
      </header>

      <div className="grid gap-5 lg:grid-cols-[minmax(0,1.4fr)_minmax(0,1fr)]">
        <div className="space-y-5">
          <section aria-labelledby="info-runtime" className="rounded-xl border border-border-subtle bg-surface-card">
            <h2 id="info-runtime" className="border-b border-border-subtle px-5 py-4 text-sm font-semibold">Panel Runtime</h2>
            {!status && <p role="status" className="px-5 pt-3 text-xs text-text-muted">
              {isPending ? "Loading panel status…" : "Panel status is unavailable."}
            </p>}
            <dl className="grid grid-cols-2 gap-5 p-5 sm:grid-cols-3">
              {runtime.map(([key, value]) => (
                <div key={key}>
                  <dt className="text-xs text-text-muted">{key}</dt>
                  <dd className="mt-1 text-sm font-semibold tabular-nums">{value}</dd>
                </div>
              ))}
            </dl>
          </section>
          <section aria-labelledby="info-host" className="rounded-xl border border-border-subtle bg-surface-card">
            <div className="flex items-center justify-between border-b border-border-subtle px-5 py-4">
              <h2 id="info-host" className="text-sm font-semibold">Host resources</h2>
              <Link className="text-xs text-text-accent hover:underline" to="/settings?tab=general">Resource settings</Link>
            </div>
            <dl className="grid grid-cols-3 gap-3 p-5">
              {resources.map(([key, value]) => (
                <div key={key}>
                  <dt className="text-xs text-text-muted">{key}</dt>
                  <dd className="mt-1 text-sm font-semibold tabular-nums sm:text-lg">{value}</dd>
                </div>
              ))}
            </dl>
            {disk && disk > 0 && free != null && free >= 0 && free <= disk ? (
              <div className="flex flex-wrap items-center gap-3 px-5 pb-5 text-xs text-text-muted">
              <span className="font-medium text-text-secondary">Disk usage</span>
                <div className="h-1.5 min-w-16 flex-1 overflow-hidden rounded-full bg-surface-active">
                  <div className="h-full bg-accent-primary" style={{ width: `${100 * (1 - free / disk)}%` }} />
                </div>
                {Math.round(100 * (1 - free / disk))}% used · {diskFree} free
              </div>
            ) : null}
          </section>
        </div>

        <div className="space-y-5">
      <section aria-labelledby="info-resources" className="space-y-3">
        <h2 id="info-resources" className="text-sm font-semibold text-text-primary">
          Community &amp; resources
        </h2>
        <ul className="divide-y divide-border-subtle overflow-hidden rounded-xl border border-border-subtle bg-surface-card">
          <li>
            <a
              href={DISCORD_URL}
              target="_blank"
              rel="noopener noreferrer"
              aria-label="Discord"
              className={RESOURCE_LINK_CLASS}
            >
              <BrandIcon name="discord" colored size={22} className="shrink-0" />
              <span className="min-w-0">
                <span className="block text-sm font-semibold text-text-primary">Discord</span>
                <span className="block text-xs text-text-muted">
                  Community chat, troubleshooting, and release discussions.
                </span>
              </span>
              <Icon name="external" size={15} className="ml-auto shrink-0 text-text-muted" />
            </a>
          </li>
          <li>
            <a
              href={GITHUB_URL}
              target="_blank"
              rel="noopener noreferrer"
              aria-label="GitHub Repository"
              className={RESOURCE_LINK_CLASS}
            >
              <BrandIcon name="github" size={22} className="shrink-0 text-text-primary" />
              <span className="min-w-0">
                <span className="block text-sm font-semibold text-text-primary">GitHub</span>
                <span className="block text-xs text-text-muted">
                  Source code, bug reports, feature requests, and releases.
                </span>
              </span>
              <Icon name="external" size={15} className="ml-auto shrink-0 text-text-muted" />
            </a>
          </li>
          <li>
            <a
              href={DOCUMENTATION_URL}
              target="_blank"
              rel="noopener noreferrer"
              aria-label="Documentation"
              className={RESOURCE_LINK_CLASS}
            >
              <span className="flex h-[22px] w-[22px] shrink-0 items-center justify-center text-text-accent">
                <Icon name="book" size={20} />
              </span>
              <span className="min-w-0">
                <span className="block text-sm font-semibold text-text-primary">Documentation</span>
                <span className="block text-xs text-text-muted">
                  Setup guides, configuration, and API reference.
                </span>
              </span>
              <Icon name="external" size={15} className="ml-auto shrink-0 text-text-muted" />
            </a>
          </li>
        </ul>
      </section>

      <section
        aria-labelledby="info-support"
        className="space-y-3 rounded-xl border border-border-subtle bg-surface-card p-5"
      >
        <h2 id="info-support" className="flex items-center gap-2 text-sm font-semibold text-text-primary">
          <Icon name="heart" size={17} className="text-text-accent" />
          Support the project
        </h2>
        {supportDonationUrl ? (
          <>
            <p className="max-w-2xl text-sm leading-6 text-text-secondary">
              ONX Manager is free and open source. If the panel saves you time, a small
              contribution helps cover development and hosting costs for the project.
            </p>
            <a
              href={supportDonationUrl}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-2 rounded-lg border border-border-subtle px-4 py-2 text-sm font-medium text-text-primary hover:bg-surface-hover"
            >
              <BrandIcon name="kofi" colored size={18} />
              Support on Ko-fi
              <Icon name="external" size={14} />
            </a>
          </>
        ) : (
          <p className="max-w-2xl text-sm leading-6 text-text-secondary">
            ONX Manager is free and open source. Star the{" "}
            <a
              href={GITHUB_URL}
              target="_blank"
              rel="noopener noreferrer"
              aria-label="Star the GitHub repository"
              className="font-medium text-text-accent underline underline-offset-2 transition-colors hover:text-text-primary focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus"
            >
              GitHub repository
            </a>{" "}
            or share feedback in the{" "}
            <a
              href={DISCORD_URL}
              target="_blank"
              rel="noopener noreferrer"
              aria-label="Share feedback on Discord"
              className="font-medium text-text-accent underline underline-offset-2 transition-colors hover:text-text-primary focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus"
            >
              Discord community
            </a>.
          </p>
        )}
      </section>

        </div>
      </div>
      <nav aria-label="Panel shortcuts" className="grid gap-3 sm:grid-cols-3">
        {shortcuts.map(({ to, icon, label, detail }) => (
          <Link key={to} to={to} className="flex items-center gap-3 rounded-xl border border-border-subtle bg-surface-card p-4 hover:border-border-hover hover:bg-surface-hover">
            <Icon name={icon} size={18} className="shrink-0 text-text-accent" />
            <div>
              <div className="text-sm font-semibold">{label}</div>
              <div className="mt-0.5 text-xs text-text-muted">{detail}</div>
            </div>
            <Icon name="chevron-right" size={14} className="ml-auto shrink-0 text-text-muted" />
          </Link>
        ))}
      </nav>
    </div>
  );
}
