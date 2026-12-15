import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { LoginPage } from "./LoginPage";

const mockLogin = vi.fn();
const mockHydrateAuth = vi.fn();
const mockNavigate = vi.fn();
let mockAuthState: {
  login: typeof mockLogin;
  hydrateAuth: typeof mockHydrateAuth;
  authStatus: "unknown" | "authenticated" | "anonymous";
  isAuthenticated: boolean;
} = {
  login: mockLogin,
  hydrateAuth: mockHydrateAuth,
  authStatus: "anonymous",
  isAuthenticated: false,
};

vi.mock("@/stores/authStore", () => ({
  useAuthStore: vi.fn((selector: ((s: typeof mockAuthState) => unknown) | undefined) => {
    return selector ? selector(mockAuthState) : mockAuthState;
  }),
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual as object, useNavigate: () => mockNavigate };
});


function renderPage(entry: React.ComponentProps<typeof MemoryRouter>["initialEntries"] = ["/login"]) {
  return render(
    <MemoryRouter initialEntries={entry}>
      <LoginPage />
    </MemoryRouter>,
  );
}

describe("LoginPage", () => {
  beforeEach(() => {
    mockLogin.mockReset();
    mockHydrateAuth.mockReset();
    mockNavigate.mockReset();
    mockLogin.mockResolvedValue({ authenticated: true });
    mockHydrateAuth.mockResolvedValue(false);
    mockAuthState = {
      login: mockLogin,
      hydrateAuth: mockHydrateAuth,
      authStatus: "anonymous",
      isAuthenticated: false,
    };
  });

  it("renders sign-in form", () => {
    renderPage();
    expect(screen.getByText("onx-manager")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Sign in" })).toBeInTheDocument();
    expect(screen.getByLabelText("Username")).toHaveAttribute("name", "username");
    expect(screen.queryByLabelText("Email")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Password")).toHaveAttribute("name", "password");
    expect(screen.getByRole("button", { name: "Sign in" })).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Remember this device" })).toBeVisible();
    expect(screen.getByRole("checkbox", { name: "Remember this device" })).not.toBeChecked();
  });

  it("renders enlarged sign-in header with welcome subtitle and h-11 controls in max-w-md card", () => {
    renderPage();
    const heading = screen.getByRole("heading", { name: "Sign in" });
    expect(heading.className).toContain("text-2xl");
    expect(screen.getByText("Sign in to manage your Minecraft servers.")).toBeInTheDocument();

    const usernameInput = screen.getByLabelText("Username");
    const passwordInput = screen.getByLabelText("Password");
    const submitBtn = screen.getByRole("button", { name: "Sign in" });

    expect(usernameInput.className).toContain("h-11");
    expect(passwordInput.className).toContain("h-11");
    expect(submitBtn.className).toContain("h-11");

    const form = usernameInput.closest("form");
    expect(form?.className).toContain("p-8");
    const cardWrapper = form?.parentElement;
    expect(cardWrapper?.className).toContain("max-w-md");
  });

  it("shows error when fields are empty", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(screen.getByText("Username and password are required")).toBeInTheDocument();
  });

  it("signs in with submitted credentials and then navigates", async () => {
    const user = userEvent.setup();
    renderPage();

    await user.type(screen.getByLabelText("Username"), "admin");
    await user.type(screen.getByLabelText("Password"), "secret");
    await user.click(screen.getByRole("button", { name: "Sign in" }));

    expect(mockLogin).toHaveBeenCalledWith({ username: "admin", password: "secret", remember_me: false });
    expect(mockNavigate).toHaveBeenCalledWith("/", { replace: true });
  });

  it.each([
    ["/servers/demo?tab=console#status", "/servers/demo?tab=console#status"],
    ["//foreign.example/path", "/"],
    ["/\\foreign.example/path", "/"],
    ["/%6cogin", "/"],
    ["/setup?setup=1", "/"],
  ])("remembers the session and validates the post-login destination %s", async (from, expected) => {
    const user = userEvent.setup();
    renderPage([{ pathname: "/login", state: { from } }]);
    await user.type(screen.getByLabelText("Username"), "admin");
    await user.type(screen.getByLabelText("Password"), "secret");
    await user.click(screen.getByRole("checkbox", { name: "Remember this device" }));
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(mockLogin).toHaveBeenCalledWith({ username: "admin", password: "secret", remember_me: true });
    expect(mockNavigate).toHaveBeenCalledWith(expected, { replace: true });
  });

  it.each([
    ["/login?setup=1", /Setup complete/],
    ["/login?registered=1", /Account created/],
  ] as const)("announces and consumes the confirmation at %s", (route, announcement) => {
    renderPage([route]);
    expect(screen.getByRole("status")).toHaveTextContent(announcement);
    expect(mockNavigate).toHaveBeenCalledWith(
      { pathname: "/login", search: "", hash: "" },
      { replace: true, state: null },
    );
  });

  it("displays error message on failed login", async () => {
    mockLogin.mockRejectedValue(new Error("Invalid credentials"));

    const user = userEvent.setup();
    renderPage();

    await user.type(screen.getByLabelText("Username"), "admin");
    await user.type(screen.getByLabelText("Password"), "wrong");
    await user.click(screen.getByRole("button", { name: "Sign in" }));

    expect(screen.getByText("Invalid credentials")).toBeInTheDocument();
  });

  it("disables button while loading", async () => {
    let resolvePromise!: (v: unknown) => void;
    mockLogin.mockReturnValue(new Promise((resolve) => { resolvePromise = resolve; }));

    const user = userEvent.setup();
    renderPage();

    await user.type(screen.getByLabelText("Username"), "admin");
    await user.type(screen.getByLabelText("Password"), "secret");
    await user.click(screen.getByRole("button", { name: "Sign in" }));

    expect(screen.getByRole("button", { name: "Signing in..." })).toBeDisabled();

    resolvePromise({ authenticated: true });
  });

  it("leads with BrandLogo and task-first h1, and displays Minecraft disclaimer", () => {
    renderPage();
    const h1 = screen.getByRole("heading", { level: 1, name: "Sign in" });
    expect(h1).toBeInTheDocument();
    expect(screen.getByText(/Not an official Minecraft product/i)).toBeInTheDocument();
  });

  it("hydrates auth on mount when session status is unknown instead of flashing sign-in", () => {
    mockAuthState = {
      ...mockAuthState,
      authStatus: "unknown",
      isAuthenticated: false,
    };
    renderPage();
    expect(mockHydrateAuth).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("heading", { name: "Sign in" })).not.toBeInTheDocument();
  });

  it("redirects remembered authenticated sessions away from /login to the safe target", () => {
    mockAuthState = {
      ...mockAuthState,
      authStatus: "authenticated",
      isAuthenticated: true,
    };
    render(
      <MemoryRouter initialEntries={[{ pathname: "/login", state: { from: "/servers/demo" } }]}>
        <Routes>
          <Route path="/login" element={<LoginPage />} />
          <Route path="/servers/demo" element={<div>Server Destination</div>} />
        </Routes>
      </MemoryRouter>,
    );
    expect(screen.getByText("Server Destination")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Sign in" })).not.toBeInTheDocument();
  });
});
