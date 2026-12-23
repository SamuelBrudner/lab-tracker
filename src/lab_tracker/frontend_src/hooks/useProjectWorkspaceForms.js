import * as React from "react";

import { QUESTION_TYPES } from "../shared/constants.js";

const { useCallback, useEffect, useState } = React;
const EMPTY_QUESTION = {
  questionText: "",
  questionType: "descriptive",
  questionHypothesis: "",
  questionParentIds: [],
};

// Keep unfinished text and its edits in the project where they were made.
// A late save also updates only its own project, even after a switch.
function useProjectValue(projectId, initial) {
  const [values, setValues] = useState({});
  const update = useCallback((change) => {
    setValues((current) => {
      const before = current[projectId] ?? initial;
      const next = typeof change === "function" ? change(before) : change;
      return before === next ? current : { ...current, [projectId]: next };
    });
  }, [initial, projectId]);
  return [values[projectId] ?? initial, update];
}

// Keep a whole entry together. If a user edits even one field during the
// request, its successful reply must leave the next draft ready to submit.
function useProjectDraft(projectId, initial) {
  const [draft, setDraft] = useProjectValue(projectId, initial);
  function edit(field) {
    return (value) => setDraft((current) => ({ ...current, [field]: value }));
  }
  function clearSaved(next = initial) {
    setDraft((current) => current === draft ? next : current);
  }
  return { draft, edit, clearSaved, setDraft };
}

function useProjectWorkspaceForms({ collectionsLoaded, questions, selectedProjectId }) {
  const { draft, edit, clearSaved, setDraft } = useProjectDraft(selectedProjectId, EMPTY_QUESTION);
  const [noteText, setNoteText] = useProjectValue(selectedProjectId, "");
  const [sessionType, setSessionType] = useProjectValue(selectedProjectId, "scientific");
  const [primary, setSessionPrimaryQuestionId] = useProjectValue(selectedProjectId, "");
  // Empty lists during a project switch must not erase the previous selection.
  const active = questions.filter((question) => question.status === "active");
  const sessionPrimaryQuestionId = active.some((question) => question.question_id === primary)
    ? primary
    : active[0]?.question_id || "";

  useEffect(() => {
    if (!collectionsLoaded) return;
    const validQuestionIds = new Set(questions.map((item) => item.question_id));
    setDraft((current) => {
      const ids = current.questionParentIds.filter((id) => validQuestionIds.has(id));
      return ids.length === current.questionParentIds.length
        ? current
        : { ...current, questionParentIds: ids };
    });
  }, [collectionsLoaded, questions, setDraft, draft.questionParentIds]);

  return {
    ...draft,
    restoreQuestion(questionText, fields) {
      setDraft({
        questionText,
        questionType: QUESTION_TYPES.includes(fields?.questionType)
          ? fields.questionType
          : EMPTY_QUESTION.questionType,
        questionHypothesis: typeof fields?.questionHypothesis === "string" ? fields.questionHypothesis : "",
        questionParentIds: Array.isArray(fields?.questionParentIds) ? fields.questionParentIds : [],
      });
    },
    clearSavedQuestion: () => clearSaved({ ...EMPTY_QUESTION, questionType: draft.questionType }),
    noteText,
    sessionPrimaryQuestionId,
    sessionType,
    setNoteText,
    setQuestionHypothesis: edit("questionHypothesis"),
    setQuestionParentIds: edit("questionParentIds"),
    setQuestionText: edit("questionText"),
    setQuestionType: edit("questionType"),
    setSessionPrimaryQuestionId,
    setSessionType,
  };
}

export { useProjectDraft, useProjectValue, useProjectWorkspaceForms };
