import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { ServerExposureMethodSelector } from "./ServerExposureMethodSelector";
import type { ServerExposureResponse, AgentStatusResponse } from "@/types";

const mockExposure: ServerExposureResponse = {
  server_id: "srv-123",
  method: "playit",
  desired_state: "ENABLED",
  aggregate_status: "ACTIVE",
  has_cloudflare_credentials: false,
  cloudflare_tunnel_id: null,
  error_code: null,
  error_message: null,
  targets: [
    {
      id: "tgt-1",
      exposure_id: "exp-1",
      protocol: "tcp",
      service_type: "java",
      local_port: 25565,
      public_address: "foo.ply.gg:12345",
      status: "ACTIVE",
      error_code: null,
      error_message: null,
      dashboard_url: null,
      setup_instructions: null,
    },
  ],
};

const mockAgent: AgentStatusResponse = {
  claimed: true,
  process_status: "RUNNING",
  desired_agent_running: true,
  last_health_at: null,
  claim_active: false,
  claim_expires_at: null,
};

describe("ServerExposureMethodSelector modal behavior (FIX-3)", () => {
  function renderSelector(onSelectMethod = vi.fn()) {
    return render(
      <ServerExposureMethodSelector
        exposure={mockExposure}
        agent={mockAgent}
        draftMethod="playit"
        onSelectMethod={onSelectMethod}
        onSaveExposure={vi.fn()}
        onGenerateClaim={vi.fn()}
        onResetAgent={vi.fn()}
      />
    );
  }

  it("renders brand images for playit and Cloudflare method cards", () => {
    const { container } = renderSelector();
    expect(container.querySelector('img[alt="playit.gg"]')).not.toBeNull();
    expect(container.querySelector('img[alt="Cloudflare"]')).not.toBeNull();
    expect(container.querySelector('img[alt="playit.gg"]')?.getAttribute("src")).toContain(
      "assets/providers/playit.png",
    );
    expect(container.querySelector('img[alt="Cloudflare"]')?.getAttribute("src")).toContain(
      "assets/providers/cloudflare.png",
    );
  });

  it("renders dialog with accessible title, focuses inside, and supports Escape", async () => {
    renderSelector();
    const cfCard = screen.getByText("Cloudflare TCP");
    fireEvent.click(cfCard);

    const dialog = screen.getByRole("dialog");
    expect(dialog).toBeInTheDocument();
    expect(screen.getByText("Switch Exposure Method?")).toBeInTheDocument();

    const input = screen.getByPlaceholderText('Type "SWITCH"');
    await waitFor(() => {
      expect(document.activeElement).toBe(input);
    });

    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });

  it("does not close on backdrop click or content click", async () => {
    renderSelector();
    const cfCard = screen.getByText("Cloudflare TCP");
    fireEvent.click(cfCard);

    const dialog = screen.getByRole("dialog");
    expect(dialog).toBeInTheDocument();

    const backdrop = document.querySelector(".fixed.inset-0.bg-surface-overlay")!;
    expect(backdrop).toBeInTheDocument();
    fireEvent.click(backdrop);
    expect(screen.getByRole("dialog")).toBeInTheDocument();

    fireEvent.click(dialog);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("enables switch button only when SWITCH is typed, and Cancel button closes dialog", async () => {
    const onSelectMethod = vi.fn();
    renderSelector(onSelectMethod);
    const cfCard = screen.getByText("Cloudflare TCP");
    fireEvent.click(cfCard);

    const input = screen.getByPlaceholderText('Type "SWITCH"');
    const switchBtn = screen.getByRole("button", { name: "Switch Method" });
    const cancelBtn = screen.getByRole("button", { name: "Cancel" });

    expect(switchBtn).toBeDisabled();

    fireEvent.change(input, { target: { value: "SWITCH" } });
    expect(switchBtn).not.toBeDisabled();

    fireEvent.click(cancelBtn);
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(onSelectMethod).not.toHaveBeenCalled();
  });

  it("shows the shared playit agent running state with Host Agent Settings link", () => {
    renderSelector();

    expect(screen.getByText("Shared agent: running")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Host Agent Settings/i })).toHaveAttribute(
      "href",
      "/settings?tab=access",
    );
    expect(
      screen.getByRole("button", { name: "Save & Apply playit.gg Exposure" }),
    ).toHaveTextContent("Reapply");
    expect(screen.queryByRole("button", { name: "Authorize with playit.gg" })).not.toBeInTheDocument();
  });

  function renderPortForward(
    exposureOverrides: Partial<ServerExposureResponse>,
    onSaveExposure = vi.fn(),
  ) {
    const baseTarget = mockExposure.targets[0];
    const utils = render(
      <ServerExposureMethodSelector
        exposure={{
          ...mockExposure,
          method: "port_forward",
          desired_state: "ENABLED",
          aggregate_status: "ACTIVE",
          allocated_game_port: 25565,
          targets: [{ ...baseTarget, public_address: null }],
          ...exposureOverrides,
        }}
        agent={mockAgent}
        draftMethod="port_forward"
        onSelectMethod={vi.fn()}
        onSaveExposure={onSaveExposure}
        onGenerateClaim={vi.fn()}
        onResetAgent={vi.fn()}
      />,
    );
    return { onSaveExposure, ...utils };
  }

  it("prefills manual Public address and External port and saves them with router guidance", () => {
    const { onSaveExposure, container } = renderPortForward({
      upnp_status: "MANUAL",
      base_domain: "manual.example.com",
      subdomain_prefix: "",
      targets: [
        {
          id: "tgt-1",
          exposure_id: "exp-1",
          protocol: "tcp",
          service_type: "java",
          local_port: 25565,
          public_address: "manual.example.com:25599",
          status: "ACTIVE",
          error_code: null,
          error_message: null,
          dashboard_url: null,
          setup_instructions: null,
        },
      ],
    });

    expect(screen.getByLabelText(/Public address/i)).toHaveValue("manual.example.com");
    expect(screen.getByLabelText(/External port/i)).toHaveValue("25599");
    expect(screen.getByText(/Manual setup\./i)).toBeInTheDocument();
    expect(container.textContent).toContain("25599 on your router to the server host");
    expect(container.textContent).toContain("port 25565");
    const portForwardCard = screen.getByRole("button", { name: /Port Forward/i });
    expect(portForwardCard.querySelector("svg")).not.toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSaveExposure).toHaveBeenCalledWith(
      expect.objectContaining({
        method: "port_forward",
        desired_state: "ENABLED",
        hostname: "manual.example.com",
        external_port: 25599,
      }),
    );
  });

  it("leaves Public address blank for UPnP auto-detect, validates input, and saves the external port", () => {
    const { onSaveExposure } = renderPortForward({ upnp_status: null, base_domain: null });

    const publicAddress = screen.getByLabelText(/Public address/i);
    expect(publicAddress).toHaveValue("");
    expect(publicAddress).toHaveAttribute("placeholder", "Auto-detect via UPnP");
    expect(screen.getByText(/Leave the address blank for UPnP/i)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/External port/i), { target: { value: "25599" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSaveExposure).toHaveBeenCalledWith(
      expect.objectContaining({
        method: "port_forward",
        hostname: undefined,
        external_port: 25599,
      }),
    );

    fireEvent.change(publicAddress, { target: { value: "999.999.999.999:25599" } });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Enter an IPv4 address or domain without a port.",
    );
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("saves a DNS alias as subdomain_prefix and base_domain when the manual host is blank", () => {
    const { onSaveExposure } = renderPortForward({ upnp_status: null, base_domain: null });

    fireEvent.change(screen.getByLabelText(/DNS alias/i), {
      target: { value: "play.example.com" },
    });
    expect(screen.getByRole("checkbox", { name: /SRV helper/i })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSaveExposure).toHaveBeenCalledWith(
      expect.objectContaining({
        method: "port_forward",
        hostname: undefined,
        subdomain_prefix: "play",
        base_domain: "example.com",
      }),
    );
  });
});
