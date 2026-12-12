import { useState, useRef } from "react";
import cloudflareLogo from "@/assets/providers/cloudflare.png";
import playitLogo from "@/assets/providers/playit.png";
import { Icon } from "@/components/ui/Icon";
import { Modal } from "@/components/ui/Modal";
import { PlayitClaimCard } from "@/server_manager/components/PlayitClaimCard";
import {
  ExposureMethodCards,
  type ExposureMethodCardItem,
} from "@/server_manager/components/exposure/ExposureMethodCards";
import { PasswordVisibilityToggle } from "@/server_manager/components/exposure/ExposurePrimitives";
import { useSyncedDraft } from "@/server_manager/components/exposure/useSyncedDraft";
import type {
  ExposureMethodType,
  ServerExposureResponse,
  AgentStatusResponse,
  ClaimAction,
} from "@/types";

const EXPOSURE_METHODS: ReadonlyArray<ExposureMethodCardItem> = [
  {
    id: "none",
    icon: { kind: "icon", name: "lock" },
    title: "Not Exposed",
    description: "LAN or private VPN",
  },
  {
    id: "playit",
    icon: { kind: "image", src: playitLogo, alt: "playit.gg" },
    title: "playit.gg",
    description: "Works behind CGNAT",
  },
  {
    id: "port_forward",
    icon: { kind: "icon", name: "port-forward" },
    title: "Port Forward",
    description: "Manual or UPnP",
  },
  {
    id: "cloudflare_tcp",
    icon: { kind: "image", src: cloudflareLogo, alt: "Cloudflare" },
    title: "Cloudflare TCP",
    description: "Requires a player client",
  },
];

const FQDN_REGEX = /^([a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,}$/;

function isValidFQDN(val: string): boolean {
  const clean = val.trim().toLowerCase();
  return clean.length >= 4 && clean.length <= 253 && FQDN_REGEX.test(clean);
}

export interface ServerExposureMethodSelectorProps {
  exposure: ServerExposureResponse | null | undefined;
  agent: AgentStatusResponse | null | undefined;
  draftMethod: ExposureMethodType;
  onSelectMethod: (method: ExposureMethodType) => void;
  onSaveExposure: (params: {
    method: ExposureMethodType;
    desired_state: "ENABLED" | "DISABLED";
    cloudflare_mode?: "quick" | "subdomain" | "tcp" | null;
    cloudflare_token?: string;
    hostname?: string;
    subdomain_prefix?: string | null;
    base_domain?: string | null;
    srv_record_enabled?: boolean;
    external_port?: number | null;
    acknowledged_warning?: boolean;
  }) => Promise<void> | void;
  onGenerateClaim: (action: ClaimAction) => Promise<void>;
  onResetAgent: () => Promise<void>;
  cleanupError?: string;
  isUpdating?: boolean;
  isGeneratingClaim?: boolean;
  isResettingAgent?: boolean;
  isReadOnly?: boolean;
  canManageHostAgent?: boolean;
}

export function ServerExposureMethodSelector({
  exposure,
  agent,
  draftMethod,
  onSelectMethod,
  onSaveExposure,
  onGenerateClaim,
  onResetAgent,
  cleanupError,
  isUpdating = false,
  isGeneratingClaim = false,
  isResettingAgent = false,
  isReadOnly = false,
  canManageHostAgent = true,
}: ServerExposureMethodSelectorProps) {
  // Local form inputs
  const [cloudflareMode, setCloudflareMode] = useState<"tcp" | "quick" | "subdomain">(
    exposure?.cloudflare_mode ?? "tcp",
  );
  const [cloudflareToken, setCloudflareToken] = useState("");
  const [hostname, setHostname] = useState("");
  const [forwardHost, setForwardHost] = useState("");
  const [externalPort, setExternalPort] = useState("");
  const [forwardAlias, setForwardAlias] = useState("");
  const java = exposure?.targets.find((target) => target.service_type === "java");
  const hostPort = exposure?.allocated_game_port ?? java?.local_port;
  const publicHost = forwardHost.trim();
  const validHost = !publicHost || isValidFQDN(publicHost) || (
    /^\d{1,3}(\.\d{1,3}){3}$/.test(publicHost) &&
    publicHost.split(".").every((part) => Number(part) <= 255)
  );
  const alias = publicHost ? "" : forwardAlias.trim();
  const validAlias = !alias || (isValidFQDN(alias) && alias.split(".").length >= 3);
  const validPort = !externalPort || (
    /^\d{1,5}$/.test(externalPort) && Number(externalPort) > 0 && Number(externalPort) <= 65535
  );
  const [subdomainPrefix, setSubdomainPrefix] = useState(exposure?.subdomain_prefix ?? "");
  const [baseDomain, setBaseDomain] = useState(exposure?.base_domain ?? "");
  const [srvRecordEnabled, setSrvRecordEnabled] = useState(Boolean(exposure?.srv_record_enabled));
  const [showToken, setShowToken] = useState(false);
  const [acknowledgedWarning, setAcknowledgedWarning] = useState(false);
  const [isRotatingToken, setIsRotatingToken] = useState(false);
  const [hasDirtyFields, setHasDirtyFields] = useState(false);

  // Method switch confirmation state (F-75-17)
  const [pendingMethod, setPendingMethod] = useState<ExposureMethodType | null>(null);
  const [switchConfirmInput, setSwitchConfirmInput] = useState("");

  const firstInputRef = useRef<HTMLInputElement>(null);
  const switchInputRef = useRef<HTMLInputElement>(null);

  // Sync draft state from server exposure only when user has not dirtied the form
  useSyncedDraft(exposure, hasDirtyFields, (syncedExposure) => {
    if (syncedExposure.cloudflare_mode && syncedExposure.cloudflare_mode !== "quick") {
      setCloudflareMode(syncedExposure.cloudflare_mode);
    }
    if (syncedExposure.subdomain_prefix !== undefined) {
      setSubdomainPrefix(syncedExposure.subdomain_prefix ?? "");
    }
    if (syncedExposure.base_domain !== undefined) {
      setBaseDomain(syncedExposure.base_domain ?? "");
    }
    if (syncedExposure.srv_record_enabled !== undefined) {
      setSrvRecordEnabled(Boolean(syncedExposure.srv_record_enabled));
    }
    if (syncedExposure.method === "port_forward") {
      setForwardHost(syncedExposure.upnp_status === "MANUAL" ? syncedExposure.base_domain ?? "" : "");
      setExternalPort(java?.public_address?.split(":")[1] ?? "");
      setForwardAlias(syncedExposure.subdomain_prefix && syncedExposure.base_domain
        ? `${syncedExposure.subdomain_prefix}.${syncedExposure.base_domain}` : "");
    }
    if (syncedExposure.method === "cloudflare_tcp" && java?.public_address && !hostname) {
      const cleanHost = java.public_address
        .replace(/^https?:\/\//, "")
        .split(":")[0];
      setHostname(cleanHost);
    }
  });

  const isCurrentEnabled = exposure?.desired_state === "ENABLED";
  const hasActiveTargets = Boolean(
    exposure?.targets?.some((t) => t.status === "ACTIVE")
  );

  // Method card click with safety guard (F-75-17)
  const handleCardClick = (method: ExposureMethodType) => {
    if (isReadOnly || method === draftMethod) return;

    // Check if live active tunnels exist on current method
    if (isCurrentEnabled && hasActiveTargets && exposure?.method !== method && exposure?.method !== "none") {
      setPendingMethod(method);
      setSwitchConfirmInput("");
      return;
    }

    onSelectMethod(method);
    setTimeout(() => firstInputRef.current?.focus(), 50);
  };

  const handleConfirmSwitch = () => {
    if (!pendingMethod) return;
    onSelectMethod(pendingMethod);
    setPendingMethod(null);
    setSwitchConfirmInput("");
    setTimeout(() => firstInputRef.current?.focus(), 50);
  };



  const handleSave = () => {
    if (isReadOnly || isUpdating) return;

    if (draftMethod === "none") {
      onSaveExposure({
        method: "none",
        desired_state: "DISABLED",
      });
      return;
    }

    if (draftMethod === "playit") {
      onSaveExposure({
        method: "playit",
        desired_state: "ENABLED",
      });
      return;
    }

    if (draftMethod === "port_forward") {
      onSaveExposure({
        method: "port_forward",
        desired_state: "ENABLED",
        hostname: publicHost || undefined,
        external_port: externalPort ? Number(externalPort) : undefined,
        subdomain_prefix: alias ? alias.split(".")[0] : undefined,
        base_domain: alias ? alias.slice(alias.indexOf(".") + 1) : undefined,
        srv_record_enabled: srvRecordEnabled && Boolean(alias || isValidFQDN(publicHost)),
      });
      return;
    }

    if (draftMethod === "cloudflare_tcp") {
      if (cloudflareMode === "quick") {
        onSaveExposure({
          method: "cloudflare_tcp",
          desired_state: "ENABLED",
          cloudflare_mode: "quick",
          acknowledged_warning: true,
        });
        return;
      }
      if (cloudflareMode === "subdomain") {
        const sub = subdomainPrefix.trim().toLowerCase();
        const dom = baseDomain.trim().toLowerCase();
        const combinedHost = sub && dom ? `${sub}.${dom}` : hostname.trim().toLowerCase();
        if (!isValidFQDN(combinedHost) || !acknowledgedWarning) return;
        onSaveExposure({
          method: "cloudflare_tcp",
          desired_state: "ENABLED",
          cloudflare_mode: "subdomain",
          cloudflare_token: cloudflareToken.trim() || undefined,
          hostname: combinedHost,
          subdomain_prefix: sub || undefined,
          base_domain: dom || undefined,
          srv_record_enabled: srvRecordEnabled,
          acknowledged_warning: true,
        });
        return;
      }
      if (!isValidFQDN(hostname) || !acknowledgedWarning) return;
      onSaveExposure({
        method: "cloudflare_tcp",
        desired_state: "ENABLED",
        cloudflare_token: cloudflareToken.trim() || undefined,
        hostname: hostname.trim().toLowerCase(),
        acknowledged_warning: true,
      });
    }
  };

  const isReclaimRequired = exposure?.aggregate_status === "RECLAIM_REQUIRED";

  return (
    <section aria-label="Network Exposure Method" className="@container space-y-4 rounded-xl border border-border-subtle bg-surface-card p-4 sm:p-5">
      <div className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-semibold text-text-primary">
            Exposure Method
          </h3>
          {isReadOnly && (
            <span className="text-[11px] text-text-muted italic">
              View-only mode
            </span>
          )}
        </div>

        <ExposureMethodCards
          methods={EXPOSURE_METHODS}
          selectedId={draftMethod}
          disabled={isReadOnly}
          onSelect={(id) => handleCardClick(id as ExposureMethodType)}
          gridClassName="grid grid-cols-1 gap-2 @xs:grid-cols-2 @3xl:grid-cols-4"
        />
      </div>

      {/* Configuration Panel for Selected Draft Method */}
      {!isReadOnly && (draftMethod !== "none" || isCurrentEnabled) && (
        <div className="space-y-3 border-t border-border-subtle pt-3">
          {draftMethod === "none" && (
            <div className="flex flex-wrap items-center justify-between gap-3">
              <p className="text-xs text-text-secondary">
                Saving this change removes public access. Players can still connect over LAN or a private VPN.
              </p>
              <button
                type="button"
                onClick={handleSave}
                disabled={isUpdating}
                className="rounded-lg border border-status-danger-border px-3 py-1.5 text-xs font-medium text-status-danger transition-colors hover:bg-status-danger-bg disabled:opacity-50"
              >
                {isUpdating ? "Disabling..." : "Save & Disable Exposure"}
              </button>
            </div>
          )}

          {/* playit.gg Form */}
          {draftMethod === "playit" && (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center gap-3 text-xs text-text-secondary">
                <span>Shared agent: {isReclaimRequired ? "Reauthorize" : agent?.claimed
                  ? agent.process_status.toLowerCase() : "Not claimed"}</span>
                {canManageHostAgent && agent?.claimed && !isReclaimRequired && (
                  <a className="font-medium text-text-accent hover:underline" href="/settings?tab=access">
                    Host Agent Settings →
                  </a>
                )}
                {agent?.claimed && !isReclaimRequired && (
                  <button type="button" onClick={handleSave} disabled={isUpdating}
                    aria-label="Save & Apply playit.gg Exposure"
                    className="ml-auto rounded-lg bg-accent-primary px-3 py-2 font-medium text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50">
                    {isUpdating ? "Applying…" : exposure?.method === "playit" && isCurrentEnabled ? "Reapply" : "Enable"}
                  </button>
                )}
              </div>
              {(!agent?.claimed || isReclaimRequired) && (
                canManageHostAgent ? (
                  <PlayitClaimCard
                    claimed={Boolean(agent?.claimed) && !isReclaimRequired}
                    claimActive={Boolean(agent?.claim_active)}
                    claimCode={agent?.claim_code}
                    claimUrl={agent?.claim_url}
                    claimExpiresAt={agent?.claim_expires_at}
                    cleanupError={cleanupError}
                    onGenerateClaim={onGenerateClaim}
                    isGenerating={isGeneratingClaim}
                    onResetAgent={onResetAgent}
                    isResetting={isResettingAgent}
                    title={
                      isReclaimRequired
                        ? "playit.gg Re-Authorization Required"
                        : "playit.gg Game Server Tunnel"
                    }
                    description={
                      isReclaimRequired
                        ? "The host playit.gg credentials must be re-authorized to restore public tunnels."
                        : "A playit claim authorizes this host to publish Minecraft game servers through encrypted edge tunnels."
                    }
                    showSharedInstanceLabel
                  />
                ) : (
                  <div className="rounded-lg border border-status-warning-border bg-status-warning-bg/50 p-4 text-xs text-text-secondary space-y-1">
                    <div className="flex items-center gap-2 font-semibold text-status-warning">
                      <Icon name="lock" size={14} />
                      <span>Host Owner Authorization Required</span>
                    </div>
                    <p>
                      Only the panel Owner or Administrator can authorize or reset the host playit.gg agent.
                    </p>
                  </div>
                )
              )}

            </div>
          )}

          {draftMethod === "port_forward" && (
            <div className="space-y-3 text-xs text-text-secondary">
              <div className="flex flex-wrap items-end gap-3">
                <label className="min-w-0 flex-1 basis-48 space-y-1">
                  <span>Public address</span>
                  <input ref={firstInputRef} value={forwardHost} maxLength={253}
                    placeholder="Auto-detect via UPnP" aria-invalid={!validHost}
                    onChange={(e) => { setHasDirtyFields(true); setForwardHost(e.target.value); }}
                    className="block w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 font-mono text-text-primary" />
                </label>
                <label className="space-y-1">
                  <span>External port</span>
                  <input inputMode="numeric" value={externalPort} maxLength={5}
                    placeholder={hostPort ? String(hostPort) : "Auto"} aria-invalid={!validPort}
                    onChange={(e) => { setHasDirtyFields(true); setExternalPort(e.target.value); }}
                    className="block w-28 rounded-lg border border-border-default bg-surface-page px-3 py-2 font-mono text-text-primary" />
                </label>
                <button type="button" onClick={handleSave} disabled={isUpdating || !validHost || !validPort || !validAlias}
                  className="rounded-lg bg-accent-primary px-4 py-2 font-medium text-accent-contrast-text hover:bg-accent-hover disabled:opacity-50">
                  {isUpdating ? "Saving…" : "Save"}
                </button>
              </div>
              {!validHost && <p role="alert">Enter an IPv4 address or domain without a port.</p>}
              {!validPort && <p role="alert">Use a port from 1 to 65535.</p>}
              <p>
                {publicHost ? "Manual setup." : "Leave the address blank for UPnP, or enter a public IPv4 address or domain."}{" "}
                {hostPort ? <>Forward TCP <strong>{externalPort || hostPort}</strong> on your router to the server host’s LAN IP, port <strong>{hostPort}</strong>.</>
                  : "Start the server to allocate a host port."}
              </p>
              {!publicHost && (
                <details>
                  <summary className="cursor-pointer text-text-accent">DNS alias</summary>
                  <input aria-label="DNS alias" value={forwardAlias} placeholder="play.example.com"
                    aria-invalid={!validAlias} maxLength={253}
                    onChange={(e) => { setHasDirtyFields(true); setForwardAlias(e.target.value); }}
                    className="mt-2 w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 font-mono text-text-primary" />
                  {!validAlias && <p role="alert">Enter a subdomain such as play.example.com.</p>}
                </details>
              )}
              {(isValidFQDN(publicHost) || (alias && validAlias)) && (
                <label className="flex items-center gap-2">
                  <input type="checkbox" checked={srvRecordEnabled}
                    onChange={(e) => { setHasDirtyFields(true); setSrvRecordEnabled(e.target.checked); }} />
                  SRV helper
                </label>
              )}
            </div>
          )}

          {/* Cloudflare TCP Form with Mandatory Warning & Checkbox (F-75-03) */}
          {draftMethod === "cloudflare_tcp" && (
            <div className="space-y-4">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-xs font-semibold text-text-secondary">Tunnel Mode:</span>
                {(["tcp", "subdomain", "quick"] as const).map((modeKey) => (
                  <button
                    key={modeKey}
                    type="button"
                    data-testid={`cf-mode-${modeKey}-btn`}
                    onClick={() => setCloudflareMode(modeKey)}
                    className={`rounded-lg px-2.5 py-1 text-xs font-medium border transition-colors cursor-pointer ${
                      cloudflareMode === modeKey
                        ? "border-accent-primary bg-accent-primary/15 text-accent-primary"
                        : "border-border-default bg-surface-card text-text-secondary hover:bg-surface-hover"
                    }`}
                  >
                    {modeKey === "quick"
                      ? "Quick Preview (No Domain)"
                      : modeKey === "subdomain"
                        ? "Custom Subdomain + SRV"
                        : "Named Tunnel (Token)"}
                  </button>
                ))}
              </div>

              {cloudflareMode === "quick" ? (
                <div
                  data-testid="cf-quick-tcp-blocked"
                  role="alert"
                  className="space-y-2.5 rounded-xl border border-status-warning-border bg-status-warning-bg p-4"
                >
                  <div className="flex items-center gap-2 text-xs font-semibold uppercase tracking-wider text-status-warning">
                    <Icon name="alert" size={16} />
                    <span>Quick Tunnels Do Not Support Raw TCP Minecraft</span>
                  </div>
                  <p className="text-xs text-text-secondary leading-relaxed">
                    Quick Tunnels only carry web traffic, not Minecraft. Use <strong>Playit.gg</strong> or a named Cloudflare tunnel instead.
                  </p>
                </div>
              ) : (
                <>
              {/* Amber Player Warning Banner */}
              <div
                role="alert"
                className="p-4 rounded-xl bg-status-warning-bg border border-status-warning-border space-y-2"
              >
                <div className="flex items-center gap-2 text-status-warning font-semibold text-xs uppercase tracking-wider">
                  <Icon name="alert" size={16} />
                  <span>Mandatory Player Software Requirement</span>
                </div>
                <p className="text-xs text-status-warning leading-relaxed">
                  Players must install the <strong>Modflared</strong> client mod or run <code>cloudflared access tcp</code> to connect.
                </p>
              </div>

              {cloudflareMode === "subdomain" && (
                <div
                  data-testid="cf-subdomain-fields"
                  className="grid grid-cols-1 md:grid-cols-2 gap-4 rounded-xl border border-border-subtle bg-surface-muted p-3.5"
                >
                  <div className="space-y-1.5">
                    <label
                      htmlFor="cloudflare-subdomain-prefix"
                      className="block text-xs font-semibold text-text-secondary"
                    >
                      Subdomain Prefix <span className="text-status-danger">*</span>
                    </label>
                    <input
                      id="cloudflare-subdomain-prefix"
                      type="text"
                      value={subdomainPrefix}
                      onChange={(e) => setSubdomainPrefix(e.target.value)}
                      placeholder="mc"
                      className="w-full px-3 py-2 rounded-lg border border-border-default bg-surface-card text-text-primary text-xs font-mono focus:ring-2 focus:ring-accent-primary focus:border-transparent outline-none transition-all"
                    />
                  </div>
                  <div className="space-y-1.5">
                    <label
                      htmlFor="cloudflare-base-domain"
                      className="block text-xs font-semibold text-text-secondary"
                    >
                      Base Domain <span className="text-status-danger">*</span>
                    </label>
                    <input
                      id="cloudflare-base-domain"
                      type="text"
                      value={baseDomain}
                      onChange={(e) => setBaseDomain(e.target.value)}
                      placeholder="example.com"
                      className="w-full px-3 py-2 rounded-lg border border-border-default bg-surface-card text-text-primary text-xs font-mono focus:ring-2 focus:ring-accent-primary focus:border-transparent outline-none transition-all"
                    />
                  </div>
                  <div className="md:col-span-2">
                    <label className="flex items-center gap-2 cursor-pointer">
                      <input
                        id="cloudflare-srv-record-enabled"
                        type="checkbox"
                        checked={srvRecordEnabled}
                        onChange={(e) => setSrvRecordEnabled(e.target.checked)}
                        className="h-4 w-4 rounded border-border-default text-accent-primary focus:ring-accent-primary"
                      />
                      <span className="text-xs text-text-secondary font-medium">
                        Enable Minecraft DNS SRV record hint (<code className="font-mono">_minecraft._tcp</code>)
                      </span>
                    </label>
                  </div>
                </div>
              )}

              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                {/* Hostname */}
                {cloudflareMode !== "subdomain" && (
                  <div className="space-y-1.5">
                    <label
                      htmlFor="cloudflare-tcp-hostname"
                      className="block text-xs font-semibold text-text-secondary"
                    >
                      Custom Domain / FQDN <span className="text-status-danger">*</span>
                    </label>
                    <input
                      ref={firstInputRef}
                      id="cloudflare-tcp-hostname"
                      type="text"
                      value={hostname}
                      onChange={(e) => setHostname(e.target.value)}
                      placeholder="play.example.com"
                      className="w-full px-3 py-2 rounded-lg border border-border-default bg-surface-card text-text-primary text-xs font-mono focus:ring-2 focus:ring-accent-primary focus:border-transparent outline-none transition-all"
                    />
                    {hostname && !isValidFQDN(hostname) ? (
                      <p className="text-[11px] text-status-danger">
                        Please enter a valid fully-qualified domain name (e.g. play.example.com).
                      </p>
                    ) : (
                      <p className="text-[11px] text-text-muted">
                        Must be an active zone in your Cloudflare account.
                      </p>
                    )}
                  </div>
                )}

                {/* Cloudflare Token */}
                <div className="space-y-1.5">
                  <label
                    htmlFor="cloudflare-tcp-token"
                    className="block text-xs font-semibold text-text-secondary"
                  >
                    Cloudflare API Token {exposure?.has_cloudflare_credentials && !isRotatingToken && !isReclaimRequired ? "(Stored)" : <span className="text-status-danger">*</span>}
                  </label>
                  <div className="relative">
                    <input
                      id="cloudflare-tcp-token"
                      type={showToken ? "text" : "password"}
                      value={cloudflareToken}
                      onChange={(e) => setCloudflareToken(e.target.value)}
                      placeholder={
                        exposure?.has_cloudflare_credentials && !isRotatingToken && !isReclaimRequired
                          ? "••••••••••••••••••••••••••••••••"
                          : "Enter Cloudflare API token..."
                      }
                      className="w-full px-3 py-2 pr-10 rounded-lg border border-border-default bg-surface-card text-text-primary text-xs font-mono focus:ring-2 focus:ring-accent-primary focus:border-transparent outline-none transition-all"
                    />
                    <PasswordVisibilityToggle
                      visible={showToken}
                      onToggle={() => setShowToken(!showToken)}
                    />
                  </div>
                  <p className="text-[11px] text-text-muted">
                    Requires <code>Zone.DNS:Edit</code> and <code>Account.Cloudflare Tunnel:Edit</code> scopes.
                  </p>
                </div>
              </div>

              {/* Mandatory Checkbox Gate (F-75-03) */}
              <div className="pt-1">
                <label className="flex items-start gap-2.5 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={acknowledgedWarning}
                    onChange={(e) => setAcknowledgedWarning(e.target.checked)}
                    className="mt-0.5 h-4 w-4 rounded border-border-default text-accent-primary focus:ring-accent-primary"
                  />
                  <span className="text-xs text-text-secondary font-medium">
                    I understand that players must use Modflared or cloudflared client to connect.
                  </span>
                </label>
              </div>

              <div className="flex items-center gap-3 pt-2">
                <button
                  type="button"
                  onClick={handleSave}
                  disabled={
                    isUpdating ||
                    !isValidFQDN(
                      cloudflareMode === "subdomain"
                        ? subdomainPrefix.trim() && baseDomain.trim()
                          ? `${subdomainPrefix.trim()}.${baseDomain.trim()}`
                          : hostname
                        : hostname,
                    ) ||
                    !acknowledgedWarning ||
                    (!cloudflareToken && (!exposure?.has_cloudflare_credentials || isRotatingToken || isReclaimRequired))
                  }
                  className="px-4 py-2 rounded-lg bg-accent-primary hover:bg-accent-hover text-accent-contrast-text text-xs font-medium transition-colors disabled:opacity-50 shadow-xs"
                >
                  {isUpdating ? "Configuring..." : "Enable Cloudflare Tunnel"}
                </button>

                {exposure?.has_cloudflare_credentials && !isRotatingToken && !isReclaimRequired && (
                  <button
                    type="button"
                    onClick={() => {
                      setIsRotatingToken(true);
                      setCloudflareToken("");
                    }}
                    className="px-3 py-2 rounded-lg border border-border-default text-xs font-medium text-text-secondary hover:bg-surface-hover transition-colors"
                  >
                    Rotate Token
                  </button>
                )}
              </div>
                </>
              )}
            </div>
          )}
        </div>
      )}

      {/* Method Switch Typed Confirmation Modal (F-75-17) */}
      <Modal
        open={Boolean(pendingMethod)}
        onClose={() => {
          setPendingMethod(null);
          setSwitchConfirmInput("");
        }}
        title={
          <div className="flex items-center gap-2 text-status-warning">
            <Icon name="alert" size={20} />
            <span>Switch Exposure Method?</span>
          </div>
        }
        description="Changing exposure method will disconnect active tunnels and re-provision targets under the new method. Active player connections will be dropped."
        size="md"
        closeOnBackdrop={false}
        closeOnEscape={true}
        closeButtonAriaLabel="Close dialog"
        initialFocusRef={switchInputRef}
      >
        <form
          onSubmit={(e) => {
            e.preventDefault();
            if (switchConfirmInput.trim() === "SWITCH") {
              handleConfirmSwitch();
            }
          }}
          className="space-y-4"
        >
          <div className="space-y-2 rounded-lg bg-status-warning-bg p-3.5 border border-status-warning-border">
            <label
              htmlFor="switch-typed-input"
              className="block text-xs font-semibold text-text-primary"
            >
              Type <span className="font-mono underline">SWITCH</span> to confirm:
            </label>
            <input
              ref={switchInputRef}
              id="switch-typed-input"
              type="text"
              value={switchConfirmInput}
              onChange={(e) => setSwitchConfirmInput(e.target.value)}
              placeholder='Type "SWITCH"'
              className="w-full px-3 py-2 rounded-lg border border-status-warning-border bg-surface-card text-text-primary text-xs font-mono focus:ring-2 focus:ring-status-warning focus:border-transparent outline-none transition-all"
            />
          </div>

          <div className="flex justify-end gap-3 pt-2">
            <button
              type="button"
              onClick={() => {
                setPendingMethod(null);
                setSwitchConfirmInput("");
              }}
              className="px-4 py-2 rounded-lg border border-border-default text-xs font-medium text-text-secondary hover:bg-surface-hover transition-colors"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={switchConfirmInput.trim() !== "SWITCH"}
              className="px-4 py-2 rounded-lg bg-status-warning hover:opacity-90 text-white text-xs font-medium transition-colors disabled:opacity-40 shadow-xs"
            >
              Switch Method
            </button>
          </div>
        </form>
      </Modal>
    </section>
  );
}
