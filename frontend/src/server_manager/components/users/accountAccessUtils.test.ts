import { describe, it, expect } from "vitest";
import {
  buildAdminCreateUserPayload,
  buildCreateInvitePayload,
  buildProfilePatch,
  buildUpdateUserAccessPayload,
  initialAccountAccessFromUser,
  normalizeAccountAccess,
  type AccountAccessFormValues,
} from "./accountAccessUtils";
import type { UserResponse } from "@/types";

function values(overrides: Partial<AccountAccessFormValues> = {}): AccountAccessFormValues {
  return {
    username: "alex",
    displayName: "Alex Op",
    email: "alex@example.com",
    password: "strong-pass-123",
    role: "viewer",
    allServersAccess: false,
    serverIds: ["srv-1"],
    deniedPermissions: ["files"],
    isActive: true,
    expiresInHours: 48,
    ...overrides,
  };
}

describe("normalizeAccountAccess", () => {
  it("keeps Viewer scope and denied permissions as selected", () => {
    expect(
      normalizeAccountAccess({
        role: "viewer",
        allServersAccess: false,
        serverIds: ["srv-1"],
        deniedPermissions: ["files"],
      }),
    ).toEqual({
      role: "viewer",
      all_servers_access: false,
      server_ids: ["srv-1"],
      denied_permissions: ["files"],
    });
  });

  it("clears server_ids when all servers access is granted for Server Admin", () => {
    expect(
      normalizeAccountAccess({
        role: "server_admin",
        allServersAccess: true,
        serverIds: ["srv-1", "srv-2"],
        deniedPermissions: ["power"],
      }),
    ).toEqual({
      role: "server_admin",
      all_servers_access: true,
      server_ids: [],
      denied_permissions: ["power"],
    });
  });

  it("forces global access and clears scope and denied permissions for Administrator", () => {
    expect(
      normalizeAccountAccess({
        role: "admin",
        allServersAccess: false,
        serverIds: ["srv-1"],
        deniedPermissions: ["power"],
      }),
    ).toEqual({
      role: "admin",
      all_servers_access: true,
      server_ids: [],
      denied_permissions: [],
    });
  });

  it("forces global access and clears scope and denied permissions for Owner", () => {
    expect(
      normalizeAccountAccess({
        role: "owner",
        allServersAccess: false,
        serverIds: ["srv-1"],
        deniedPermissions: ["files"],
      }),
    ).toEqual({
      role: "owner",
      all_servers_access: true,
      server_ids: [],
      denied_permissions: [],
    });
  });
});

describe("payload builders", () => {
  it("builds the admin create payload with trimmed identity fields", () => {
    expect(
      buildAdminCreateUserPayload(
        values({ username: "  alex  ", role: "server_admin", serverIds: ["srv-1", "srv-2"], deniedPermissions: ["power"] }),
      ),
    ).toEqual({
      username: "alex",
      display_name: "Alex Op",
      email: "alex@example.com",
      password: "strong-pass-123",
      role: "server_admin",
      all_servers_access: false,
      server_ids: ["srv-1", "srv-2"],
      denied_permissions: ["power"],
      is_active: true,
    });
  });

  it("builds the update access payload with the active flag", () => {
    expect(buildUpdateUserAccessPayload(values({ role: "server_admin", allServersAccess: true, isActive: false }))).toEqual({
      role: "server_admin",
      all_servers_access: true,
      server_ids: [],
      denied_permissions: ["files"],
      is_active: false,
    });
  });

  it("builds the invite payload with expiry and an undefined empty email", () => {
    expect(buildCreateInvitePayload(values({ email: "  ", expiresInHours: 0 }))).toEqual({
      email: undefined,
      role: "viewer",
      all_servers_access: false,
      server_ids: ["srv-1"],
      denied_permissions: ["files"],
      expires_in_hours: 48,
    });
  });
});

describe("initialAccountAccessFromUser and buildProfilePatch", () => {
  const user: UserResponse = {
    user_id: "u-viewer",
    username: "watcher",
    email: "watcher@example.com",
    display_name: "Read Only Viewer",
    is_active: true,
    roles: ["viewer"],
    global_role: "viewer",
    all_servers_access: false,
    assigned_server_ids: ["srv-2"],
    denied_permissions: ["files"],
    created_at: "2026-01-04T00:00:00Z",
    last_login_at: null,
  };

  it("extracts role, scope, and denied permissions from a user", () => {
    expect(initialAccountAccessFromUser(user)).toEqual({
      role: "viewer",
      allServersAccess: false,
      serverIds: ["srv-2"],
      deniedPermissions: ["files"],
    });
  });

  it("returns an empty patch when display name and email are unchanged", () => {
    expect(buildProfilePatch(user, values({ displayName: "Read Only Viewer", email: "watcher@example.com" }))).toEqual({});
  });

  it("returns only changed profile fields", () => {
    expect(buildProfilePatch(user, values({ displayName: "Renamed", email: "watcher@example.com" }))).toEqual({
      display_name: "Renamed",
    });
    expect(buildProfilePatch(user, values({ displayName: "Read Only Viewer", email: "" }))).toEqual({
      email: null,
    });
  });
});
