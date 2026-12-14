import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ProjectCard } from "./ProjectCard";
import type { PluginSearchResultResponse } from "@/types";

const mockProject: PluginSearchResultResponse = {
  project_id: "essentialsx",
  slug: "essentialsx",
  title: "EssentialsX",
  description: "Essential commands",
  author: "Essentials Team",
  project_types: ["plugin"],
  downloads: 1_200_000,
  follows: 100,
  icon_url: "",
  latest_version_id: "v1",
  categories: ["management", "economy"],
  loaders: ["paper", "spigot"],
  client_side: "unsupported",
  server_side: "required",
  date_modified: new Date(Date.now() - 3 * 24 * 60 * 60 * 1000).toISOString(),
  color: null,
};

function renderCard(
  project: PluginSearchResultResponse = mockProject,
  searchParams = new URLSearchParams(),
  onInstall = vi.fn(),
) {
  return render(
    <MemoryRouter>
      <ProjectCard project={project} searchParams={searchParams} onInstall={onInstall} />
    </MemoryRouter>,
  );
}

describe("ProjectCard", () => {
  it("renders title, author and description", () => {
    renderCard();
    expect(screen.getByText("EssentialsX")).toBeInTheDocument();
    expect(screen.getByText(/by Essentials Team/)).toBeInTheDocument();
    expect(screen.getByText("Essential commands")).toBeInTheDocument();
  });

  it("keeps the platform summary short and links the title to details", () => {
    renderCard();
    expect(screen.getByText("Paper")).toBeInTheDocument();
    expect(screen.getByText("Spigot")).toBeInTheDocument();
    expect(screen.getByText("Server-side")).toBeInTheDocument();
    expect(screen.queryByText("management")).not.toBeInTheDocument();

    expect(screen.queryByRole("link", { name: /more tags/ })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "EssentialsX" })).toHaveAttribute("href", "/marketplace/essentialsx");
  });

  it("shows all pills when the tag count is under the cap", () => {
    renderCard({ ...mockProject, loaders: ["paper"], categories: ["management"] });
    expect(screen.getByText("Paper")).toBeInTheDocument();
    expect(screen.getByText("management")).toBeInTheDocument();
    expect(screen.getByText("Server-side")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /more tags/ })).not.toBeInTheDocument();
  });

  it("summarizes three platforms without an overflow counter", () => {
    renderCard({
      ...mockProject,
      loaders: ["paper", "spigot", "purpur", "folia", "bukkit"],
    });
    expect(screen.getByText("Purpur")).toBeInTheDocument();
    expect(screen.queryByText("Folia")).not.toBeInTheDocument();
    expect(screen.queryByText(/^\+\d+/)).not.toBeInTheDocument();
  });

  it("renders formatted downloads, follows and relative updated time", () => {
    renderCard();
    expect(screen.getByText("1.2M")).toBeInTheDocument();
    expect(screen.getByText("100")).toBeInTheDocument();
    expect(screen.getByText(/Updated 3d ago/)).toBeInTheDocument();
  });

  it("links to the project detail page preserving search params", () => {
    renderCard(mockProject, new URLSearchParams("q=essentials&type=plugin"));
    const links = screen.getAllByRole("link", { name: /EssentialsX/ });
    expect(links).toHaveLength(2);
    for (const link of links) {
      expect(link).toHaveAttribute("href", "/marketplace/essentialsx?q=essentials&type=plugin");
    }
    expect(screen.getByRole("link", { name: "View EssentialsX details" })).toHaveAttribute(
      "href",
      "/marketplace/essentialsx?q=essentials&type=plugin",
    );
  });

  it("shows Installed badge and Reinstall button when isInstalled is true", () => {
    render(
      <MemoryRouter>
        <ProjectCard project={mockProject} searchParams={new URLSearchParams()} isInstalled onInstall={vi.fn()} />
      </MemoryRouter>
    );
    expect(screen.getByText("Installed")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reinstall" })).toBeInTheDocument();
  });

  it("invokes onInstall when the Install button is clicked", () => {
    const onInstall = vi.fn();
    renderCard(mockProject, new URLSearchParams(), onInstall);
    fireEvent.click(screen.getByRole("button", { name: /Install/i }));
    expect(onInstall).toHaveBeenCalledWith(mockProject);
  });

  it("renders no updated time when date_modified is missing", () => {
    renderCard({ ...mockProject, date_modified: "" });
    expect(screen.queryByText(/Updated/)).not.toBeInTheDocument();
  });

  it("tolerates missing loaders and categories", () => {
    renderCard({ ...mockProject, loaders: [], categories: [] });
    expect(screen.queryByText("Paper")).not.toBeInTheDocument();
    expect(screen.queryByText("management")).not.toBeInTheDocument();
  });

  it("renders properly in list view mode", () => {
    render(
      <MemoryRouter>
        <ProjectCard
          project={mockProject}
          searchParams={new URLSearchParams()}
          onInstall={vi.fn()}
          viewMode="list"
        />
      </MemoryRouter>,
    );
    expect(screen.getByText("EssentialsX")).toBeInTheDocument();
    expect(screen.getByText(/by Essentials Team/)).toBeInTheDocument();
    expect(screen.getByText("Essential commands")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Install/i })).toBeInTheDocument();
  });
});