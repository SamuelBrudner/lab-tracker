import * as React from "react";

import { useGraphDraftWorkflow } from "../hooks/useGraphDraftWorkflow.js";
import { useReviewDictation } from "../hooks/useReviewDictation.js";
import { useSourceArtifactPreviews } from "../hooks/useSourceArtifactPreviews.js";
import { apiListRequest, buildApiPath } from "../shared/api.js";
import { AudioReviewConsole } from "./graph-drafts/AudioReviewConsole.jsx";
import { CaptureSetupTips } from "./graph-drafts/CaptureSetupTips.jsx";
import { DraftQualityLine } from "./graph-drafts/DraftQualityLine.jsx";
import { NarrativeReview } from "./graph-drafts/NarrativeReview.jsx";
import { OperationRow } from "./graph-drafts/OperationRow.jsx";
import { ProvenanceDetails } from "./graph-drafts/ProvenanceDetails.jsx";
import { ProvenanceLinkProposals } from "./graph-drafts/ProvenanceLinkProposals.jsx";
import { SourceArtifactEvidence } from "./graph-drafts/SourceArtifactEvidence.jsx";
import { SourceNoteActions } from "./graph-drafts/SourceNoteActions.jsx";
import { TriageReview } from "./graph-drafts/TriageReview.jsx";
import { decisionCounts, spokenReviewScript } from "./graph-drafts/format.js";
import { REJECT_REASONS, reasonForKey } from "./graph-drafts/review-reasons.js";
import { buildSourceArtifactReview } from "./graph-drafts/source-artifacts.js";

const ACCEPT_KEY = "a";
const DEFER_KEY = "d";
const REJECT_KEY = "r";
const REVIEWABLE_STATUSES = new Set(["ready", "changes_requested"]);

function isUndecided(operation) {
  return operation.status === "proposed" && !operation.deferred_at;
}

function isTypingTarget(target) {
  const tag = target?.tagName;
  return (
    tag === "INPUT" ||
    tag === "TEXTAREA" ||
    tag === "SELECT" ||
    Boolean(target?.isContentEditable)
  );
}

// After a commit: hand the reviewer straight to the next review that is
// waiting for them, or back to the queue when there is none.
function AfterCommitActions({ token, currentChangeSetId, navigate, backPath }) {
  const [nextId, setNextId] = React.useState(null);
  React.useEffect(() => {
    let canceled = false;
    apiListRequest(buildApiPath("/batches", { limit: 5, mine: true }), { token })
      .then(({ data }) => {
        if (canceled) {
          return;
        }
        const next = (data || []).find(
          (batch) =>
            batch.change_set_id !== currentChangeSetId && REVIEWABLE_STATUSES.has(batch.status)
        );
        setNextId(next?.change_set_id || "");
      })
      .catch(() => {
        if (!canceled) {
          setNextId("");
        }
      });
    return () => {
      canceled = true;
    };
  }, [currentChangeSetId, token]);

  return (
    <div className="review-committed" role="status">
      <div>
        <strong>Committed.</strong>{" "}
        <span className="subtle">
          {nextId === null
            ? "Checking for your next review…"
            : nextId
              ? "Another review is waiting for you."
              : "Nothing else is waiting for your review."}
        </span>
      </div>
      <div className="inline">
        {nextId ? (
          <button
            type="button"
            className="btn-primary"
            onClick={() => navigate(`/app/batches/${nextId}`)}
          >
            Next review
          </button>
        ) : null}
        <button type="button" className="btn-secondary" onClick={() => navigate(backPath)}>
          Back to queue
        </button>
      </div>
    </div>
  );
}

// A different draft owns a different editor, including pending saves and
// review shortcuts. Never reuse the previous draft's state on a history jump.
function GraphDraftDetailCard(props) {
  return <DraftReview key={props.changeSetId} {...props} />;
}

function DraftReview({
  token,
  changeSetId,
  navigate,
  canWrite,
  canManageGraph = false,
  user = null,
  setBusy,
  setFlash,
  backPath = "/app",
  allowBulkAccept = true,
  initialTriageGroupId = "",
  onChangeSet = null,
}) {
  const [chosenReviewView, setReviewView] = React.useState("triage");
  const workflow = useGraphDraftWorkflow({
    token,
    changeSetId,
    canWrite,
    canManageGraph,
    user,
    setBusy,
    setFlash,
  });
  const dictation = useReviewDictation({
    changeSetId,
    spokenReview: workflow.spokenReview,
    canEditDraft: workflow.canEditDraft,
    setFlash,
  });

  const {
    changeSet,
    payloads,
    operationReviewNotes,
    loading,
    error,
    accessError,
    commitMessage,
    setCommitMessage,
    suggestedCommitMessage,
    reviewNote,
    setReviewNote,
    pendingCommands,
    acceptedCount,
    undoableOperationIds,
    canEditDraft,
    canReviseDraft,
    supportsAiRevision,
    canSubmitDraft,
    canReviewDraft,
    canCommitDraft,
  } = workflow;
  React.useEffect(() => {
    if (changeSet?.change_set_id === changeSetId) {
      onChangeSet?.(changeSet);
    }
  }, [changeSet, changeSetId, onChangeSet]);
  const triageAvailable = Boolean(changeSet?.triage?.summary) &&
    changeSet?.purpose !== "member_checkpoint_alignment";
  const reviewView = chosenReviewView === "triage" && !triageAvailable ? "proposals" : chosenReviewView;
  const sourceReview = React.useMemo(
    () => buildSourceArtifactReview(changeSet),
    [changeSet]
  );
  const operations = React.useMemo(() => changeSet?.operations || [], [changeSet]);
  const counts = React.useMemo(() => decisionCounts(changeSet), [changeSet]);

  // Keyboard review loop over the proposal cards: j/k (or the arrows) move
  // the focused card, a accepts, d defers, and r asks for a reject reason
  // that the digits 1-7 supply (Escape backs out); each decision moves on
  // to the next undecided one. Shortcuts stay out of the way while a field
  // is being typed in.
  const [focusedOperationId, setFocusedOperationId] = React.useState("");
  const [reasonPromptOperationId, setReasonPromptOperationId] = React.useState("");
  const rowRefs = React.useRef({});
  const keyHandlerRef = React.useRef(null);

  function focusOperationAt(index) {
    const operation = operations[index];
    if (!operation) {
      return;
    }
    setFocusedOperationId(operation.operation_id);
    const node = rowRefs.current[operation.operation_id];
    if (node) {
      node.focus?.({ preventScroll: true });
      node.scrollIntoView?.({ block: "nearest" });
    }
  }

  function nextUndecidedIndex(from) {
    for (let index = from + 1; index < operations.length; index += 1) {
      if (isUndecided(operations[index])) {
        return index;
      }
    }
    for (let index = 0; index < from; index += 1) {
      if (isUndecided(operations[index])) {
        return index;
      }
    }
    return -1;
  }

  function advanceAfterDecision(current, decided) {
    if (!decided) {
      return;
    }
    const next = nextUndecidedIndex(current);
    if (next >= 0) {
      focusOperationAt(next);
    }
  }

  async function rejectWithReason(operation, reason) {
    setReasonPromptOperationId("");
    const current = operations.findIndex(
      (candidate) => candidate.operation_id === operation.operation_id
    );
    advanceAfterDecision(current, await workflow.rejectOperation(operation, reason));
  }

  async function deferFocused(operation, current) {
    advanceAfterDecision(current, await workflow.deferOperation(operation));
  }

  async function handleReviewKeyDown(event) {
    if (
      reviewView !== "proposals" ||
      !changeSet ||
      operations.length === 0 ||
      event.defaultPrevented ||
      event.altKey ||
      event.ctrlKey ||
      event.metaKey ||
      isTypingTarget(event.target)
    ) {
      return;
    }
    const current = operations.findIndex(
      (operation) => operation.operation_id === focusedOperationId
    );
    if (reasonPromptOperationId) {
      // A reject reason is being chosen: only its digits and Escape count.
      const prompted = operations.find(
        (operation) => operation.operation_id === reasonPromptOperationId
      );
      if (event.key === "Escape") {
        event.preventDefault();
        setReasonPromptOperationId("");
        return;
      }
      const reason = reasonForKey(REJECT_REASONS, event.key);
      if (reason && prompted && !pendingCommands[`op:${prompted.operation_id}`]) {
        event.preventDefault();
        await rejectWithReason(prompted, reason.value);
      }
      return;
    }
    if (event.key === "j" || event.key === "ArrowDown") {
      event.preventDefault();
      focusOperationAt(current < 0 ? 0 : Math.min(current + 1, operations.length - 1));
      return;
    }
    if (event.key === "k" || event.key === "ArrowUp") {
      event.preventDefault();
      focusOperationAt(current < 0 ? 0 : Math.max(current - 1, 0));
      return;
    }
    if (![ACCEPT_KEY, DEFER_KEY, REJECT_KEY].includes(event.key) || !canEditDraft || current < 0) {
      return;
    }
    event.preventDefault();
    const operation = operations[current];
    if (pendingCommands[`op:${operation.operation_id}`]) {
      return;
    }
    if (event.key === REJECT_KEY) {
      setReasonPromptOperationId(operation.operation_id);
      return;
    }
    if (event.key === DEFER_KEY) {
      await deferFocused(operation, current);
      return;
    }
    advanceAfterDecision(current, await workflow.saveOperation(operation, "accepted"));
  }

  // A layout effect, so the listener sees this render's handler as soon as it
  // commits. React can yield between a commit and its passive effects, and a
  // key pressed in that gap would otherwise run the previous render's handler.
  React.useLayoutEffect(() => {
    keyHandlerRef.current = handleReviewKeyDown;
  });
  React.useEffect(() => {
    const listener = (event) => keyHandlerRef.current?.(event);
    document.addEventListener("keydown", listener);
    return () => document.removeEventListener("keydown", listener);
  }, []);
  const sourcePreviews = useSourceArtifactPreviews(sourceReview.artifactsToLoad, token);
  const reviewAttachmentEvidence = changeSet?.context_packet?.review_attachment_evidence;
  const effectiveAllowBulkAccept =
    allowBulkAccept && changeSet?.purpose !== "member_checkpoint_alignment";
  const reviewAttachmentMessage =
    reviewAttachmentEvidence?.status === "unavailable"
      ? reviewAttachmentEvidence.message ||
        "Reviewer attachment previews are unavailable for this revision."
      : "";

  async function handleRevise() {
    const revised = await workflow.reviseDraft({
      isRecording: dictation.isRecording,
      feedback: dictation.reviseFeedback,
      audioFile: dictation.reviseAudio?.file || null,
      attachments: dictation.reviseAttachments,
    });
    if (revised) {
      dictation.resetReviseInputs();
    }
  }

  return (
    <article className="card span-12">
      <div className="item-head">
        <div className="review-title-row">
          <button type="button" className="btn-link" onClick={() => navigate(backPath)}>
            Back
          </button>
          <h2>Review</h2>
        </div>
        {loading ? <span className="pill">Loading...</span> : null}
      </div>
      {error ? <p className="flash error">{error}</p> : null}
      {accessError ? <p className="flash error">{accessError}</p> : null}

      {changeSet ? (
        <div className="daily-review-report">
          {changeSet.summary ? (
            <section className="review-summary" aria-label="Draft context">
              {String(changeSet.summary)
                .split(/\n{2,}/)
                .map((para) => para.trim())
                .filter(Boolean)
                .map((para, index) => (
                  <p key={index}>{para}</p>
                ))}
            </section>
          ) : null}
          {reviewView !== "triage" ? <DraftQualityLine projectId={changeSet.project_id} token={token} changeSet={changeSet} /> : null}
          {reviewView !== "triage" ? <p className="review-lead subtle">
            {changeSet.source_note_count || (changeSet.source_note_ids || []).length || 1}{" "}
            {(changeSet.source_note_count || (changeSet.source_note_ids || []).length || 1) === 1
              ? "capture"
              : "captures"}{" "}
            from this review became{" "}
            {(changeSet.operations || []).length === 1
              ? "1 proposal"
              : `${(changeSet.operations || []).length} proposals`}{" "}
            for your graph. Keep what&apos;s right, then commit — nothing changes until you do.
          </p> : null}
          <details className="context-details triage-source-details" open={reviewView !== "triage"}>
          <summary>Full account, audio, and source captures</summary>
          <AudioReviewConsole
            speechStatus={dictation.speechStatus}
            speechSupported={dictation.speechSupported}
            recordingSupported={dictation.recordingSupported}
            isRecording={dictation.isRecording}
            canEditDraft={canReviseDraft}
            revisionSupported={supportsAiRevision}
            spokenReview={workflow.spokenReview}
            reviseAudio={dictation.reviseAudio}
            reviseFeedback={dictation.reviseFeedback}
            setReviseFeedback={dictation.setReviseFeedback}
            reviseAttachments={dictation.reviseAttachments}
            reviseInFlight={Boolean(pendingCommands.revise)}
            onToggleSpeech={dictation.toggleSpeech}
            onStopSpeech={dictation.stopSpeech}
            onToggleRecording={dictation.toggleRecording}
            onClearReviseAudio={dictation.clearReviseAudio}
            onAttachmentChange={dictation.handleAttachmentChange}
            onRemoveAttachment={dictation.removeAttachment}
            onRevise={handleRevise}
          />
          {changeSet.error_metadata?.message ? (
            <p className="flash error">{changeSet.error_metadata.message}</p>
          ) : null}

          <SourceArtifactEvidence
            artifacts={sourceReview.sharedArtifacts}
            previews={sourcePreviews}
            shared
            sharedMessage={reviewAttachmentMessage}
          />
          {reviewAttachmentMessage && sourceReview.sharedArtifacts.length === 0 ? (
            <p className="source-artifact-warning" role="status">
              {reviewAttachmentMessage}
            </p>
          ) : null}
          <SourceNoteActions
            noteIds={
              (changeSet.source_note_ids || []).length > 0
                ? changeSet.source_note_ids
                : [changeSet.source_note_id].filter(Boolean)
            }
            canEditDraft={canEditDraft}
            pendingCommands={pendingCommands}
            onArchive={workflow.archiveSourceNote}
          />
          </details>

          <div className="review-view-switch">
            <span className="subtle">Review as</span>
            <div className="review-view-toggle" role="group" aria-label="Review view">
              {triageAvailable ? <button type="button" className={reviewView === "triage" ? "active" : ""} aria-pressed={reviewView === "triage"} onClick={() => setReviewView("triage")}>Triage</button> : null}
              <button
                type="button"
                className={reviewView === "narrative" ? "active" : ""}
                aria-pressed={reviewView === "narrative"}
                onClick={() => setReviewView("narrative")}
              >
                Narrative
              </button>
              <button
                type="button"
                className={reviewView === "proposals" ? "active" : ""}
                aria-pressed={reviewView === "proposals"}
                onClick={() => setReviewView("proposals")}
              >
                Proposals
              </button>
            </div>
          </div>

          {reviewView === "triage" ? (
            <TriageReview key={changeSetId} changeSet={changeSet} workflow={workflow}
              initialGroupId={initialTriageGroupId}
              sourceReview={sourceReview} sourcePreviews={sourcePreviews}
              onCarryover={(id) => navigate(`/app/batches/${id}`)}
              onShowProposals={() => setReviewView("proposals")} onPause={() => navigate(backPath)} />
          ) : reviewView === "narrative" ? (
            <NarrativeReview
              changeSet={changeSet}
              payloads={payloads}
              operationReviewNotes={operationReviewNotes}
              canEditDraft={canEditDraft}
              pendingCommands={pendingCommands}
              onUpdateOperationReviewNote={workflow.updateOperationReviewNote}
              onSaveOperation={workflow.saveOperation}
              onDeferOperation={workflow.deferOperation}
              onRejectOperation={workflow.rejectOperation}
            />
          ) : (
            <div className="review-report">
              {canEditDraft && operations.length > 0 ? (
                <p className="review-keys subtle" aria-label="Keyboard shortcuts">
                  Keyboard: <kbd>j</kbd> / <kbd>k</kbd> next and previous proposal ·{" "}
                  <kbd>a</kbd> accept · <kbd>r</kbd> reject (then <kbd>1</kbd>–<kbd>7</kbd> for
                  the reason) · <kbd>d</kbd> defer
                </p>
              ) : null}
              {operations.map((operation) => {
                const sourceMapping = sourceReview.byOperationId[operation.operation_id] || {
                  ambiguous: false,
                  artifacts: [],
                };
                return (
                  <OperationRow
                    key={operation.operation_id}
                    operation={operation}
                    changeSet={changeSet}
                    payloadText={payloads[operation.operation_id]}
                    reviewNote={operationReviewNotes[operation.operation_id]}
                    canEditDraft={canEditDraft}
                    pending={pendingCommands[`op:${operation.operation_id}`]}
                    focused={focusedOperationId === operation.operation_id}
                    onFocusRow={() => setFocusedOperationId(operation.operation_id)}
                    rowRef={(node) => {
                      rowRefs.current[operation.operation_id] = node;
                    }}
                    sourceArtifacts={sourceMapping.artifacts}
                    sourcePreviews={sourcePreviews}
                    usesSharedSourceEvidence={sourceMapping.ambiguous}
                    reasonPrompt={reasonPromptOperationId === operation.operation_id}
                    onPatchOperationPayload={workflow.patchOperationPayload}
                    onUpdatePayloadText={workflow.updatePayloadText}
                    onUpdateOperationReviewNote={workflow.updateOperationReviewNote}
                    onSaveOperation={workflow.saveOperation}
                    onDeferOperation={(target) =>
                      deferFocused(
                        target,
                        operations.findIndex(
                          (candidate) => candidate.operation_id === target.operation_id
                        )
                      )
                    }
                    onRequestReason={(target) => {
                      setFocusedOperationId(target.operation_id);
                      setReasonPromptOperationId(target.operation_id);
                    }}
                    onChooseReason={(target, reason) => rejectWithReason(target, reason)}
                    onCancelReason={() => setReasonPromptOperationId("")}
                  />
                );
              })}
            </div>
          )}

          {(changeSet.uncertain_fields || []).length > 0 ||
          (changeSet.clarification_requests || []).length > 0 ? (
            <div className="review-unsure">
              <div className="subtle">The model wasn&apos;t sure about</div>
              <ul className="compact-list">
                {(changeSet.clarification_requests || []).map((item) => (
                  <li key={item}>{item}</li>
                ))}
                {(changeSet.uncertain_fields || []).map((item) => (
                  <li key={item}>{item}</li>
                ))}
              </ul>
            </div>
          ) : null}
          <CaptureSetupTips changeSet={changeSet} navigate={navigate} />

          <div className="review-actions">
            <div className="review-tally">
              <span>
                <strong>
                  {acceptedCount} of {operations.length} kept
                </strong>
                <span className="subtle">
                  {" "}
                  · {counts.rejected} rejected · {counts.proposed} undecided
                </span>
              </span>
              {effectiveAllowBulkAccept && reviewView !== "triage" ? (
                <button
                  type="button"
                  className="btn-secondary"
                  disabled={
                    !canEditDraft ||
                    Boolean(pendingCommands.acceptAll) ||
                    Boolean(pendingCommands.undoAcceptAll)
                  }
                  onClick={workflow.acceptAll}
                >
                  Accept all
                </button>
              ) : null}
            </div>

            {effectiveAllowBulkAccept && canEditDraft && undoableOperationIds.length > 0 ? (
              <div className="inline" role="status">
                <span className="subtle">
                  {undoableOperationIds.length === 1
                    ? "1 proposal accepted as a batch."
                    : `${undoableOperationIds.length} proposals accepted as a batch.`}
                </span>
                <button
                  type="button"
                  className="btn-secondary"
                  disabled={
                    Boolean(pendingCommands.acceptAll) ||
                    Boolean(pendingCommands.undoAcceptAll)
                  }
                  onClick={workflow.undoAcceptAll}
                >
                  {reviewView === "triage" ? "Undo last kept decision" : "Undo accept all"}
                </button>
              </div>
            ) : null}

            {!(reviewView === "triage" && canCommitDraft && acceptedCount > 0) ? <div className="inline">
              <button
                type="button"
                className="btn-secondary"
                disabled={!canSubmitDraft || Boolean(pendingCommands.submit) || Boolean(pendingCommands.triage) || (reviewView === "triage" && acceptedCount === 0 && (changeSet.triage?.groups || []).some((group) => !group.resolved))}
                onClick={workflow.submitDraft}
              >
                {reviewView === "triage" ? (acceptedCount ? "Send kept decisions to owner" : "Finish without keeping graph changes") : "Submit for review"}
              </button>
            </div> : null}

            {reviewView === "triage" && canReviewDraft && acceptedCount === 0 ? <button
              type="button"
              className="btn-secondary"
              disabled={Boolean(pendingCommands.review) || Boolean(pendingCommands.triage)}
              onClick={() => workflow.reviewDraft("rejected")}
            >Close review without graph changes</button> : null}

            {reviewView !== "triage" || (canCommitDraft && acceptedCount > 0) ? <form className="form" onSubmit={workflow.commitDraft}>
              {canReviewDraft ? (
                <label>
                  Review note
                  <textarea value={reviewNote} onChange={(event) => setReviewNote(event.target.value)} />
                </label>
              ) : null}
              {canReviewDraft ? (
                <div className="inline">
                  <button
                    type="button"
                    className="btn-secondary"
                    disabled={Boolean(pendingCommands.review)}
                    onClick={() => workflow.reviewDraft("changes_requested")}
                  >
                    Request changes
                  </button>
                  <button
                    type="button"
                    className="btn-danger"
                    disabled={Boolean(pendingCommands.review)}
                    onClick={() => workflow.reviewDraft("rejected")}
                  >
                    Reject draft
                  </button>
                </div>
              ) : null}
              <details className="context-details" open={reviewView !== "triage"}>
              <summary>Optional review message</summary>
              <label>
                Commit message (optional)
                <input
                  value={commitMessage}
                  onChange={(event) => setCommitMessage(event.target.value)}
                  disabled={!canCommitDraft}
                  placeholder={suggestedCommitMessage}
                />
              </label>
              </details>
              <button
                className="btn-primary"
                disabled={!canCommitDraft || acceptedCount === 0 || Boolean(pendingCommands.commit) || Boolean(pendingCommands.triage)}
              >
                {reviewView === "triage" ? "Finish review and commit kept changes" : "Commit accepted changes"}
              </button>
            </form> : null}

            {changeSet.status === "committed" ? (
              <AfterCommitActions
                token={token}
                currentChangeSetId={changeSetId}
                navigate={navigate}
                backPath={backPath}
              />
            ) : null}
          </div>

          <ProvenanceLinkProposals
            projectId={changeSet.project_id}
            token={token}
            canWrite={workflow.canWriteProject}
            onDecide={workflow.decideProvenanceLink}
          />
          <ProvenanceDetails changeSet={changeSet} />
        </div>
      ) : null}

      <div className="inline detail-actions">
        <button type="button" className="btn-secondary" onClick={() => navigate(backPath)}>
          Back
        </button>
      </div>
    </article>
  );
}

export { GraphDraftDetailCard, spokenReviewScript };
