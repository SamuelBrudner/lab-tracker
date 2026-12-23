import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { AppNavigation, UpdateAvailableBanner, WorkflowCoverageCard } from "./ui.jsx";

describe("UpdateAvailableBanner", () => {
  it("prompts for a deliberate reload when an update is ready", () => {
    const onReload = vi.fn();

    render(<UpdateAvailableBanner onReload={onReload} />);

    expect(screen.getByRole("status")).toHaveTextContent(
      "An updated version of Lab Tracker is ready."
    );
    fireEvent.click(screen.getByRole("button", { name: "Reload to update" }));

    expect(onReload).toHaveBeenCalledTimes(1);
  });

  it("stays hidden when no update is ready", () => {
    const { container } = render(<UpdateAvailableBanner />);

    expect(container).toBeEmptyDOMElement();
  });
});

describe("AppNavigation", () => {
  it.each([false, true])("opens Settings and shows Users only for admins (admin: %s)", isAdmin => {
    render(<AppNavigation activeKind="home" isAdmin={isAdmin} navigate={vi.fn()} />);
    const nav = within(screen.getByRole("navigation", { name: "Primary" }));
    expect(nav.getByRole("button", { name: "Home", current: "page" })).toBeVisible();
    fireEvent.click(nav.getByText("Settings"));
    for (const name of ["Devices", "Agents", "Setup"]) {
      expect(nav.getByRole("button", { name })).toBeVisible();
    }
    if (isAdmin) expect(nav.getByRole("button", { name: "Users" })).toBeVisible();
    else expect(nav.queryByRole("button", { name: "Users" })).toBeNull();
  });

  it("navigates to /app/batches and /app/graph", () => {
    const navigate = vi.fn();
    render(<AppNavigation activeKind="home" navigate={navigate} />);

    fireEvent.click(screen.getByRole("button", { name: "Review" }));
    fireEvent.click(screen.getByRole("button", { name: "Graph" }));

    expect(navigate.mock.calls).toEqual([["/app/batches"], ["/app/graph"]]);
  });

  it("marks Review active on batch and graph-draft routes", () => {
    for (const kind of ["batches", "batch", "graph-draft"]) {
      const { unmount } = render(<AppNavigation activeKind={kind} navigate={vi.fn()} />);
      expect(screen.getByRole("button", { name: "Review" })).toHaveAttribute("aria-current", "page");
      expect(screen.getByRole("button", { name: "Graph" })).not.toHaveAttribute("aria-current", "page");
      unmount();
    }

    render(<AppNavigation activeKind="graph" navigate={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Graph" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("button", { name: "Review" })).not.toHaveAttribute("aria-current", "page");
  });

  it("opens the Settings group when a settings page is active", () => {
    render(<AppNavigation activeKind="devices" navigate={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Devices", current: "page" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Home" })).not.toHaveAttribute("aria-current");
  });
});

describe("WorkflowCoverageCard", () => {
  it("names capture, review and recall in order", () => {
    render(<WorkflowCoverageCard />);

    expect(
      screen.getByRole("heading", { name: "Capture, review, recall" })
    ).toBeInTheDocument();
    const items = screen.getAllByText(/^[123]\. /).map((element) => element.textContent);
    expect(items).toHaveLength(3);
    expect(items[0]).toMatch(/^1\. Capture/);
    expect(items[1]).toMatch(/^2\. Review/);
    expect(items[2]).toMatch(/^3\. Recall/);
    expect(items[1]).toContain("only you commit");
  });
});
