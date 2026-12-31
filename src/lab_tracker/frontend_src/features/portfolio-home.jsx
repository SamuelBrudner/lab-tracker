import * as React from "react";

import { ContractError } from "../shared/contract.js";
import { projects } from "../shared/gateways/index.js";
import { formatDate } from "../shared/formatters.js";

const { useEffect, useMemo, useReducer, useState } = React;

function groupLabel(group) {
  return group?.project_group?.name || "Ungrouped projects";
}

function flagClass(flag) {
  if (flag.severity === "critical") {
    return "pill review-rejected";
  }
  if (flag.severity === "warning") {
    return "pill review-pending";
  }
  return "pill";
}

function plural(count, singular, pluralLabel = `${singular}s`) {
  if (count === undefined) return `${pluralLabel} unavailable`;
  return count === 1 ? `1 ${singular}` : `${count} ${pluralLabel}`;
}

function ownersLabel(project) {
  const owners = project?.owners || [];
  if (owners.length === 0) {
    return "No owner listed";
  }
  return owners.map((owner) => owner.username || owner.user_id).join(", ");
}

function projectRows(groups) {
  return groups.flatMap((group) => group.projects || []);
}

function PortfolioHome({ authEnabled, enabled, token, onOpenProject }) {
  const [revision, refresh] = useReducer((value) => value + 1, 0);
  const [result, setResult] = useState(null);

  useEffect(() => {
    if (!enabled) return;
    let current = true;
    projects.listPortfolio({ token }).then(
      (groups) => {
        if (current) setResult({ token, revision, groups });
      },
      (err) => {
        const error = err instanceof ContractError
          ? "Could not verify the portfolio. Refresh to try again."
          : err.message || "Failed to load portfolio summary.";
        if (current) setResult({ token, revision, error });
      }
    );
    return () => {
      current = false;
    };
  }, [enabled, token, revision]);

  // Hide the previous summary during a refresh, even before effects run.
  const loading = !result || result.token !== token || result.revision !== revision;
  const groups = loading ? null : result.groups;
  const error = loading ? "" : result.error;
  const rows = useMemo(() => projectRows(groups || []), [groups]);
  const triageFlagCount = useMemo(
    () => rows.reduce((total, project) => total + project.triage_flags.length, 0),
    [rows]
  );

  if (!enabled) {
    return null;
  }

  return (
    <article className="card span-12">
      <div className="item-head">
        <h2>Portfolio Home</h2>
        {loading ? <span className="pill">Loading...</span> : null}
      </div>
      {!authEnabled ? (
        <p className="warn">
          Local single-user mode: per-trainee differentiation is unavailable until multi-user auth
          is enabled.
        </p>
      ) : null}
      {error ? <p className="flash error" role="alert">{error}</p> : null}
      <div className="inline">
        {groups && (
          <>
            <div className="kpi">
              <span className="subtle">Projects</span>
              <strong>{rows.length}</strong>
            </div>
            <div className="kpi">
              <span className="subtle">Triage flags</span>
              <strong>{triageFlagCount}</strong>
            </div>
          </>
        )}
        <button type="button" className="btn-secondary" disabled={loading} onClick={refresh}>
          Refresh
        </button>
      </div>

      <div className="stack detail-actions">
        {groups?.length === 0 ? (
          <p className="subtle">No portfolio rows available.</p>
        ) : (
          groups?.map((group) => (
            <section className="stack" key={group.project_group?.group_id || "ungrouped"}>
              <div className="item-head">
                <h3>{groupLabel(group)}</h3>
                <span className="pill">{plural(group.project_count, "project")}</span>
              </div>
              {group.projects.map((project) => (
                <article className="item" key={project.project_id}>
                  <div className="item-head">
                    <strong>{project.name}</strong>
                    {project.status ? <span className="pill">{project.status}</span> : null}
                  </div>
                  <div className="inline">
                    <span className="pill">
                      {plural(project.open_question_count, "open question")}
                    </span>
                    <span className="pill">
                      {plural(project.draft_dataset_count, "draft dataset")}
                    </span>
                    <span className="pill">
                      {plural(project.committed_dataset_count, "committed dataset")}
                    </span>
                    <span className="pill">
                      {plural(project.staged_analysis_count, "staged analysis", "staged analyses")}
                    </span>
                    <span className="pill">
                      {plural(project.unreviewed_claim_count, "unreviewed claim")}
                    </span>
                  </div>
                  <div className="inline">
                    {project.triage_flags.length === 0 ? (
                      <span className="pill review-approved">No triage flags</span>
                    ) : (
                      project.triage_flags.map((flag) => (
                        <span className={flagClass(flag)} key={flag.key}>
                          {flag.label}: {flag.count}
                        </span>
                      ))
                    )}
                  </div>
                  <p className="subtle">Owners: {ownersLabel(project)}</p>
                  <p className="subtle">
                    Last activity: {project.last_activity_at ? formatDate(project.last_activity_at) : "none"}
                  </p>
                  <button
                    type="button"
                    className="btn-secondary"
                    onClick={() => onOpenProject(project.project_id)}
                  >
                    Open project
                  </button>
                </article>
              ))}
            </section>
          ))
        )}
      </div>
    </article>
  );
}

export { PortfolioHome };
