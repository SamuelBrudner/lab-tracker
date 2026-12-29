import * as React from "react";

import { apiListRequest, apiRequest, buildApiPath, fetchAllPages } from "../shared/api.js";
import { formatDate } from "../shared/formatters.js";
import { DailyReviewScheduleForm } from "./daily-review-schedule.jsx";
import { DelegatedCurationForm } from "./delegated-curation.jsx";
import { SessionSuggestionsCard } from "./sessions/SessionSuggestionsCard.jsx";
import { CatchUpReview } from "./graph-drafts/CatchUpReview.jsx";
import { ReviewEngagement } from "./graph-drafts/ReviewEngagement.jsx";

const { useCallback, useEffect, useMemo, useRef, useState } = React;

function batchNoteCount(batch) {
  return batch?.source_note_count || batch?.source_note_ids?.length || 1;
}

function pendingBatchStatus(status) {
  if (status === "ready" || status === "submitted" || status === "changes_requested") {
    return "pill review-pending";
  }
  if (status === "failed" || status === "rejected") {
    return "pill review-rejected";
  }
  return "pill";
}

function PendingBatchBanner({ enabled = true, token, navigate }) {
  const [batches, setBatches] = useState([]);
  const [batchTotal, setBatchTotal] = useState(0);
  const [loadError, setLoadError] = useState("");

  useEffect(() => {
    let canceled = false;
    setLoadError("");
    if (!enabled) {
      setBatches([]);
      setBatchTotal(0);
      return () => {
        canceled = true;
      };
    }
    apiListRequest(buildApiPath("/batches", { limit: 5, mine: true }), { token })
      .then(({ data, meta }) => {
        if (!canceled) {
          setBatches(data || []);
          setBatchTotal(Number(meta?.total ?? data?.length ?? 0));
        }
      })
      .catch((err) => {
        if (!canceled) {
          setBatches([]);
          setBatchTotal(0);
          setLoadError(
            `Could not load your daily reviews: ${err?.message || "request failed."}`
          );
        }
      });
    return () => {
      canceled = true;
    };
  }, [enabled, token]);

  if (loadError) {
    return (
      <p className="flash error" role="alert">
        {loadError}
      </p>
    );
  }
  if (batchTotal === 0 || batches.length === 0) {
    return null;
  }

  const meetingBatch = batches.find((batch) => (batch?.meeting_note_count || 0) > 0);
  const label = meetingBatch
    ? "A meeting is waiting to be fleshed out — review its scientific content"
    : batchTotal === 1
      ? "1 daily review ready"
      : `${batchTotal} daily reviews ready`;
  const firstBatch = meetingBatch || batches[0];
  return (
    <div className="flash ok batch-banner" role="status">
      <span>{label}</span>
      <button
        type="button"
        className="btn-secondary"
        onClick={() => navigate(`/app/batches/${firstBatch.change_set_id}`)}
      >
        Review
      </button>
      <button type="button" className="btn-secondary" onClick={() => navigate("/app/batches")}>
        View all
      </button>
    </div>
  );
}

// Capture clients that should update to this server's release, named by what
// they capture. The coverage read judges each capture source on its own and
// writes update_notice only when an update is recommended, so one machine can
// list its uv tool install and an analysis repo's environment separately, each
// with its own fix. Loaded apart from the queues so a failure here cannot hide
// them.
function captureSourceKey(source) {
  return [
    source.evidence_source_provider,
    source.evidence_adapter,
    source.capture_install_id,
    source.capture_host_label,
  ]
    .map((part) => part || "")
    .join(":");
}

function staleCaptureSources(coverage) {
  return (coverage?.capture_sources || []).filter((source) => source?.update_notice);
}

function StaleCaptureMachines({ projectId, token }) {
  const [staleInstalls, setStaleInstalls] = useState([]);
  const [loadError, setLoadError] = useState("");

  useEffect(() => {
    let canceled = false;
    setStaleInstalls([]);
    setLoadError("");
    if (!projectId) {
      return () => {
        canceled = true;
      };
    }
    apiRequest(`/projects/${encodeURIComponent(projectId)}/coverage`, { token })
      .then((coverage) => {
        if (!canceled) {
          setStaleInstalls(staleCaptureSources(coverage));
        }
      })
      .catch((err) => {
        if (!canceled) {
          setLoadError(
            `Could not check capture machines for updates: ${err?.message || "request failed."}`
          );
        }
      });
    return () => {
      canceled = true;
    };
  }, [projectId, token]);

  if (loadError) {
    return <p className="subtle">{loadError}</p>;
  }
  if (staleInstalls.length === 0) {
    return null;
  }
  return (
    <div className="flash ok" role="status">
      <strong>
        {staleInstalls.length === 1
          ? "A capture client needs a lab-tracker update"
          : `${staleInstalls.length} capture clients need a lab-tracker update`}
      </strong>
      <ul>
        {staleInstalls.map((source) => (
          <li key={captureSourceKey(source)}>
            {source.update_notice}
          </li>
        ))}
      </ul>
    </div>
  );
}

// Drafts started from a single capture ("Draft graph update" on a note or an
// image) are reviewed on the same page as the batches so they are not lost
// between the Capture page's last-ten list and nowhere.
function isCaptureDraft(draft) {
  return draft?.draft_mode !== "graph_batch" && draft?.purpose !== "member_checkpoint_alignment";
}

// If a list shifts between pages, a repeated row can hide another decision.
// Offer a fresh read instead of opening a stale or out-of-project review.
function checkedReviews(rows, projectId, idField = "change_set_id") {
  const seen = new Set();
  for (const row of rows) {
    const id = row?.[idField];
    if (!id || seen.has(id) || !row.project_id || (projectId && row.project_id !== projectId)) {
      throw new Error("Could not verify the review list. Please retry.");
    }
    seen.add(id);
  }
  return rows;
}

function CaptureDraftCards({ drafts, emptyMessage, navigate }) {
  if (drafts.length === 0) {
    return <p className="subtle">{emptyMessage}</p>;
  }
  return drafts.map((draft) => (
    <article className="item" key={draft.change_set_id}>
      <div className="item-head">
        <strong className="summary-clamp">{draft.summary || "Draft from a capture"}</strong>
        <span className={pendingBatchStatus(draft.status)}>{draft.status}</span>
      </div>
      <div className="inline">
        <span className="pill">{formatDate(draft.created_at)}</span>
        {draft.model ? <span className="pill">{draft.model}</span> : null}
      </div>
      <button
        type="button"
        className="btn-primary"
        onClick={() =>
          navigate(`/app/graph-drafts/${draft.change_set_id}?return_to=${encodeURIComponent("/app/batches")}`)
        }
      >
        Review draft
      </button>
    </article>
  ));
}

function BatchCards({ batches, emptyMessage, navigate }) {
  if (!batches) return null;
  if (batches.length === 0) {
    return <p className="subtle">{emptyMessage}</p>;
  }
  return batches.map((batch) => (
    <article className="item" key={batch.change_set_id}>
      <div className="item-head">
        <strong className="summary-clamp">{batch.summary || "Pending review"}</strong>
        <span className={pendingBatchStatus(batch.status)}>{batch.status}</span>
      </div>
      <div className="inline">
        <span className="pill">{formatDate(batch.created_at)}</span>
        <span className="pill">{batchNoteCount(batch)} notes</span>
        <span className="pill">{batch.operation_count ?? 0} ops</span>
        {batch.deferred_count > 0 ? (
          <span className="pill">{batch.deferred_count} deferred</span>
        ) : null}
        {batch.model ? <span className="pill">{batch.model}</span> : null}
      </div>
      {batch.triage_summary ? <p className="review-queue-prompt">
        {(batch.triage_summary.judgment || 0) + (batch.triage_summary.confirmations || 0)} decisions need your input
        {batch.triage_summary.later > 0 ? ` · ${batch.triage_summary.later} can wait` : ""}
      </p> : null}
      <button
        type="button"
        className="btn-primary"
        onClick={() => navigate(`/app/batches/${batch.change_set_id}`)}
      >
        Review batch
      </button>
    </article>
  ));
}

// Queue cards, actions and filters all belong to the selected project.
// Clear them immediately even if the next project never loads.
function BatchReviewPage(props) {
  return <ProjectReviews key={props.selectedProjectId || "all"} {...props} />;
}

function ProjectReviews({
  token,
  projects,
  selectedProjectId,
  onSelectedProjectChange,
  navigate,
  canManageGraph,
  canManageProject = false,
  user = null,
  canWrite = false,
  setBusy,
  setFlash,
}) {
  const [queues, setQueues] = useState({});
  const { batches, waitingBatches, needsCommitBatches, unassignedOversightBatches, runs } = queues;
  const [queueError, setQueueError] = useState("");
  const [captureDrafts, setCaptureDrafts] = useState(null);
  const [captureDraftsError, setCaptureDraftsError] = useState("");
  const [loading, setLoading] = useState(false);
  const [catchUp, setCatchUp] = useState(false);
  // Each load bumps the generation; results, failures and the loading reset of
  // a superseded load (e.g. for a previously selected project) are ignored.
  const loadGenerationRef = useRef(0);
  const captureDraftGenerationRef = useRef(0);
  // The project this page currently shows (null once unmounted). An async
  // action started for another project must not touch this page's state.
  const shownProjectIdRef = useRef(selectedProjectId);

  useEffect(() => {
    shownProjectIdRef.current = selectedProjectId;
    return () => {
      shownProjectIdRef.current = null;
    };
  }, [selectedProjectId]);

  const activeProject = useMemo(
    () => projects.find((project) => project.project_id === selectedProjectId) || null,
    [projects, selectedProjectId]
  );
  const waitingOnOthers = useMemo(() => {
    // An owner can have the same submission in both lists. Classifying
    // it as someone else's job requires a complete owner queue.
    if (!waitingBatches || !needsCommitBatches) return null;
    const needsCommitIds = new Set(
      needsCommitBatches.map((batch) => batch.change_set_id)
    );
    return waitingBatches.filter(
      (batch) => !needsCommitIds.has(batch.change_set_id)
    );
  }, [needsCommitBatches, waitingBatches]);

  const loadBatches = useCallback(async () => {
    const generation = ++loadGenerationRef.current;
    const isCurrent = () => generation === loadGenerationRef.current;
    setLoading(true);
    setQueueError("");
    const queue = (filters) => fetchAllPages(
      buildApiPath("/batches", { project_id: selectedProjectId, ...filters }),
      { token, limit: 100 }
    ).then((rows) => checkedReviews(rows, selectedProjectId));
    // A failed page must not turn an unfinished queue into an empty one,
    // or prevent opening reviews from the queues that did load.
    const [ready, waiting, commit, oversight, recent] = await Promise.allSettled([
      queue({ mine: true }),
      queue({ mine: true, status: "submitted" }),
      queue({ needs_commit: true }),
      canManageProject || !selectedProjectId ? queue({ unassigned_oversight: true }) : [],
      apiListRequest(buildApiPath("/batches/runs", {
        project_id: selectedProjectId, mine: true, limit: 20,
      }), { token }).then(({ data }) => checkedReviews(data, selectedProjectId, "run_id")),
    ]);
    if (!isCurrent()) return;
    const errors = [];
    function result(label, response) {
      if (response.status === "fulfilled") return response.value;
      errors.push(`${label}: ${response.reason?.message || "request failed."}`);
      return null;
    }
    setQueues({
      batches: result("Ready for you", ready),
      waitingBatches: result("Waiting on others", waiting),
      needsCommitBatches: result("Needs commit", commit),
      unassignedOversightBatches: result("Unassigned project oversight", oversight),
      runs: result("Recent runs", recent),
    });
    setQueueError(errors.join(" "));
    setLoading(false);
  }, [canManageProject, selectedProjectId, token]);

  useEffect(() => {
    loadBatches();
    return () => {
      // Invalidate the in-flight load on project change or unmount.
      loadGenerationRef.current += 1;
    };
  }, [loadBatches]);

  const loadCaptureDrafts = useCallback(() => {
    // Loaded apart from the batch queues so a failure here cannot hide them.
    const generation = ++captureDraftGenerationRef.current;
    setCaptureDrafts(null);
    setCaptureDraftsError("");
    Promise.all(
      ["ready", "changes_requested"].map((status) =>
        fetchAllPages(
          buildApiPath("/graph-drafts", { project_id: selectedProjectId, status }),
          { token, limit: 50 }
        )
      )
    )
      .then((pages) => {
        if (generation !== captureDraftGenerationRef.current) {
          return;
        }
        const drafts = checkedReviews(pages.flat(), selectedProjectId)
          .filter(isCaptureDraft)
          .sort((a, b) => (Date.parse(b.created_at || "") || 0) - (Date.parse(a.created_at || "") || 0));
        setCaptureDrafts(drafts);
      })
      .catch((err) => {
        if (generation === captureDraftGenerationRef.current) {
          setCaptureDraftsError(
            `Could not load drafts from captures: ${err?.message || "request failed."}`
          );
        }
      });
  }, [selectedProjectId, token]);

  useEffect(() => {
    loadCaptureDrafts();
    return () => {
      captureDraftGenerationRef.current += 1;
    };
  }, [loadCaptureDrafts]);

  async function runNow() {
    if (!selectedProjectId || !canManageGraph) {
      return;
    }
    const runProjectId = selectedProjectId;
    const runProjectName = activeProject?.name || "the previous project";
    setBusy(true);
    setFlash("", "");
    try {
      const run = await apiRequest("/batches/run-now", {
        body: { project_id: runProjectId },
        method: "POST",
        token,
      });
      if (run?.project_id !== runProjectId) {
        throw new Error("Could not verify this daily review. Check Recent Runs before trying again.");
      }
      // If the user moved to another project while the run (or the reload) was
      // in flight, this closure's loadBatches would replace that project's
      // queues with the old project's, and navigating would pull them away.
      const projectChanged = () => {
        if (shownProjectIdRef.current === runProjectId) {
          return false;
        }
        setFlash(
          run.status === "ready"
            ? `Daily review run for ${runProjectName} finished. Select it to see the results.`
            : `Select ${runProjectName} to see the daily review status.`
        );
        return true;
      };
      if (projectChanged()) {
        return;
      }
      await loadBatches();
      if (projectChanged()) {
        return;
      }
      if (run.status === "pending" || run.status === "running") {
        const state = run.status === "pending" ? "queued" : "in progress";
        setFlash(`Daily review is ${state}. Check Recent Runs for updates.`);
      } else if (run.change_set_id && (run.status === "ready" || run.status === "failed")) {
        navigate(`/app/batches/${run.change_set_id}`);
      } else if (run.status === "failed") {
        setFlash("", run.summary || "Daily review failed. Check Recent Runs for details.");
      } else if (run.status === "skipped") {
        setFlash(run.summary || "No staged notes found for this batch window.");
      } else {
        setFlash("", "Could not verify this daily review. Check Recent Runs before trying again.");
      }
    } catch (err) {
      setFlash("", err.message || "Failed to run the daily review.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <article className="card span-12">
      <div className="item-head">
        <h2>Daily review</h2>
        {loading ? <span className="pill">Loading...</span> : null}
      </div>

      <div className="review-layout">
        <section className="review-pane">
          <label>
            Project
            <select value={selectedProjectId || ""} onChange={onSelectedProjectChange}>
              <option value="">All accessible projects</option>
              {projects.map((project) => (
                <option key={project.project_id} value={project.project_id}>
                  {project.name}
                </option>
              ))}
            </select>
          </label>

          <div className="stack">
            <StaleCaptureMachines projectId={selectedProjectId} token={token} />
            <SessionSuggestionsCard
              projectId={selectedProjectId}
              token={token}
              canWrite={canManageGraph}
            />
            {queueError ? (
              <div role="alert">
                <p className="flash error">{queueError}</p>
                <button type="button" className="btn-secondary" onClick={loadBatches}>
                  Retry loading daily reviews
                </button>
              </div>
            ) : null}
            <h3>Ready for you</h3>
            {batches?.length > 1 ? <button type="button" className="btn-primary" onClick={() => setCatchUp(true)}>Triage across pending reviews</button> : null}
            {catchUp ? <CatchUpReview token={token} projectId={selectedProjectId} user={user} canWrite={canWrite} canManageGraph={canManageGraph} navigate={navigate} setBusy={setBusy} setFlash={setFlash} onClose={() => { setCatchUp(false); loadBatches(); }} /> : null}
            <BatchCards
              batches={batches}
              emptyMessage="No daily reviews need your response."
              navigate={navigate}
            />
            <h3 className="review-drafts-from-captures">Drafts from your captures</h3>
            {captureDraftsError ? (
              <div role="alert">
                <p className="flash error">{captureDraftsError}</p>
                <button type="button" className="btn-secondary" onClick={loadCaptureDrafts}>
                  Retry loading drafts
                </button>
              </div>
            ) : captureDrafts ? (
              <CaptureDraftCards
                drafts={captureDrafts}
                emptyMessage="No single-capture drafts are waiting for review."
                navigate={navigate}
              />
            ) : null}
            <h3>Waiting on others</h3>
            <BatchCards
              batches={waitingOnOthers}
              emptyMessage="Nothing is waiting for project review."
              navigate={navigate}
            />
            <h3>Needs commit</h3>
            <BatchCards
              batches={needsCommitBatches}
              emptyMessage="No submitted reviews need your approval."
              navigate={navigate}
            />
            {canManageProject || !selectedProjectId ? (
              <>
                <h3>Unassigned project oversight</h3>
                <BatchCards
                  batches={unassignedOversightBatches}
                  emptyMessage="No legacy unassigned reviews need owner recovery."
                  navigate={navigate}
                />
              </>
            ) : null}
          </div>
        </section>

        <section className="review-pane">
          <div className="item-head">
            <h3>Your cadence</h3>
            {activeProject ? <span className="pill">{activeProject.name}</span> : null}
          </div>
          <DailyReviewScheduleForm
            token={token}
            projectId={selectedProjectId}
            canManage={canManageGraph}
            setBusy={setBusy}
            setFlash={setFlash}
            onRunNow={runNow}
          />

          {canManageProject && selectedProjectId ? (
            <div className="stack">
              <ReviewEngagement token={token} projectId={selectedProjectId} />
              <h3>What AI may apply on its own</h3>
              <DelegatedCurationForm
                token={token}
                projectId={selectedProjectId}
                setBusy={setBusy}
                setFlash={setFlash}
              />
            </div>
          ) : null}

          <div className="stack">
            <h3>Recent Runs</h3>
            {runs?.length === 0 ? (
              <p className="subtle">No batch runs recorded.</p>
            ) : (
              runs?.map((run) => (
                <article className="item" key={run.run_id}>
                  <div className="item-head">
                    <strong>{run.status}</strong>
                    <span className="pill">{run.trigger}</span>
                  </div>
                  <div className="inline">
                    <span className="pill">{run.note_count} notes</span>
                    <span className="pill">{formatDate(run.window_end)}</span>
                  </div>
                  {run.summary ? <p className="summary-clamp">{run.summary}</p> : null}
                </article>
              ))
            )}
          </div>
        </section>
      </div>
    </article>
  );
}

export { BatchCards, BatchReviewPage, PendingBatchBanner };
