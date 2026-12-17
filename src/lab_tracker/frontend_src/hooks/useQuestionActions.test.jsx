import * as React from "react";

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { apiResponse, errorResponse, installFetchMock } from "../test/utils.js";
import { useQuestionActions } from "./useQuestionActions.js";

function Harness({ refreshProjectData }) {
  const [feedback, setFeedback] = React.useState("");
  const [questionText, setQuestionText] = React.useState("");
  const actions = useQuestionActions({
    canWrite: true,
    questionHypothesis: "",
    questionText,
    questionType: "descriptive",
    refreshProjectData,
    selectedProjectId: "project-1",
    setBusy: vi.fn(),
    setFlash: (message, error) => setFeedback(error || message),
    clearSavedQuestion: () => setQuestionText(""),
    token: "token-1",
  });
  return (
    <form onSubmit={actions.handleCreateQuestion}>
      <label>
        Question text
        <input value={questionText} onChange={event => setQuestionText(event.target.value)} />
      </label>
      <output>{feedback}</output>
      <button type="submit">Create</button>
      <button type="button" onClick={() => actions.handleActivateQuestion("question-1")}>
        Activate
      </button>
    </form>
  );
}

async function failedRefresh() {
  throw new Error("Network unavailable");
}

function submitQuestion(refreshProjectData) {
  render(<Harness refreshProjectData={refreshProjectData} />);
  const input = screen.getByLabelText("Question text");
  fireEvent.change(input, { target: { value: "Does sleep matter?" } });
  fireEvent.click(screen.getByRole("button", { name: "Create" }));
  return input;
}

describe("useQuestionActions", () => {
  it("reports a created question as staged when only the follow-up refresh fails", async () => {
    installFetchMock([
      { match: "/questions", method: "POST", response: apiResponse({ question_id: "question-new" }, 201) },
    ]);

    const input = submitQuestion(failedRefresh);
    expect(await screen.findByText(
      "Question staged, but the project view could not be refreshed: Network unavailable"
    )).toBeVisible();
    await waitFor(() => expect(input).toHaveValue(""));
  });

  it("keeps the typed question when the create request itself fails", async () => {
    installFetchMock([
      { match: "/questions", method: "POST", response: errorResponse("Question not saved", 500) },
    ]);
    const refresh = vi.fn();

    const input = submitQuestion(refresh);
    expect(await screen.findByText("Question not saved")).toBeVisible();
    expect(input).toHaveValue("Does sleep matter?");
    expect(refresh).not.toHaveBeenCalled();
  });

  it("reports an activated question as activated when only the refresh fails", async () => {
    installFetchMock([
      {
        match: "/questions/question-1",
        method: "PATCH",
        response: apiResponse({ question_id: "question-1", status: "active" }),
      },
    ]);

    render(<Harness refreshProjectData={failedRefresh} />);
    fireEvent.click(screen.getByRole("button", { name: "Activate" }));
    expect(await screen.findByText(
      "Question activated, but the project view could not be refreshed: Network unavailable"
    )).toBeVisible();
  });
});
