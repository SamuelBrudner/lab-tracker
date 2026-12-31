// @ts-check

// Typed gateway for the project domain. Validators describe the representative
// shapes the frontend consumes; gateway functions fetch through the transport
// layer and validate at the network boundary so a malformed 2xx payload fails
// loudly instead of degrading to null/empty data downstream.
import { apiFetch, fetchAllPages } from "../api.js";
import {
  arrayOf, ContractError, nonNegativeInteger, nullish, object, oneOf, optional, parseResource, string,
} from "../contract.js";

/** @typedef {import("../../generated/openapi.js").operations["list_projects_projects_get"]["responses"][200]["content"]["application/json"]["data"][number]} Project */
/** @typedef {import("../../generated/openapi.js").operations["list_project_members_projects__project_id__members_get"]["responses"][200]["content"]["application/json"]["data"][number]} ProjectMembership */
/** @typedef {Pick<Project, "name" | "project_id">} ProjectDto */
/** @typedef {Pick<ProjectMembership, "role" | "user_id">} ProjectMembershipDto */
/** @typedef {import("../contract.js").Validator<ProjectDto>} ProjectValidator */
/** @typedef {import("../contract.js").Validator<ProjectMembershipDto>} ProjectMembershipValidator */

const membershipRoleShape = /** @type {import("../contract.js").Validator<ProjectMembership["role"]>} */ (
  oneOf("viewer", "contributor", "owner")
);

// A project as read by the workspace list (project_id) and detail cards (name).
/** @satisfies {ProjectValidator} */
const projectShape = object({
  name: string,
  project_id: string,
});

// A project membership row as read by the access boundary.
/** @satisfies {ProjectMembershipValidator} */
const memberShape = object({
  role: membershipRoleShape,
  user_id: string,
});

/** @typedef {import("../../generated/openapi.js").operations["get_project_access_projects__project_id__access_get"]["responses"][200]["content"]["application/json"]["data"]} ProjectAccess */
/** @satisfies {import("../contract.js").Validator<ProjectAccess>} */
const projectAccessShape = object({ project_id: string, role: membershipRoleShape });

/** @param {string} projectId */
async function getAccess(projectId, options = {}) {
  const envelope = await apiFetch(`/projects/${projectId}/access`, options);
  return parseResource(envelope, projectAccessShape);
}

/** @param {string} projectId @param {Record<string, unknown>} body */
async function addMember(projectId, body, options = {}) {
  const envelope = await apiFetch(`/projects/${projectId}/members`, {
    ...options, method: "POST", body,
  });
  return parseResource(envelope, memberShape);
}

// List every project, validating each item. Pagination stays in the transport
// layer (fetchAllPages) whose termination logic is subtle and already tested;
// this adds fail-loud item validation on top of it.
async function listProjects(options = {}) {
  const items = await fetchAllPages("/projects", options);
  return arrayOf(projectShape)(items, "projects");
}

/** @param {string} projectId */
async function listMembers(projectId, options = {}) {
  const items = await fetchAllPages(`/projects/${projectId}/members`, options);
  return { data: arrayOf(memberShape)(items, "members") };
}

const portfolioShape = arrayOf(object({
  project_group: nullish(object({ group_id: string, name: string })),
  project_count: nonNegativeInteger,
  projects: arrayOf(object({
    project_id: string,
    name: string,
    status: optional(string),
    open_question_count: optional(nonNegativeInteger),
    draft_dataset_count: optional(nonNegativeInteger),
    committed_dataset_count: optional(nonNegativeInteger),
    staged_analysis_count: optional(nonNegativeInteger),
    unreviewed_claim_count: optional(nonNegativeInteger),
    owners: optional(arrayOf(object({ user_id: string, username: nullish(string) }))),
    triage_flags: arrayOf(object({ key: string, label: string, count: nonNegativeInteger })),
  })),
}));

// Moving a project between groups while paging can duplicate it without
// changing the page totals. Never count or present those rows as current.
async function listPortfolio(options = {}) {
  const data = await fetchAllPages("/portfolio/summary", { limit: 100, ...options });
  const groups = portfolioShape(data, "portfolio");
  const groupIds = new Set();
  const projectIds = new Set();
  for (const group of groups) {
    const id = group.project_group?.group_id;
    if (groupIds.has(id) || group.projects.length !== group.project_count) {
      throw new ContractError("Inconsistent portfolio group.");
    }
    groupIds.add(id);
    for (const project of group.projects) {
      if (projectIds.has(project.project_id)) {
        throw new ContractError("Repeated portfolio project.");
      }
      projectIds.add(project.project_id);
    }
  }
  return groups;
}

export { addMember, getAccess, listMembers, listPortfolio, listProjects, memberShape, projectShape };
