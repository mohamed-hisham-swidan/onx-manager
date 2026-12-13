import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ApiKeysPage } from "./ApiKeysPage";

const mockKeys = [
  {
    api_key_id: "key-1",
    name: "CI/CD Key",
    prefix: "mcs_a",
    key: null,
    permissions: ["read"],
    expires_at: null,
    is_revoked: false,
    created_at: "2024-01-01T00:00:00Z",
  },
];

let mockData = mockKeys;
let mockIsLoading = false;
let mockError: Error | null = null;
const createKey = vi.fn();
const revokeKey = vi.fn();

vi.mock("@/server_manager/hooks/useApiKeys", () => ({
  useApiKeys: vi.fn(() => ({
    data: mockData,
    isLoading: mockIsLoading,
    error: mockError,
  })),
  useCreateApiKey: vi.fn(() => ({ mutateAsync: createKey, isPending: false })),
  useRevokeApiKey: vi.fn(() => ({ mutateAsync: revokeKey, isPending: false })),
}));

function renderPage(role: "owner" | "admin" | "member" | "viewer" = "owner") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  qc.setQueryData(["currentUser"], {
    user_id: "u-1",
    username: role,
    email: null,
    display_name: role,
    roles: [role],
    permissions: role === "owner" ? ["admin:full"] : [],
    is_active: true,
    created_at: "2024-01-01T00:00:00Z",
    last_login_at: null,
  });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <ApiKeysPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("ApiKeysPage", () => {
  beforeEach(() => {
    mockData = mockKeys;
    revokeKey.mockReset().mockResolvedValue(undefined);
    mockIsLoading = false;
    mockError = null;
  });

  it("renders title", () => {
    renderPage();
    expect(screen.getByRole("heading", { name: "API Keys", level: 1 })).toBeInTheDocument();
  });

  it("shows loading skeletons", () => {
    mockIsLoading = true;
    const { container } = renderPage();
    expect(container.querySelector(".animate-pulse")).toBeInTheDocument();
  });

  it("keeps the PageHeader visible during loading", () => {
    mockIsLoading = true;
    renderPage();
    expect(screen.getByRole("heading", { name: "API Keys", level: 1 })).toBeInTheDocument();
  });

  it("shows error on failure", () => {
    mockError = new Error("Keys failed");
    renderPage();
    expect(screen.getByText("Keys failed")).toBeInTheDocument();
  });

  it("renders API key rows", () => {
    renderPage();
    expect(screen.getByText("CI/CD Key")).toBeInTheDocument();
    expect(screen.getByText(/mcs_a\.\.\./)).toBeInTheDocument();
  });

  it("shows empty state with a single Create Key button when no keys exist", () => {
    mockData = [];
    renderPage();
    expect(screen.getByText("No API keys")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Create Key" })).toHaveLength(1);
  });

  it("toggles create form", async () => {
    const user = userEvent.setup();
    renderPage("owner");
    await user.click(screen.getByRole("button", { name: "Create Key" }));
    expect(screen.getByPlaceholderText(/Key name/i)).toBeInTheDocument();
  });

  it("revokes the selected key only after confirmation", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(screen.getByRole("button", { name: "Revoke CI/CD Key" }));
    expect(revokeKey).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Revoke" }));
    expect(revokeKey).toHaveBeenCalledTimes(1);
    expect(revokeKey).toHaveBeenCalledWith("key-1");
  });

  it("copies credential-free commands for the current panel", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(screen.getByText("How to Use API Keys (Scripts & Discord Bots)"));
    expect(screen.getByText("Authorization: Bearer <your-api-key>")).toBeVisible();
    expect(screen.getByText(window.location.origin)).toBeVisible();
    for (const action of ["List", "Start", "Stop", "Restart"]) {
      const list = action === "List";
      await user.click(screen.getByRole("button", { name: `Copy ${action} server${list ? "s" : ""}` }));
      const path = list ? "" : `/$SERVER_ID/${action.toLowerCase()}`;
      expect(await navigator.clipboard.readText()).toBe(
        `curl -fsS ${list ? "" : "-X POST "}-H "Authorization: Bearer $ONX_API_KEY" "${window.location.origin}/api/v1/servers${path}"`,
      );
    }
  });

  it("requests only selected power actions in addition to read access", async () => {
    const user = userEvent.setup();
    createKey.mockResolvedValueOnce({});
    renderPage();
    await user.click(screen.getByRole("button", { name: "Create Key" }));
    await user.type(screen.getByLabelText("Key Name"), "Bot");
    await user.click(screen.getByRole("checkbox", { name: /^start$/i }));
    await user.click(screen.getByRole("button", { name: "Create" }));
    expect(createKey).toHaveBeenCalledWith({ name: "Bot", permissions: ["server:read", "server:start"] });
  });

  it("disables Create Key for read-only users", () => {
    renderPage("viewer");
    expect(screen.getByRole("button", { name: "Create Key" })).toBeDisabled();
    expect(screen.getByText("Read-only access")).toBeInTheDocument();
  });
});
