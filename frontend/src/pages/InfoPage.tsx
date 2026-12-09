import { useQuery } from "@tanstack/react-query";
import { Icon, type IconName } from "@/components/ui/Icon";
import { PageHeader } from "@/components/ui/PageHeader";
import { createAuthenticatedApi } from "@/services/api";

const REPOSITORY = "https://github.com/mohamed-hisham-swidan/onx-manager";
const RESOURCES = [
  {
    title: "Discord Community & Support",
    description: "Ask for help, share feedback, and follow release announcements.",
    href: "https://discord.gg/8AfQMv4CH",
    icon: "message-circle",
  },
  {
    title: "GitHub Repository",
    description: "Browse the source, report issues, and find releases.",
    href: REPOSITORY,
    icon: "code",
  },
  {
    title: "Documentation",
    description: "Find setup, deployment, and server management guides.",
    href: `${REPOSITORY}/tree/master/docs`,
    icon: "book",
  },
] satisfies { title: string; description: string; href: string; icon: IconName }[];

export function InfoPage() {
  const { data: status, isPending } = useQuery({
    queryKey: ["systemStatus"],
    queryFn: () => createAuthenticatedApi().getSetupStatus(),
    staleTime: 30_000,
  });

  const profile = status?.deployment_profile === "local"
    ? "Local Panel"
    : status?.deployment_profile === "vps" ? "VPS Panel" : "Unavailable";

  return (
    <div className="mx-auto max-w-5xl space-y-6">
      <PageHeader title="Info" icon="info" description="About this panel and where to get help." />

      <section aria-labelledby="info-runtime" className="space-y-4 rounded-xl border border-border-subtle bg-surface-card p-5">
        <h2 id="info-runtime" className="flex items-center gap-2 text-sm font-semibold text-text-primary">
          <Icon name="server" size={17} className="text-text-accent" />
          Panel Runtime
        </h2>
        {status ? (
          <dl className="grid grid-cols-2 gap-4 text-sm sm:grid-cols-4">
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
          </dl>
        ) : (
          <p role="status" className="text-sm text-text-muted">
            {isPending ? "Loading panel status…" : "Panel status is unavailable."}
          </p>
        )}
      </section>

      <section aria-labelledby="info-resources" className="space-y-3">
        <h2 id="info-resources" className="text-sm font-semibold text-text-primary">Resources</h2>
        <ul className="grid gap-3 md:grid-cols-3">
          {RESOURCES.map(({ title, description, href, icon }) => (
            <li key={href}>
              <a
                href={href}
                target="_blank"
                rel="noopener noreferrer"
                aria-label={title}
                className="block h-full space-y-3 rounded-xl border border-border-subtle bg-surface-card p-4 transition-colors hover:border-accent-primary hover:bg-surface-hover focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus"
              >
                <span className="flex items-center justify-between gap-2 text-text-accent">
                  <Icon name={icon} size={20} />
                  <Icon name="external" size={15} className="text-text-muted" />
                </span>
                <span className="block text-sm font-semibold text-text-primary">{title}</span>
                <span className="block text-xs text-text-muted">{description}</span>
              </a>
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}
