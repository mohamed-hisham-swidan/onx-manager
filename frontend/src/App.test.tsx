import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { Outlet } from "react-router-dom";
import App from "./App";

const mockPerms = vi.hoisted(
  () =>
    ({
      isAdmin: true,
      isViewer: false,
      canCreateServer: true,
      canImportServer: true,
      canViewPlugins: () => true,
      canManagePlugins: () => true,
      canConsoleView: () => true,
      canFiles: () => true,
      canViewLogs: () => true,
      canViewExposure: () => true,
      canViewBackups: () => true,
      canViewVersioning: () => true,
      canSettings: () => true,
    }) as {
      isAdmin: boolean;
      isViewer: boolean;
      canCreateServer: boolean;
      canImportServer: boolean;
      canViewPlugins: () => boolean;
      canManagePlugins: () => boolean;
      canConsoleView: () => boolean;
      canFiles: () => boolean;
      canViewLogs: () => boolean;
      canViewExposure: () => boolean;
      canViewBackups: () => boolean;
      canViewVersioning: () => boolean;
      canSettings: () => boolean;
    },
);

vi.mock("@/hooks/useAuthPermissions", () => ({
  useAuthPermissions: () => ({
    ...mockPerms,
    user: { user_id: "u1", username: "admin", roles: ["owner"] },
    isLoading: false,
  }),
}));

vi.mock("@/components/guards/AuthGuard", () => ({
  AuthGuard: () => <Outlet />,
}));
vi.mock("@/components/guards/SystemStatusGuard", () => ({
  SystemStatusGuard: () => <Outlet />,
}));
vi.mock("@/layouts/AppShell", () => ({
  AppShell: () => <Outlet />,
}));
vi.mock("@/layouts/ServerShell", () => ({
  ServerShell: () => <Outlet />,
}));
vi.mock("@/components/WebSocketManager", () => ({
  WebSocketManager: () => null,
}));

function stubPage(label: string) {
  return () => <div>{label}</div>;
}

vi.mock("@/pages/LoginPage", () => ({ LoginPage: stubPage("Login Page") }));
vi.mock("@/pages/RegisterPage", () => ({ RegisterPage: stubPage("Register Page") }));
vi.mock("@/pages/SetupPage", () => ({ SetupPage: stubPage("Setup Page") }));
vi.mock("@/pages/InvitePage", () => ({ InvitePage: stubPage("Invite Page") }));
vi.mock("@/pages/NotFoundPage", () => ({ NotFoundPage: stubPage("Not Found Page") }));
vi.mock("@/pages/InfoPage", () => ({ InfoPage: stubPage("Info Page") }));
vi.mock("@/server_manager/pages/DashboardPage", () => ({
  DashboardPage: stubPage("Dashboard Page"),
}));
vi.mock("@/server_manager/pages/ServersPage", () => ({
  ServersPage: stubPage("Servers Page"),
}));
vi.mock("@/server_manager/pages/CreateServerPage", () => ({
  CreateServerPage: stubPage("Create Server Page"),
}));
vi.mock("@/server_manager/pages/ImportServerPage", () => ({
  ImportServerPage: stubPage("Import Server Page"),
}));
vi.mock("@/server_manager/pages/ServerDetailPage", () => ({
  ServerDetailPage: stubPage("Server Detail Page"),
}));
vi.mock("@/server_manager/pages/ServerFilesPage", () => ({
  ServerFilesPage: stubPage("Server Files Page"),
}));
vi.mock("@/server_manager/pages/ServerExposurePage", () => ({
  ServerExposurePage: stubPage("Server Exposure Page"),
}));
vi.mock("@/server_manager/pages/ServerModsPage", () => ({
  ServerModsPage: stubPage("Server Mods Page"),
}));
vi.mock("@/server_manager/pages/ServerVersioningPage", () => ({
  ServerVersioningPage: stubPage("Server Versioning Page"),
}));
vi.mock("@/server_manager/pages/ServerActivityPage", () => ({
  ServerActivityPage: stubPage("Server Activity Page"),
}));
vi.mock("@/server_manager/pages/ServerSettingsPage", () => ({
  ServerSettingsPage: stubPage("Server Settings Page"),
}));
vi.mock("@/server_manager/pages/BackupListPage", () => ({
  BackupListPage: stubPage("Backup List Page"),
}));
vi.mock("@/server_manager/pages/PluginListPage", () => ({
  PluginListPage: stubPage("Plugin List Page"),
}));
vi.mock("@/server_manager/pages/PluginMarketplacePage", () => ({
  PluginMarketplacePage: stubPage("Plugin Marketplace Page"),
}));
vi.mock("@/server_manager/pages/PluginDetailPage", () => ({
  PluginDetailPage: stubPage("Plugin Detail Page"),
}));
vi.mock("@/server_manager/pages/SettingsPage", () => ({
  SettingsPage: stubPage("Settings Page"),
}));
vi.mock("@/server_manager/pages/ApiKeysPage", () => ({
  ApiKeysPage: stubPage("Api Keys Page"),
}));

function renderAppAt(path: string) {
  window.history.pushState({}, "", path);
  const utils = render(<App />);
  return utils;
}

describe("App routing", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockPerms.isAdmin = true;
    mockPerms.isViewer = false;
    mockPerms.canCreateServer = true;
    mockPerms.canImportServer = true;
    mockPerms.canViewPlugins = () => true;
    mockPerms.canManagePlugins = () => true;
    mockPerms.canConsoleView = () => true;
    mockPerms.canFiles = () => true;
    mockPerms.canViewLogs = () => true;
    mockPerms.canViewExposure = () => true;
    mockPerms.canViewBackups = () => true;
    mockPerms.canViewVersioning = () => true;
    mockPerms.canSettings = () => true;
  });

  it("resolves marketplace aliases to the same screens", async () => {
    const first = renderAppAt("/plugins");
    expect(await screen.findByText("Plugin List Page")).toBeInTheDocument();
    first.unmount();

    const second = renderAppAt("/marketplace");
    expect(await screen.findByText("Plugin Marketplace Page")).toBeInTheDocument();
    second.unmount();

    const third = renderAppAt("/plugins/marketplace/some-project");
    expect(await screen.findByText("Plugin Detail Page")).toBeInTheDocument();
    third.unmount();

    renderAppAt("/marketplace/some-project");
    expect(await screen.findByText("Plugin Detail Page")).toBeInTheDocument();
  });

  it("resolves settings aliases to the settings screens", async () => {
    const first = renderAppAt("/settings/users/new");
    expect(await screen.findByText("Settings Page")).toBeInTheDocument();
    first.unmount();

    const second = renderAppAt("/settings/users/user-1/edit");
    expect(await screen.findByText("Settings Page")).toBeInTheDocument();
    second.unmount();

    renderAppAt("/settings/api-keys");
    expect(await screen.findByText("Api Keys Page")).toBeInTheDocument();
  });

  it("resolves server-scoped plugin and mod routes", async () => {
    const first = renderAppAt("/servers/srv-1/plugins");
    expect(await screen.findByText("Plugin List Page")).toBeInTheDocument();
    first.unmount();

    const second = renderAppAt("/servers/srv-1/mods");
    expect(await screen.findByText("Server Mods Page")).toBeInTheDocument();
    second.unmount();

    const third = renderAppAt("/servers/srv-1/mods/marketplace");
    expect(await screen.findByText("Plugin Marketplace Page")).toBeInTheDocument();
    third.unmount();

    renderAppAt("/servers/srv-1/plugins/marketplace/project-9");
    expect(await screen.findByText("Plugin Detail Page")).toBeInTheDocument();
  });

  it("redirects away from guarded routes when permission is denied", async () => {
    mockPerms.isAdmin = false;
    mockPerms.isViewer = true;
    mockPerms.canViewPlugins = () => false;

    const first = renderAppAt("/plugins");
    expect(await screen.findByText("Dashboard Page")).toBeInTheDocument();
    first.unmount();
  });

  it("redirects to the server index when a server-scoped route is denied", async () => {
    mockPerms.canViewPlugins = () => false;

    const first = renderAppAt("/servers/srv-1/mods");
    expect(await screen.findByText("Server Detail Page")).toBeInTheDocument();
    expect(window.location.pathname).toBe("/servers/srv-1");
    first.unmount();
  });

  it("gates server creation on its permission", async () => {
    mockPerms.canCreateServer = false;

    const first = renderAppAt("/servers/create");
    expect(await screen.findByText("Servers Page")).toBeInTheDocument();
    first.unmount();
  });
});
