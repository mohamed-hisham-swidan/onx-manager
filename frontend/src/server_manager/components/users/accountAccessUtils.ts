import { useState } from "react";
import type { QueryClient } from "@tanstack/react-query";
import { queryKeys } from "@/services/queryClient";
import { normalizeCanonicalRole } from "@/hooks/useAuthPermissions";
import type {
  AdminCreateUserRequest,
  CanonicalRole,
  CreateInviteRequest,
  UpdateUserAccessRequest,
  UpdateUserRequest,
  UserResponse,
} from "@/types";

export interface AccountAccessState {
  role: CanonicalRole;
  allServersAccess: boolean;
  serverIds: string[];
  deniedPermissions: string[];
}

export interface NormalizedAccountAccess {
  role: CanonicalRole;
  all_servers_access: boolean;
  server_ids: string[];
  denied_permissions: string[];
}

export interface AccountAccessFormValues extends AccountAccessState {
  username: string;
  displayName: string;
  email: string;
  password: string;
  isActive: boolean;
  expiresInHours: number;
}

export function isGlobalRole(role: CanonicalRole): boolean {
  return role === "owner" || role === "admin";
}

export function normalizeAccountAccess(access: AccountAccessState): NormalizedAccountAccess {
  const global = isGlobalRole(access.role);
  return {
    role: access.role,
    all_servers_access: global ? true : access.allServersAccess,
    server_ids: global || access.allServersAccess ? [] : access.serverIds,
    denied_permissions: global ? [] : access.deniedPermissions,
  };
}

export function initialAccountAccessFromUser(user: UserResponse): AccountAccessState {
  return {
    role: normalizeCanonicalRole(user),
    allServersAccess: Boolean(user.all_servers_access),
    serverIds: user.assigned_server_ids ?? [],
    deniedPermissions: (user.denied_permissions ?? []).map((p) => String(p)),
  };
}

export function buildAdminCreateUserPayload(
  values: AccountAccessFormValues,
): AdminCreateUserRequest {
  const access = normalizeAccountAccess(values);
  return {
    username: values.username.trim(),
    display_name: values.displayName.trim() || undefined,
    email: values.email.trim() || undefined,
    password: values.password,
    role: access.role,
    all_servers_access: access.all_servers_access,
    server_ids: access.server_ids,
    denied_permissions: access.denied_permissions,
    is_active: true,
  };
}

export function buildUpdateUserAccessPayload(
  values: AccountAccessFormValues,
): UpdateUserAccessRequest {
  const access = normalizeAccountAccess(values);
  return {
    role: access.role,
    all_servers_access: access.all_servers_access,
    server_ids: access.server_ids,
    denied_permissions: access.denied_permissions,
    is_active: values.isActive,
  };
}

export function buildProfilePatch(
  user: UserResponse,
  values: AccountAccessFormValues,
): UpdateUserRequest {
  const patch: UpdateUserRequest = {};
  const displayName = values.displayName.trim();
  if (displayName !== (user.display_name ?? "")) {
    patch.display_name = displayName;
  }
  const email = values.email.trim();
  if (email !== (user.email ?? "")) {
    patch.email = email || null;
  }
  return patch;
}

export function buildCreateInvitePayload(
  values: AccountAccessFormValues,
): CreateInviteRequest {
  const access = normalizeAccountAccess(values);
  return {
    email: values.email.trim() || undefined,
    role: access.role,
    all_servers_access: access.all_servers_access,
    server_ids: access.server_ids,
    denied_permissions: access.denied_permissions,
    expires_in_hours: values.expiresInHours || 48,
  };
}

export function invalidateUserCaches(queryClient: QueryClient): void {
  queryClient.invalidateQueries({ queryKey: ["users"] });
  queryClient.invalidateQueries({ queryKey: ["currentUser"] });
  queryClient.invalidateQueries({ queryKey: queryKeys.auth.me });
}

export function invalidateInviteCaches(queryClient: QueryClient): void {
  queryClient.invalidateQueries({ queryKey: ["invites"] });
}

export interface AccountAccessFormState {
  values: AccountAccessFormValues;
  setUsername: (value: string) => void;
  setDisplayName: (value: string) => void;
  setEmail: (value: string) => void;
  setPassword: (value: string) => void;
  setRole: (value: CanonicalRole) => void;
  setAllServersAccess: (value: boolean) => void;
  setServerIds: (value: string[]) => void;
  setDeniedPermissions: (value: string[]) => void;
  setIsActive: (value: boolean) => void;
  setExpiresInHours: (value: number) => void;
}

export function useAccountAccessFormState(
  initialUser?: UserResponse | null,
): AccountAccessFormState {
  const [username, setUsername] = useState(initialUser?.username ?? "");
  const [displayName, setDisplayName] = useState(initialUser?.display_name ?? "");
  const [email, setEmail] = useState(initialUser?.email ?? "");
  const [password, setPassword] = useState("");
  const initialAccess = initialUser
    ? initialAccountAccessFromUser(initialUser)
    : {
        role: "viewer" as CanonicalRole,
        allServersAccess: false,
        serverIds: [] as string[],
        deniedPermissions: [] as string[],
      };
  const [role, setRole] = useState<CanonicalRole>(initialAccess.role);
  const [allServersAccess, setAllServersAccess] = useState(initialAccess.allServersAccess);
  const [serverIds, setServerIds] = useState<string[]>(initialAccess.serverIds);
  const [deniedPermissions, setDeniedPermissions] = useState<string[]>(
    initialAccess.deniedPermissions,
  );
  const [isActive, setIsActive] = useState(initialUser?.is_active ?? true);
  const [expiresInHours, setExpiresInHours] = useState(48);

  return {
    values: {
      username,
      displayName,
      email,
      password,
      role,
      allServersAccess,
      serverIds,
      deniedPermissions,
      isActive,
      expiresInHours,
    },
    setUsername,
    setDisplayName,
    setEmail,
    setPassword,
    setRole,
    setAllServersAccess,
    setServerIds,
    setDeniedPermissions,
    setIsActive,
    setExpiresInHours,
  };
}
