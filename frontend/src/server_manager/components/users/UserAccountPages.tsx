import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { createAuthenticatedApi } from "@/services/api";
import { Button } from "@/components/ui/Button";
import { Icon } from "@/components/ui/Icon";
import { ErrorState, Skeleton } from "@/components/ui/States";
import { toast } from "@/stores/toastStore";
import {
  ROLE_LABELS,
  normalizeCanonicalRole,
  useAuthPermissions,
} from "@/hooks/useAuthPermissions";
import type { UserResponse } from "@/types";
import { AccountAccessForm } from "./AccountAccessForm";
import {
  buildAdminCreateUserPayload,
  buildCreateInvitePayload,
  buildProfilePatch,
  buildUpdateUserAccessPayload,
  invalidateInviteCaches,
  invalidateUserCaches,
  type AccountAccessFormValues,
} from "./accountAccessUtils";

const USERS_TAB_PATH = "/settings?tab=users";
const INVITATIONS_TAB_PATH = "/settings?tab=invitations";

function BackLink({ to, label = "Back to Users & Invitations" }: { to: string; label?: string }) {
  const navigate = useNavigate();
  return (
    <button
      type="button"
      onClick={() => navigate(to)}
      className="inline-flex items-center gap-1.5 text-sm font-medium text-text-secondary hover:text-text-primary cursor-pointer focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-border-focus rounded-md px-1 py-0.5 -ml-1"
    >
      <Icon name="chevron-left" size={16} className="shrink-0" />
      <span>{label}</span>
    </button>
  );
}

function PageHeading({ title, description }: { title: string; description: string }) {
  return (
    <div>
      <h2 className="text-xl font-semibold text-text-primary">{title}</h2>
      <p className="mt-1 text-sm text-text-secondary">{description}</p>
    </div>
  );
}

function PermissionRequired({ message }: { message: string }) {
  return (
    <div className="rounded-xl border border-status-warning-border bg-status-warning-bg p-6">
      <div className="flex items-start gap-3">
        <Icon name="lock" size={20} className="text-status-warning shrink-0 mt-0.5" />
        <div className="text-sm text-status-warning">
          <p className="font-semibold text-base">Permission Required</p>
          <p className="mt-1 opacity-90">{message}</p>
        </div>
      </div>
    </div>
  );
}

function useServersQuery(enabled: boolean) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  return useQuery({
    queryKey: ["servers"],
    queryFn: () => api.listServers(),
    enabled: enabled && typeof api.listServers === "function",
  });
}

export function AddUserPage() {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const auth = useAuthPermissions();
  const [error, setError] = useState<string | null>(null);

  const {
    data: servers = [],
    isLoading: isLoadingServers,
    isError: serversError,
  } = useServersQuery(auth.canManageUsers);

  const createUserMutation = useMutation({
    mutationFn: (values: AccountAccessFormValues) =>
      api.adminCreateUser(buildAdminCreateUserPayload(values)),
    onSuccess: (created) => {
      invalidateUserCaches(queryClient);
      toast(
        "success",
        "User created",
        `"${created.display_name || created.username}" added as ${ROLE_LABELS[normalizeCanonicalRole(created)]}.`,
      );
      navigate(USERS_TAB_PATH);
    },
    onError: (err) => {
      setError(err instanceof Error ? err.message : "Failed to create user");
    },
  });

  if (auth.isLoading) {
    return (
      <div className="space-y-5">
        <Skeleton className="h-8 w-56" />
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">
          <Skeleton className="h-64 lg:col-span-5 rounded-xl" />
          <Skeleton className="h-64 lg:col-span-7 rounded-xl" />
        </div>
      </div>
    );
  }

  if (!auth.canManageUsers) {
    return (
      <div className="space-y-5">
        <BackLink to={USERS_TAB_PATH} />
        <PermissionRequired message="Only Owners and Administrators can manage team members, roles, and invitations." />
      </div>
    );
  }

  return (
    <div className="space-y-5">
      <BackLink to={USERS_TAB_PATH} />
      <PageHeading
        title="Add User Account"
        description="Directly create an account with a scoped role, server access, and capability limits."
      />
      <AccountAccessForm
        mode="create"
        allowOwner={auth.isOwner}
        servers={servers}
        isLoadingServers={isLoadingServers}
        serversError={serversError}
        disabled={createUserMutation.isPending}
        error={error}
        submitLabel="Create User"
        pendingLabel="Creating..."
        onCancel={() => navigate(USERS_TAB_PATH)}
        onSubmit={(values) => {
          setError(null);
          createUserMutation.mutate(values);
        }}
      />
    </div>
  );
}

export function EditUserPage({ userId }: { userId: string }) {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const auth = useAuthPermissions();
  const [error, setError] = useState<string | null>(null);

  const {
    data: users = [],
    isLoading: isLoadingUsers,
    isError: usersError,
    error: usersErrObj,
    refetch: refetchUsers,
  } = useQuery({
    queryKey: ["users"],
    queryFn: () => api.listUsers(),
    enabled: auth.canManageUsers && typeof api.listUsers === "function",
  });

  const {
    data: servers = [],
    isLoading: isLoadingServers,
    isError: serversError,
  } = useServersQuery(auth.canManageUsers);

  const target: UserResponse | undefined = users.find((u) => u.user_id === userId);
  const canEditTarget = auth.isOwner || !target || normalizeCanonicalRole(target) !== "owner";

  const updateMutation = useMutation({
    mutationFn: async (values: AccountAccessFormValues) => {
      if (!target) throw new Error("No target user selected");
      const profilePatch = buildProfilePatch(target, values);
      if (Object.keys(profilePatch).length > 0) {
        await api.updateUser(target.user_id, profilePatch);
      }
      return api.updateUserAccess(target.user_id, buildUpdateUserAccessPayload(values));
    },
    onSuccess: (updated) => {
      invalidateUserCaches(queryClient);
      toast(
        "success",
        "Permissions updated",
        `Updated access for "${updated.display_name || updated.username}".`,
      );
      navigate(USERS_TAB_PATH);
    },
    onError: (err) => {
      setError(err instanceof Error ? err.message : "Failed to update permissions");
    },
  });

  if (auth.isLoading || (auth.canManageUsers && isLoadingUsers)) {
    return (
      <div className="space-y-5">
        <Skeleton className="h-8 w-56" />
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">
          <Skeleton className="h-64 lg:col-span-5 rounded-xl" />
          <Skeleton className="h-64 lg:col-span-7 rounded-xl" />
        </div>
      </div>
    );
  }

  if (!auth.canManageUsers) {
    return (
      <div className="space-y-5">
        <BackLink to={USERS_TAB_PATH} />
        <PermissionRequired message="Only Owners and Administrators can manage team members, roles, and invitations." />
      </div>
    );
  }

  if (usersError) {
    return (
      <div className="space-y-5">
        <BackLink to={USERS_TAB_PATH} />
        <ErrorState
          message={usersErrObj instanceof Error ? usersErrObj.message : "Failed to load users"}
          onRetry={() => refetchUsers()}
        />
      </div>
    );
  }

  if (!target) {
    return (
      <div className="space-y-5">
        <BackLink to={USERS_TAB_PATH} />
        <div className="rounded-xl border border-dashed border-border-subtle bg-surface-card p-10 text-center">
          <p className="text-sm font-medium text-text-primary">User not found</p>
          <p className="text-xs text-text-muted mt-1 max-w-sm mx-auto">
            This user may have been removed, or the link is out of date.
          </p>
        </div>
      </div>
    );
  }

  if (!canEditTarget) {
    return (
      <div className="space-y-5">
        <BackLink to={USERS_TAB_PATH} />
        <PermissionRequired message="Only an Owner can edit an Owner account." />
      </div>
    );
  }

  return (
    <div className="space-y-5">
      <BackLink to={USERS_TAB_PATH} />
      <PageHeading
        title={`Edit Access: ${target.display_name || target.username || target.user_id} · ${target.username || target.user_id}`}
        description="Saved access changes take effect immediately, including in live console sessions."
      />
      <AccountAccessForm
        key={target.user_id}
        mode="edit"
        allowOwner={auth.isOwner}
        servers={servers}
        isLoadingServers={isLoadingServers}
        serversError={serversError}
        disabled={updateMutation.isPending}
        error={error}
        submitLabel="Save Changes"
        pendingLabel="Saving..."
        initialUser={target}
        onCancel={() => navigate(USERS_TAB_PATH)}
        onSubmit={(values) => {
          setError(null);
          updateMutation.mutate(values);
        }}
      />
    </div>
  );
}

export interface CreatedInvite {
  token: string;
  link: string | null;
}

export function InvitationCreatedView({
  createdInvite,
  onCreateAnother,
  onBack,
}: {
  createdInvite: CreatedInvite;
  onCreateAnother: () => void;
  onBack: () => void;
}) {
  const [copiedField, setCopiedField] = useState<"link" | "token" | null>(null);

  const handleCopy = (value: string, field: "link" | "token") => {
    if (!navigator.clipboard) return;
    void navigator.clipboard.writeText(value);
    setCopiedField(field);
    setTimeout(() => setCopiedField(null), 2000);
  };

  return (
    <div className="space-y-5">
      <div className="rounded-xl border border-status-success-border bg-status-success-bg p-6 space-y-4">
        <div>
          <h2 className="text-lg font-semibold text-text-primary">
            {createdInvite.link
              ? "Invitation generated — copy link now"
              : "Invitation generated — copy token now"}
          </h2>
          <p className="mt-1 text-sm text-text-secondary">
            The invitation secret is shown only once and will not be visible again after you
            leave this page. Copy it now to share access safely.
          </p>
        </div>

        {createdInvite.link ? (
          <code className="block rounded-lg bg-surface-page/70 border border-border-subtle px-3 py-2 text-xs font-mono break-all text-text-primary select-all">
            {createdInvite.link}
          </code>
        ) : (
          <div className="space-y-2">
            <p className="text-xs text-status-warning">
              Canonical invite URL unavailable: set <code>ONX_PANEL_ORIGIN</code> on the server
              to your panel&apos;s public origin to generate shareable invite links.
            </p>
            <code className="block rounded-lg bg-surface-page/70 border border-border-subtle px-3 py-2 text-xs font-mono break-all text-text-primary select-all">
              {createdInvite.token}
            </code>
          </div>
        )}

        <div className="flex flex-wrap gap-2">
          {createdInvite.link && (
            <Button
              variant="secondary"
              size="sm"
              icon={copiedField === "link" ? "check" : "copy"}
              onClick={() => handleCopy(createdInvite.link!, "link")}
            >
              {copiedField === "link" ? "Copied Link" : "Copy Link"}
            </Button>
          )}
          <Button
            variant="secondary"
            size="sm"
            icon={copiedField === "token" ? "check" : "copy"}
            onClick={() => handleCopy(createdInvite.token, "token")}
          >
            {copiedField === "token" ? "Copied Token" : "Copy Token"}
          </Button>
        </div>
      </div>

      <div className="flex flex-wrap gap-3">
        <Button type="button" variant="secondary" size="md" onClick={onCreateAnother}>
          Create Another Invitation
        </Button>
        <Button type="button" variant="primary" size="md" onClick={onBack}>
          Back to Invitations
        </Button>
      </div>
    </div>
  );
}

export function InviteUserPage() {
  const api = useMemo(() => createAuthenticatedApi(), []);
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const auth = useAuthPermissions();
  const [error, setError] = useState<string | null>(null);
  const [createdInvite, setCreatedInvite] = useState<CreatedInvite | null>(null);
  const [formKey, setFormKey] = useState(0);

  const {
    data: servers = [],
    isLoading: isLoadingServers,
    isError: serversError,
  } = useServersQuery(auth.canManageUsers);

  const createMutation = useMutation({
    mutationFn: (values: AccountAccessFormValues) =>
      api.createInvite(buildCreateInvitePayload(values)),
    onSuccess: (res) => {
      setCreatedInvite({
        token: res.token,
        link: res.invite_url ?? null,
      });
      invalidateInviteCaches(queryClient);
      toast(
        "success",
        "Invitation generated",
        res.invite_url
          ? "Copy the invite link to share access safely."
          : "Invitation token generated. Configure ONX_PANEL_ORIGIN to issue canonical invite links.",
      );
    },
    onError: (err) => {
      setError(err instanceof Error ? err.message : "Failed to generate invitation");
    },
  });

  if (auth.isLoading) {
    return (
      <div className="space-y-5">
        <Skeleton className="h-8 w-56" />
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">
          <Skeleton className="h-64 lg:col-span-5 rounded-xl" />
          <Skeleton className="h-64 lg:col-span-7 rounded-xl" />
        </div>
      </div>
    );
  }

  if (!auth.canManageUsers) {
    return (
      <div className="space-y-5">
        <BackLink to={INVITATIONS_TAB_PATH} />
        <PermissionRequired message="Only Owners and Administrators can generate or revoke team invitations." />
      </div>
    );
  }

  if (createdInvite) {
    return (
      <div className="space-y-5">
        <BackLink to={INVITATIONS_TAB_PATH} />
        <InvitationCreatedView
          createdInvite={createdInvite}
          onCreateAnother={() => {
            setCreatedInvite(null);
            setError(null);
            setFormKey((k) => k + 1);
          }}
          onBack={() => navigate(INVITATIONS_TAB_PATH)}
        />
      </div>
    );
  }

  return (
    <div className="space-y-5">
      <BackLink to={INVITATIONS_TAB_PATH} />
      <PageHeading
        title="Create User Invitation"
        description="Choose who can register, which servers they can access and what they can do."
      />
      <AccountAccessForm
        key={formKey}
        mode="invite"
        allowOwner={auth.isOwner}
        servers={servers}
        isLoadingServers={isLoadingServers}
        serversError={serversError}
        disabled={createMutation.isPending}
        error={error}
        submitLabel="Generate Invitation Link"
        pendingLabel="Generating..."
        onCancel={() => navigate(INVITATIONS_TAB_PATH)}
        onSubmit={(values) => {
          setError(null);
          createMutation.mutate(values);
        }}
      />
    </div>
  );
}
