import * as React from "react";

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { DelegatedCurationForm } from "./delegated-curation.jsx";
import { apiResponse, errorResponse, installFetchMock } from "../test/utils.js";

const PATH = "/projects/project-1/graph-draft-batch-settings/project-default";

function projectDefault(overrides = {}) {
  return {
    delegated_curation: "off",
    delegated_curation_granted_at: null,
    delegated_curation_granted_by: null,
    enabled: false,
    project_id: "project-1",
    settings_id: "settings-default",
    updated_at: "2026-09-01T09:00:00Z",
    user_id: null,
    ...overrides,
  };
}

function installGrantRoutes(initial, bodies) {
  return installFetchMock([
    { match: PATH, response: apiResponse(initial) },
    {
      match: PATH,
      method: "PATCH",
      response: (request) => {
        const body = JSON.parse(request.init.body);
        bodies.push(body);
        const widened = body.delegated_curation !== "off";
        return apiResponse(
          projectDefault({
            delegated_curation: body.delegated_curation,
            delegated_curation_granted_at: widened ? "2026-09-02T09:00:00Z" : null,
            delegated_curation_granted_by: widened ? "owner-1" : null,
          })
        );
      },
    },
  ]);
}

function renderForm(props = {}) {
  const setFlash = vi.fn();
  render(
    <DelegatedCurationForm
      token="token-1"
      projectId="project-1"
      setBusy={vi.fn()}
      setFlash={setFlash}
      {...props}
    />
  );
  return { setFlash };
}

describe("DelegatedCurationForm", () => {
  it.each([
    ["an unavailable server", errorResponse("Unavailable", 503)],
    ["a partial reply", apiResponse(projectDefault(), 206)],
    ["another project", apiResponse(projectDefault({ project_id: "project-2" }))],
    ["a personal schedule", apiResponse(projectDefault({ user_id: "user-1" }))],
    ["a missing policy", apiResponse(projectDefault({ delegated_curation: null }))],
    ["an unknown policy", apiResponse(projectDefault({ delegated_curation: "unknown" }))],
  ])("keeps the grant unknown after %s until the owner can reload", async (_, reply) => {
    installFetchMock([{
      match: PATH,
      response: [reply, apiResponse(projectDefault({ delegated_curation: "organize" }))],
    }]);
    renderForm();

    const reload = await screen.findByRole("button", { name: "Reload delegated curation" });
    expect(screen.queryByText(/Every AI proposal waits/)).toBeNull();
    expect(screen.queryByRole("combobox")).toBeNull();
    fireEvent.click(reload);
    expect(await screen.findByRole("combobox")).toHaveValue("organize");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it.each([
    ["a lost reply", errorResponse("Server offline", 503)],
    ["a pending request", apiResponse(projectDefault(), 202)],
    ["another project", apiResponse(projectDefault({ project_id: "project-2" }))],
    ["a personal schedule", apiResponse(projectDefault({ user_id: "user-1" }))],
    ["the previous grant", apiResponse(projectDefault({ delegated_curation: "full" }))],
  ])("requires a fresh read to confirm withdrawal after %s", async (_, reply) => {
    const original = projectDefault({ delegated_curation: "full" });
    installFetchMock([
      { match: PATH, response: [apiResponse(original), apiResponse(projectDefault())] },
      { match: PATH, method: "PATCH", response: reply },
    ]);
    renderForm();
    const select = await screen.findByRole("combobox");
    await waitFor(() => expect(select).toHaveValue("full"));
    fireEvent.change(select, { target: { value: "off" } });
    fireEvent.click(screen.getByRole("button", { name: "Save delegated curation" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/Could not confirm/);
    expect(screen.queryByText(/Every AI proposal waits/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Reload delegated curation" }));
    expect(await screen.findByText(/Every AI proposal waits/)).toBeVisible();
    expect(screen.getByRole("combobox")).toHaveValue("off");
    expect(screen.getByRole("button", { name: "Save delegated curation" })).toBeDisabled();
  });

  it("prevents a second edit or grant until the first save finishes", async () => {
    let finish;
    installFetchMock([
      { match: PATH, response: apiResponse(projectDefault()) },
      {
        match: PATH, method: "PATCH",
        response: () => new Promise(resolve => {
          finish = () => resolve(apiResponse(projectDefault({
            delegated_curation: "organize",
            delegated_curation_granted_at: "2026-09-02T09:00:00Z",
          })));
        }),
      },
    ]);
    renderForm();
    const select = await screen.findByRole("combobox");
    await waitFor(() => expect(select).toBeEnabled());
    fireEvent.change(select, { target: { value: "organize" } });
    const consent = screen.getByRole("checkbox");
    fireEvent.click(consent);
    const save = screen.getByRole("button", { name: "Save delegated curation" });
    fireEvent.click(save);
    expect(save).toBeDisabled();
    expect(consent).toBeDisabled();
    expect(select).toBeDisabled();
    finish();
    expect(await screen.findByText(/^Granted /)).toHaveTextContent("(organize)");
    expect(select).toBeEnabled();
  });

  it("widens the grant only with the acknowledgement in the same request", async () => {
    const bodies = [];
    installGrantRoutes(projectDefault(), bodies);
    renderForm();

    const select = await screen.findByLabelText("Delegated curation");
    await waitFor(() => expect(select).not.toBeDisabled());
    expect(select).toHaveValue("off");
    expect(screen.queryByLabelText(/I understand that AI will change/)).not.toBeInTheDocument();

    fireEvent.change(select, { target: { value: "organize" } });
    const consent = await screen.findByLabelText(/I understand that AI will change/);
    const save = screen.getByRole("button", { name: "Save delegated curation" });
    expect(save).toBeDisabled();

    fireEvent.click(consent);
    await waitFor(() => expect(save).not.toBeDisabled());
    fireEvent.click(save);

    await waitFor(() => expect(bodies).toHaveLength(1));
    expect(bodies[0]).toEqual({
      delegated_curation: "organize",
      delegated_curation_acknowledged: true,
    });
    expect(await screen.findByText(/^Granted /)).toBeInTheDocument();
    // Widening again is a fresh act of consent: the box comes back unticked.
    fireEvent.change(screen.getByLabelText("Delegated curation"), {
      target: { value: "full" },
    });
    const again = await screen.findByLabelText(/I understand that AI will change/);
    expect(again).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Save delegated curation" })).toBeDisabled();
  });

  it("turns the grant off without any acknowledgement", async () => {
    const bodies = [];
    installGrantRoutes(
      projectDefault({
        delegated_curation: "full",
        delegated_curation_granted_at: "2026-09-01T09:00:00Z",
        delegated_curation_granted_by: "owner-1",
      }),
      bodies
    );
    const { setFlash } = renderForm();

    const select = await screen.findByLabelText("Delegated curation");
    await waitFor(() => expect(select).toHaveValue("full"));
    expect(screen.getByText(/^Granted /)).toBeInTheDocument();

    fireEvent.change(select, { target: { value: "off" } });
    expect(screen.queryByLabelText(/I understand that AI will change/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Save delegated curation" }));

    await waitFor(() => expect(bodies).toEqual([{ delegated_curation: "off" }]));
    await waitFor(() => expect(screen.queryByText(/^Granted /)).not.toBeInTheDocument());
    expect(setFlash).toHaveBeenLastCalledWith(
      "Delegated curation is off; every proposal waits for a person again."
    );
  });

  it("keeps a new owner's view when an old account's save finishes late", async () => {
    let finish;
    installFetchMock([
      { match: PATH, response: apiResponse(projectDefault()) },
      {
        match: PATH,
        method: "PATCH",
        response: () => new Promise(resolve => {
          finish = () => resolve(apiResponse(projectDefault({ delegated_curation: "full" })));
        }),
      },
    ]);
    const settings = token => (
      <DelegatedCurationForm
        token={token}
        projectId="project-1"
        setBusy={vi.fn()}
        setFlash={vi.fn()}
      />
    );
    const { rerender } = render(settings("first-owner"));
    const select = await screen.findByRole("combobox");
    await waitFor(() => expect(select).toBeEnabled());
    fireEvent.change(select, { target: { value: "full" } });
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Save delegated curation" }));

    rerender(settings("second-owner"));
    await waitFor(() => expect(screen.getByRole("combobox")).toHaveValue("off"));
    await React.act(async () => finish());
    expect(screen.getByRole("combobox")).toHaveValue("off");
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.queryByText(/AI may apply every proposal/)).toBeNull();
  });

  it("ignores a late load for a previously selected project", async () => {
    let resolveFirst = null;
    installFetchMock([
      {
        match: PATH,
        response: () =>
          new Promise((resolve) => {
            resolveFirst = () =>
              resolve(apiResponse(projectDefault({ delegated_curation: "full" })));
          }),
      },
      {
        match: "/projects/project-2/graph-draft-batch-settings/project-default",
        response: apiResponse(projectDefault({ project_id: "project-2" })),
      },
    ]);
    const { rerender } = render(
      <DelegatedCurationForm
        token="token-1"
        projectId="project-1"
        setBusy={vi.fn()}
        setFlash={vi.fn()}
      />
    );
    await waitFor(() => expect(resolveFirst).not.toBeNull());
    rerender(
      <DelegatedCurationForm
        token="token-1"
        projectId="project-2"
        setBusy={vi.fn()}
        setFlash={vi.fn()}
      />
    );
    const select = await screen.findByLabelText("Delegated curation");
    await waitFor(() => expect(select).not.toBeDisabled());
    await React.act(async () => resolveFirst());
    expect(screen.getByLabelText("Delegated curation")).toHaveValue("off");
  });
});
