import { fireEvent, screen, within } from "@testing-library/react";
import { expect } from "vitest";

export function setupCommands() {
  return screen.queryAllByRole("group", { name: /^Setup command: / }).map(group => {
    const command = within(group).getByRole("code");
    expect(command).toBeVisible();
    return command.textContent;
  });
}

export function copySetupCommand(title) {
  const group = within(screen.getByRole("group", { name: "Setup command: " + title }));
  fireEvent.click(group.getByRole("button", { name: "Copy" }));
  return group.getByRole("code").textContent;
}

export function expectCommandsWithheld() {
  expect(screen.queryByRole("button", { name: "Copy" })).toBeNull();
  expect(screen.queryByText(/^(?:uv tool install|lt setup connect|lt project bind|lt hooks install) /)).toBeNull();
}
