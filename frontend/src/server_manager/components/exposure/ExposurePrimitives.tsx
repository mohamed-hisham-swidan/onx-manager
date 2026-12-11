import { Icon } from "@/components/ui/Icon";

/** Shared show/hide affordance for credential inputs in exposure forms. */
export function PasswordVisibilityToggle({
  visible,
  onToggle,
}: {
  visible: boolean;
  onToggle: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onToggle}
      aria-label={visible ? "Hide token" : "Show token"}
      className="absolute right-2.5 top-1/2 -translate-y-1/2 text-text-muted hover:text-text-primary p-1"
    >
      <Icon name={visible ? "eye-off" : "eye"} size={15} />
    </button>
  );
}

/**
 * Labels the playit.gg agent as instance-wide when it is referenced from a
 * single server's exposure screen, and links to the instance-wide
 * administration surface.
 */
export function SharedInstanceAgentNote({
  settingsHref = "/settings?tab=integrations",
}: {
  settingsHref?: string;
}) {
  return (
    <div
      data-testid="shared-instance-agent-note"
      className="rounded-lg border border-border-default bg-surface-page p-3 space-y-1 text-xs text-text-secondary"
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className="inline-flex items-center gap-1.5 rounded-full border border-accent-primary/30 bg-accent-primary/10 px-2.5 py-0.5 text-[11px] font-semibold text-accent-primary">
          <Icon name="globe" size={12} />
          <span>Shared Instance Agent</span>
        </span>
      </div>
      <p>
        This playit.gg agent is shared by the panel and every server on this
        instance. Resetting it disconnects all playit tunnels until it is
        claimed again.
      </p>
      <a
        href={settingsHref}
        className="inline-flex items-center gap-1 font-medium text-accent-primary hover:underline"
      >
        <span>Manage in Settings → Remote &amp; Access</span>
        <Icon name="external" size={12} />
      </a>
    </div>
  );
}
