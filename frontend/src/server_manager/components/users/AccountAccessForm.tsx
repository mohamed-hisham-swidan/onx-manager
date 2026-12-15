import { useState } from "react";
import { Button } from "@/components/ui/Button";
import { Icon } from "@/components/ui/Icon";
import { RoleScopeSelector } from "@/server_manager/components/RoleScopeSelector";
import { ROLE_LABELS } from "@/hooks/useAuthPermissions";
import type { UserResponse } from "@/types";
import type { ServerResponse } from "@/server_manager/types";
import {
  useAccountAccessFormState,
  buildCreateInvitePayload,
  type AccountAccessFormValues,
} from "./accountAccessUtils";

export type AccountAccessFormMode = "create" | "edit" | "invite";

export interface AccountAccessFormProps {
  mode: AccountAccessFormMode;
  allowOwner: boolean;
  servers: ServerResponse[];
  isLoadingServers?: boolean;
  serversError?: boolean;
  disabled?: boolean;
  error?: string | null;
  submitLabel: string;
  pendingLabel?: string;
  initialUser?: UserResponse | null;
  onCancel: () => void;
  onSubmit: (values: AccountAccessFormValues) => void;
}

const inputClassName =
  "w-full rounded-lg border border-border-default bg-surface-page px-3 py-2 text-sm text-text-primary focus:outline-hidden focus:ring-2 focus:ring-border-focus disabled:opacity-60";
const labelClassName = "mb-1.5 block text-xs font-medium text-text-secondary";

export function AccountAccessForm({
  mode,
  allowOwner,
  servers,
  isLoadingServers = false,
  serversError = false,
  disabled = false,
  error = null,
  submitLabel,
  pendingLabel,
  initialUser = null,
  onCancel,
  onSubmit,
}: AccountAccessFormProps) {
  const state = useAccountAccessFormState(initialUser);
  const { values } = state;
  const [showPassword, setShowPassword] = useState(false);
  const invite = mode === "invite" ? buildCreateInvitePayload(values) : null;

  const leftTitle = mode === "invite" ? "Invitation Details" : "Account Details";
  const leftDescription =
    mode === "invite"
      ? "Choose who can use this link and how long it stays valid."
      : mode === "edit"
        ? "Update this person's details and whether they can sign in."
        : "Set the sign-in details for the new account.";

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    onSubmit(values);
  };

  return (
    <form id="account-access-form" onSubmit={handleSubmit} className="space-y-5">
      {error && (
        <div
          role="alert"
          className="rounded-lg bg-status-danger-bg border border-status-danger-border px-4 py-3 text-sm text-status-danger"
        >
          {error}
        </div>
      )}

      <div className="space-y-5">
        <section
          aria-labelledby="account-access-details-heading"
          className="rounded-xl border border-border-subtle bg-surface-card p-5 shadow-2xs space-y-4"
        >
          <div>
            <h3
              id="account-access-details-heading"
              className="text-base font-semibold text-text-primary"
            >
              {leftTitle}
            </h3>
            <p className="mt-1 text-sm text-text-secondary">{leftDescription}</p>
          </div>

          {mode === "create" && (
            <>
              <div>
                <label htmlFor="add-user-username" className={labelClassName}>
                  Username *
                </label>
                <input
                  id="add-user-username"
                  type="text"
                  required
                  value={values.username}
                  onChange={(e) => state.setUsername(e.target.value)}
                  disabled={disabled}
                  placeholder="alex"
                  className={inputClassName}
                />
              </div>

              <div>
                <label htmlFor="add-user-display" className={labelClassName}>
                  Display Name
                </label>
                <input
                  id="add-user-display"
                  type="text"
                  value={values.displayName}
                  onChange={(e) => state.setDisplayName(e.target.value)}
                  disabled={disabled}
                  placeholder="Alex"
                  className={inputClassName}
                />
              </div>

              <div>
                <label htmlFor="add-user-email" className={labelClassName}>
                  Email (optional)
                </label>
                <input
                  id="add-user-email"
                  type="email"
                  value={values.email}
                  onChange={(e) => state.setEmail(e.target.value)}
                  disabled={disabled}
                  placeholder="alex@example.com"
                  className={inputClassName}
                />
              </div>

              <div>
                <label htmlFor="add-user-password" className={labelClassName}>
                  Temporary Password (min 8 chars) *
                </label>
                <div className="relative">
                  <input
                    id="add-user-password"
                    type={showPassword ? "text" : "password"}
                    required
                    minLength={8}
                    value={values.password}
                    onChange={(e) => state.setPassword(e.target.value)}
                    disabled={disabled}
                    placeholder="********"
                    className={`${inputClassName} pr-11`}
                  />
                  <button
                    type="button"
                    aria-label={showPassword ? "Hide password" : "Show password"}
                    onClick={() => setShowPassword((v) => !v)}
                    disabled={disabled}
                    className="absolute inset-y-0 right-0 flex items-center px-3 text-text-muted hover:text-text-primary cursor-pointer disabled:opacity-50"
                  >
                    <Icon name={showPassword ? "eye-off" : "eye"} size={18} />
                  </button>
                </div>
                <p className="mt-1.5 text-[11px] text-text-muted">
                  Use at least 8 characters. {values.password.length} entered.
                </p>
              </div>
            </>
          )}

          {mode === "edit" && initialUser && (
            <>
              <div>
                <label htmlFor="edit-user-username" className={labelClassName}>
                  Username
                </label>
                <input
                  id="edit-user-username"
                  type="text"
                  readOnly
                  value={initialUser.username || initialUser.user_id}
                  className={`${inputClassName} bg-surface-muted text-text-secondary`}
                />
                <p className="mt-1.5 text-[11px] text-text-muted">
                  Usernames cannot be changed here.
                </p>
              </div>

              <div>
                <label htmlFor="edit-user-display" className={labelClassName}>
                  Display Name
                </label>
                <input
                  id="edit-user-display"
                  type="text"
                  value={values.displayName}
                  onChange={(e) => state.setDisplayName(e.target.value)}
                  disabled={disabled}
                  className={inputClassName}
                />
              </div>

              <div>
                <label htmlFor="edit-user-email" className={labelClassName}>
                  Email (optional)
                </label>
                <input
                  id="edit-user-email"
                  type="email"
                  value={values.email}
                  onChange={(e) => state.setEmail(e.target.value)}
                  disabled={disabled}
                  placeholder="alex@example.com"
                  className={inputClassName}
                />
              </div>

              <label className="flex items-center gap-2.5 rounded-lg border border-border-subtle bg-surface-muted px-3.5 py-3 text-sm text-text-primary cursor-pointer">
                <input
                  type="checkbox"
                  checked={values.isActive}
                  disabled={disabled}
                  onChange={(e) => state.setIsActive(e.target.checked)}
                  className="h-4 w-4 rounded border-border-default accent-accent-primary shrink-0"
                />
                <span>Account Active</span>
              </label>
            </>
          )}

          {mode === "invite" && (
            <div className="grid grid-cols-1 @lg/form:grid-cols-2 gap-4">
              <div>
                <label htmlFor="invite-email" className={labelClassName}>
                  Email Address (optional)
                </label>
                <input
                  id="invite-email"
                  type="email"
                  value={values.email}
                  onChange={(e) => state.setEmail(e.target.value)}
                  disabled={disabled}
                  placeholder="teammate@example.org"
                  className={inputClassName}
                />
                <p className="mt-1.5 text-[11px] text-text-muted">
                  Leave empty if anyone with the link may register.
                </p>
              </div>

              <div>
                <label htmlFor="invite-expiry" className={labelClassName}>
                  Expires In
                </label>
                <select
                  id="invite-expiry"
                  value={values.expiresInHours}
                  onChange={(e) => state.setExpiresInHours(Number(e.target.value))}
                  disabled={disabled}
                  className={inputClassName}
                >
                  <option value={1}>1 Hour</option>
                  <option value={24}>24 Hours</option>
                  <option value={48}>48 Hours (Default)</option>
                  <option value={168}>7 Days</option>
                </select>
                <p className="mt-1.5 text-[11px] text-text-muted">
                  Invitations are single-use and stop working after they expire.
                </p>
              </div>
            </div>
          )}
        </section>

        <section
          aria-labelledby="account-access-role-heading"
          className="rounded-xl border border-border-subtle bg-surface-card p-5 shadow-2xs space-y-4"
        >
          <div>
            <h3
              id="account-access-role-heading"
              className="text-base font-semibold text-text-primary"
            >
              Role &amp; Server Access
            </h3>
            <p className="mt-1 text-sm text-text-secondary">
              Choose the role, which servers are in scope, and any capabilities to restrict.
            </p>
          </div>

          <RoleScopeSelector
            role={values.role}
            onRoleChange={state.setRole}
            allowOwner={allowOwner}
            allServersAccess={values.allServersAccess}
            onAllServersAccessChange={state.setAllServersAccess}
            serverIds={values.serverIds}
            onServerIdsChange={state.setServerIds}
            deniedPermissions={values.deniedPermissions}
            onDeniedPermissionsChange={state.setDeniedPermissions}
            servers={servers}
            isLoadingServers={isLoadingServers}
            serversError={serversError}
            disabled={disabled}
          />
        </section>
      </div>

      {invite && <section aria-label="Invitation review" className="space-y-1 text-sm text-text-secondary wrap-anywhere">
        <h3 className="text-base font-semibold text-text-primary">Review invitation</h3>
        <p><strong>{invite.email || "Anyone with the link"}</strong> can register once within {invite.expires_in_hours} hours as {ROLE_LABELS[values.role]}.</p>
        <p>Servers: {invite.all_servers_access ? "All current and future servers" : invite.server_ids?.map((id) => servers.find((s) => s.server_id === id)?.name ?? id).join(", ") || "No servers selected"}</p>
        <p>Restrictions: {invite.denied_permissions?.join(", ") || "Default role capabilities"}</p>
      </section>}

      <div
        data-testid="account-access-actions"
        className={`${invite ? "" : "[@media(min-height:40rem)]:sticky bottom-3 z-10"} flex flex-wrap items-center justify-end gap-3 rounded-xl border border-border-subtle bg-surface-card px-4 py-3 shadow-2xs`}
      >
        <Button
          type="button"
          variant="secondary"
          size="md"
          onClick={onCancel}
          disabled={disabled}
        >
          Cancel
        </Button>
        <Button type="submit" variant="primary" size="md" disabled={disabled}>
          {disabled && pendingLabel ? pendingLabel : submitLabel}
        </Button>
      </div>
    </form>
  );
}
