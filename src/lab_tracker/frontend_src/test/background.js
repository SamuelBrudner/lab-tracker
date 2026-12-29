// Optional panels mounted next to the workflow under test. Opt in by project
// and screen, after any data specific to the scenario.
import {
  activeSessionsPath, apiResponse, captureAnalysesPath, captureClaimsPath, committedAnalysesPath,
  datasetCountPath, datasetListPath, noteCountPath, paged, pendingNotesPath, projectMembersPath,
  questionCountPath, questionListPath, recentNotesPath, stagedAnalysesPath,
} from "./fixtures.js";

const emptyList = (match) => ({ match, response: paged([]) });

export function emptyRoster(projectId) {
  return emptyList(projectMembersPath(projectId));
}

export function noOwnerReviews(projectId) {
  return emptyList(`/projects/${projectId}/member-onboarding/owner-queue`);
}

export function noSuggestions(projectId) {
  return {
    match: `/projects/${projectId}/session-suggestions`,
    response: apiResponse({ project_id: projectId, suggestions: [] }),
  };
}

export function noCaptureSources(projectId) {
  return {
    match: `/projects/${projectId}/coverage`,
    response: apiResponse({ project_id: projectId, capture_sources: [] }),
  };
}

export function dashboardPanels(projectId) {
  return [noOwnerReviews(projectId), noSuggestions(projectId), noCaptureSources(projectId), emptyRoster(projectId)];
}

export function emptyWorkspace(projectId) {
  return [
    ...dashboardPanels(projectId),
    ...[
      questionListPath(projectId), datasetListPath(projectId), noteCountPath(projectId),
      recentNotesPath(projectId), activeSessionsPath(projectId), stagedAnalysesPath(projectId),
      committedAnalysesPath(projectId),
    ].map(emptyList),
  ];
}

export function emptySummary(projectId) {
  return [questionCountPath(projectId), datasetCountPath(projectId), noteCountPath(projectId)].map(emptyList);
}

export function mobilePanels(projectId) {
  return [
    captureAnalysesPath(projectId), captureClaimsPath(projectId), pendingNotesPath(projectId),
    `/graph-drafts?project_id=${projectId}&limit=10`,
  ].map(emptyList);
}

export function noProposedLinks(projectId) {
  return emptyList(`/provenance-links?limit=50&project_id=${projectId}&status=proposed`);
}

export function draftReviewPanels(projectId) {
  return [
    noProposedLinks(projectId),
    {
      match: `/projects/${projectId}/draft-quality`,
      response: apiResponse({ change_set_count: 0, cells: [], groups: [] }),
    },
  ];
}

export function noDrafts(projectId) {
  const scope = projectId ? `project_id=${projectId}&` : "";
  return ["ready", "changes_requested"].map(status =>
    emptyList(`/graph-drafts?${scope}status=${status}&limit=50&offset=0`));
}

export function noPersonalSchedule(projectId) {
  return {
    match: `/projects/${projectId}/graph-draft-batch-settings`,
    response: apiResponse({ project_id: projectId, cadence_minutes: 1440, enabled: false }),
  };
}

export function noDelegation(projectId) {
  return {
    match: `/projects/${projectId}/graph-draft-batch-settings/project-default`,
    response: apiResponse({ project_id: projectId, delegated_curation: "off", user_id: null }),
  };
}

export function reviewQueues(projectId, { ready = [], runs = [], oversight = false } = {}) {
  const scope = projectId ? `project_id=${projectId}&` : "";
  return [
    { match: `/batches?${scope}mine=true&limit=100&offset=0`, response: paged(ready) },
    emptyList(`/batches?${scope}mine=true&status=submitted&limit=100&offset=0`),
    emptyList(`/batches?${scope}needs_commit=true&limit=100&offset=0`),
    { match: `/batches/runs?${scope}mine=true&limit=20`, response: paged(runs) },
    ...(oversight || !projectId
      ? [emptyList(`/batches?${scope}unassigned_oversight=true&limit=100&offset=0`)]
      : []),
  ];
}

export function emptyQueues(projectId) {
  return [
    ...noDrafts(projectId),
    ...reviewQueues(projectId),
    ...(projectId ? [noPersonalSchedule(projectId), noSuggestions(projectId)] : []),
  ];
}
