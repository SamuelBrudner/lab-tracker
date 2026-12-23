export const PROJECT_ID = "0d637c19-0060-4dc7-8304-ef7c8c940d85";

export function onboarding(overrides = {}) {
  return {
    alignment: { draft: null, mode: "none", question_resolutions: [], resolved_at: null },
    brief_markdown: "",
    capabilities: {
      can_align: true,
      can_capture: true,
      can_commit: false,
      can_create_checkpoint: true,
      can_read: true,
    },
    checkpoint: null,
    first_capture: null,
    guided_fields: {
      current_output_or_decision: "",
      live_questions: [],
      next_move: "",
      source_text_present: false,
      strongest_recent_context: "",
    },
    map_items: [],
    member_complete: false,
    owner_commit_pending: false,
    project_id: PROJECT_ID,
    role: "contributor",
    state: "not_started",
    ...overrides,
  };
}
