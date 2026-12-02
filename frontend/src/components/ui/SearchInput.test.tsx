import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { SearchInput } from "./SearchInput";

describe("SearchInput", () => {
  it("renders with searchbox role and defaults aria-label to placeholder", () => {
    render(
      <SearchInput
        value=""
        onChange={vi.fn()}
        placeholder="Search mods..."
      />,
    );

    const input = screen.getByRole("searchbox", { name: "Search mods..." });
    expect(input).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Clear search" })).not.toBeInTheDocument();
  });

  it("renders clear button when value is non-empty and invokes onChange + onClear", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const onClear = vi.fn();

    render(
      <SearchInput
        value="sodium"
        onChange={onChange}
        onClear={onClear}
        placeholder="Search mods..."
      />,
    );

    const clearBtn = screen.getByRole("button", { name: "Clear search" });
    await user.click(clearBtn);

    expect(onChange).toHaveBeenCalledWith("");
    expect(onClear).toHaveBeenCalledTimes(1);
  });

  it("clears value on Escape and stops propagation so parent overlays stay open", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const onClear = vi.fn();
    const parentKeyDown = vi.fn();

    render(
      <div onKeyDown={parentKeyDown}>
        <SearchInput
          value="lithium"
          onChange={onChange}
          onClear={onClear}
          placeholder="Filter..."
        />
      </div>,
    );

    const input = screen.getByRole("searchbox", { name: "Filter..." });
    input.focus();
    await user.keyboard("{Escape}");

    expect(onChange).toHaveBeenCalledWith("");
    expect(onClear).toHaveBeenCalledTimes(1);
    expect(parentKeyDown).not.toHaveBeenCalled();
  });

  it("does not stop Escape propagation when value is already empty", async () => {
    const user = userEvent.setup();
    const parentKeyDown = vi.fn();

    render(
      <div onKeyDown={parentKeyDown}>
        <SearchInput value="" onChange={vi.fn()} placeholder="Filter..." />
      </div>,
    );

    const input = screen.getByRole("searchbox", { name: "Filter..." });
    input.focus();
    await user.keyboard("{Escape}");

    expect(parentKeyDown).toHaveBeenCalledTimes(1);
  });

  it("prevents form submission on Enter by default, and allows it when allowFormSubmit is true", () => {
    const onSubmitBlocked = vi.fn((e: React.FormEvent) => e.preventDefault());
    const { rerender } = render(
      <form onSubmit={onSubmitBlocked}>
        <SearchInput value="abc" onChange={vi.fn()} placeholder="Settings..." />
      </form>,
    );

    const input = screen.getByRole("searchbox", { name: "Settings..." });
    const enterBlocked = fireEvent.keyDown(input, { key: "Enter", code: "Enter" });
    expect(enterBlocked).toBe(false);

    const onSubmitAllowed = vi.fn((e: React.FormEvent) => e.preventDefault());
    rerender(
      <form onSubmit={onSubmitAllowed}>
        <SearchInput
          value="abc"
          onChange={vi.fn()}
          placeholder="Settings..."
          allowFormSubmit
        />
      </form>,
    );

    const enterAllowed = fireEvent.keyDown(input, { key: "Enter", code: "Enter" });
    expect(enterAllowed).toBe(true);
  });

  it("renders loading spinner when isLoading is true", () => {
    render(
      <SearchInput
        value="worldedit"
        onChange={vi.fn()}
        isLoading
        placeholder="Search marketplace..."
      />,
    );

    expect(screen.getByRole("status", { name: "Searching" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Clear search" })).toBeInTheDocument();
  });
});
