import { useQuery } from "@tanstack/react-query";
import { BrandLogo } from "@/components/brand/BrandLogo";
import { BrandIcon } from "@/components/ui/BrandIcon";
import { Icon } from "@/components/ui/Icon";
import { PageHeader } from "@/components/ui/PageHeader";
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

  const profile = status?.deployment_profile === "local"
    ? "Local Panel"
    : status?.deployment_profile === "vps" ? "VPS Panel" : "Unavailable";

  return (
    <div className="mx-auto max-w-4xl space-y-8">
      <PageHeader title="Info" icon="info" description="About this panel and where to get help." />

      <section aria-labelledby="info-about" className="flex items-start gap-4">
        <BrandLogo variant="mark" size={48} className="mt-1 shrink-0" />
        <div className="min-w-0 space-y-2">
          <h2 id="info-about" className="text-lg font-semibold tracking-tight text-text-primary">
            ONX Manager
          </h2>
          <p className="max-w-2xl text-sm leading-6 text-text-secondary">
            ONX Manager is a self-hosted panel for running Minecraft servers in Docker
            containers. Manage plugins, mods, and modpacks, schedule backups, and expose
            your server safely — all from one panel, on your own machine.
          </p>
        </div>
      </section>

      <section aria-labelledby="info-runtime" className="space-y-3">
        <h2 id="info-runtime" className="flex items-center gap-2 text-sm font-semibold text-text-primary">
          <Icon name="server" size={17} className="text-text-accent" />
          Panel Runtime
        </h2>
        {status ? (
          <dl className="grid grid-cols-2 gap-4 rounded-xl border border-border-subtle bg-surface-card p-5 text-sm sm:grid-cols-3 lg:grid-cols-5">
            <div>
              <dt className="text-xs text-text-muted">Panel version</dt>
              <dd className="font-mono font-medium text-text-primary">v{status.version.replace(/^v/i, "")}</dd>
            </div>
            <div>
              <dt className="text-xs text-text-muted">Deployment</dt>
              <dd className="font-medium text-text-primary">{profile}</dd>
            </div>
            <div>
              <dt className="text-xs text-text-muted">Server modes</dt>
              <dd className="font-medium text-text-primary">{status.advanced_mode_enabled ? "Simple and Advanced" : "Simple"}</dd>
            </div>
            <div>
              <dt className="text-xs text-text-muted">Panel access</dt>
              <dd className="font-medium text-text-primary">{status.access_mode === "GLOBAL" ? "Invitation only" : "Open registration"}</dd>
            </div>
            <div>
              <dt className="text-xs text-text-muted">License</dt>
              <dd className="font-medium text-text-primary">AGPL-3.0</dd>
            </div>
          </dl>
        ) : (
          <p role="status" className="text-sm text-text-muted">
            {isPending ? "Loading panel status…" : "Panel status is unavailable."}
          </p>
        )}
      </section>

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
                <span className="block text-sm font-semibold text-text-primary">GitHub Repository</span>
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
              className="inline-flex items-center gap-2 rounded-lg bg-accent-primary px-4 py-2 text-sm font-medium text-accent-contrast-text transition-colors hover:bg-accent-hover focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus"
            >
              <BrandIcon name="kofi" colored size={18} />
              Support on Ko-fi
              <Icon name="external" size={14} />
            </a>
          </>
        ) : (
          <p className="max-w-2xl text-sm leading-6 text-text-secondary">
            ONX Manager is free and open source, and there is no paywall for any of it. If
            the panel is useful to you, starring the{" "}
            <a
              href={GITHUB_URL}
              target="_blank"
              rel="noopener noreferrer"
              aria-label="Star the GitHub repository"
              className="font-medium text-text-accent underline underline-offset-2 transition-colors hover:text-text-primary focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus"
            >
              GitHub repository
            </a>{" "}
            or sharing feedback in the{" "}
            <a
              href={DISCORD_URL}
              target="_blank"
              rel="noopener noreferrer"
              aria-label="Share feedback on Discord"
              className="font-medium text-text-accent underline underline-offset-2 transition-colors hover:text-text-primary focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus"
            >
              Discord community
            </a>{" "}
            helps more people find the project and makes it better for everyone.
          </p>
        )}
      </section>

      <footer className="border-t border-border-subtle pt-4">
        <p className="text-xs leading-5 text-text-muted">
          ONX Manager is unofficial and not affiliated with or endorsed by Mojang or Microsoft.
        </p>
      </footer>
    </div>
  );
}
