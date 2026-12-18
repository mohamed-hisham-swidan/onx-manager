import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { UpgradesModeTab } from "./UpgradesModeTab";
import type { ServerDetailResponse } from "@/server_manager/types";

const { mockApi, mockLocked } = vi.hoisted(() => ({
  mockApi: {
    listServerUpgrades: vi.fn(),
  },
  mockLocked: { value: false },
}));

vi.mock("@/services/api", () => ({
  createAuthenticatedApi: () => mockApi,
}));

vi.mock("@/operations/hooks/useServerActiveOperation", () => ({
  useServerActiveOperation: () => ({
    activeOperation: null,
    isServerLocked: mockLocked.value,
    lockLabel: null,
  }),
}));

vi.mock("@/server_manager/components/p55/ServerP55SettingsCard", () => ({
  ServerP55SettingsCard: () => <div data-testid="server-p55-settings-card" />,
}));

vi.mock("@/server_manager/components/ServerModeConversionCard", () => ({
  ServerModeConversionCard: () => <div data-testid="server-mode-conversion-card" />,
}));

vi.mock("@/server_manager/components/p55/SafeUpgradeWizardModal", () => ({
  SafeUpgradeWizardModal: ({ isOpen }: { isOpen: boolean }) =>
    isOpen ? <div data-testid="change-version-modal" /> : null,
}));

const server = {
  id: "srv-1",
  mode: "advanced",
  server_type: "paper",
  minecraft_version: "1.21.4",
} as unknown as ServerDetailResponse;

function renderTab(
  props: {
    isWorktreeLocked?: boolean;
    initialChangeVersionOpen?: boolean;
    onChangeVersionConsumed?: () => void;
  } = {},
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const consumed = props.onChangeVersionConsumed ?? vi.fn();
  const element = (
    <QueryClientProvider client={queryClient}>
      <UpgradesModeTab
        serverId="srv-1"
        server={server}
        canWrite
        canManageVersioning
        isWorktreeLocked={props.isWorktreeLocked ?? false}
        initialChangeVersionOpen={props.initialChangeVersionOpen ?? false}
        onChangeVersionConsumed={consumed}
      />
    </QueryClientProvider>
  );
  const view = render(element);
  return { ...view, consumed, queryClient };
}

function tabProps(
  queryClient: QueryClient,
  props: {
    isWorktreeLocked?: boolean;
    initialChangeVersionOpen?: boolean;
    onChangeVersionConsumed?: () => void;
  } = {},
) {
  return (
    <QueryClientProvider client={queryClient}>
      <UpgradesModeTab
        serverId="srv-1"
        server={server}
        canWrite
        canManageVersioning
        isWorktreeLocked={props.isWorktreeLocked ?? false}
        initialChangeVersionOpen={props.initialChangeVersionOpen ?? false}
        onChangeVersionConsumed={props.onChangeVersionConsumed ?? vi.fn()}
      />
    </QueryClientProvider>
  );
}

describe("UpgradesModeTab change-version deep link", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockLocked.value = false;
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-1",
      items: [],
      active_upgrade: null,
      banner_active: false,
      reminder_72h_overdue: false,
    });
  });

  it("opens the modal and consumes the action when launchable on arrival", async () => {
    const { consumed } = renderTab({ initialChangeVersionOpen: true });

    expect(await screen.findByTestId("change-version-modal")).toBeInTheDocument();
    await waitFor(() => expect(consumed).toHaveBeenCalledTimes(1));
    expect(screen.queryByTestId("change-version-blocked-notice")).not.toBeInTheDocument();
  });

  it("consumes immediately and shows a notice when locked on arrival, without a delayed pop", async () => {
    const consumed = vi.fn();
    const { rerender, queryClient } = renderTab({
      initialChangeVersionOpen: true,
      isWorktreeLocked: true,
      onChangeVersionConsumed: consumed,
    });

    const notice = await screen.findByTestId("change-version-blocked-notice");
    expect(notice).toHaveTextContent(/cannot open right now/i);
    expect(notice).toHaveTextContent(/branch container is running/i);
    await waitFor(() => expect(consumed).toHaveBeenCalledTimes(1));
    expect(screen.queryByTestId("change-version-modal")).not.toBeInTheDocument();

    // Lock clears later: the handled arrival must not pop the modal.
    rerender(
      tabProps(queryClient, {
        initialChangeVersionOpen: true,
        isWorktreeLocked: false,
        onChangeVersionConsumed: consumed,
      }),
    );
    expect(screen.getByTestId("change-version-blocked-notice")).toBeInTheDocument();
    expect(screen.queryByTestId("change-version-modal")).not.toBeInTheDocument();
    expect(consumed).toHaveBeenCalledTimes(1);
  });

  it("renders the version-switch icon on the Change Version card heading and button", () => {
    renderTab();
    const card = screen.getByTestId("server-version-loader-card");
    const btn = screen.getByTestId("open-change-version-btn");
    expect(card.querySelectorAll('path[d="m21 16-4 4-4-4"]')).toHaveLength(2);
    expect(btn.querySelector('path[d="m21 16-4 4-4-4"]')).toBeInTheDocument();
    expect(btn.querySelector('path[d="M3 3v5h5"]')).not.toBeInTheDocument();
  });
});
