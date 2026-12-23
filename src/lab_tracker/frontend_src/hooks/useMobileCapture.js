import * as React from "react";

import { apiListRequest, apiRequest, buildApiPath } from "../shared/api.js";
import {
  OFFLINE_QUEUED,
  buildCaptureMetadata,
  buildTargets,
  createOrQueueTextCapture,
  createTextCapture,
  newCaptureId,
  queueRawFileNoteOffline,
  uploadOrQueueRawFile,
} from "../shared/capture-upload.js";
import { droppedUploadsMessage, getUploadQueue } from "../shared/register-sw.js";
import { useCaptureSession } from "./useCaptureSession.js";
import { useAudioRecorder } from "./useAudioRecorder.js";
import { flashAfterRefresh } from "./flashAfterRefresh.js";
import { useLocalDraft } from "./useLocalDraft.js";
import { useProjectValue } from "./useProjectWorkspaceForms.js";
import { useProjectNoteData } from "./useProjectNoteData.js";
import {
  SHARE_INBOX_UPDATED_MESSAGE,
  createIndexedDbShareStorage,
  discardIncomingShares as discardParkedShares,
  expiredSharesMessage,
  listReviewableShares,
  migrateIncomingShares,
  shareInboxAvailable,
  shareTooLargeMessage,
  withShareImportLock,
} from "../shared/share-target-inbox.js";
import {
  captureHint,
  captureNotes,
  isAudioCapture,
  readRememberedCaptureContext,
  writeRememberedCaptureContext,
} from "../features/mobile-capture/capture-helpers.js";
import {
  CAPTURE_CHANNEL,
  sessionLabel,
  sessionTargets,
} from "../features/bench-capture/bench-helpers.js";
import {
  clearBookmarkletFragment,
  clipComposerText,
  clipMetadata,
  readBookmarkletClip,
} from "../features/bench-capture/bookmarklet.js";
import {
  SHARE_TRUST_KEY,
  grantShareTrust,
  readShareTrust,
  revokeShareTrust,
} from "../features/bench-capture/trusted-share.js";

const { useCallback, useEffect, useMemo, useRef, useState } = React;

// Stable default so a caller that passes no sessions does not re-run the
// context effect on every render.
const NO_SESSIONS = Object.freeze([]);

// The service worker's share-target redirect: `from-share` is the intake
// outcome and `share-expired` counts unreviewed shares it removed as expired.
function readShareTargetStatus() {
  try {
    const params = new URLSearchParams(window.location.search || "");
    return {
      expired: Number.parseInt(params.get("share-expired") || "0", 10) || 0,
      status: params.get("from-share") || "",
    };
  } catch {
    return { expired: 0, status: "" };
  }
}

function clearShareTargetStatus() {
  try {
    const url = new URL(window.location.href);
    if (!url.searchParams.has("from-share") && !url.searchParams.has("share-expired")) {
      return;
    }
    url.searchParams.delete("from-share");
    url.searchParams.delete("share-expired");
    window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
  } catch {
    // Query cleanup is cosmetic; the inbox migration still runs independently.
  }
}

function errorDetail(error) {
  return (error && error.message) || String(error) || "unknown error";
}

// Controller for the mobile capture surface: owns capture-composer state, the
// pending-review queue, and the upload/offline command workflow. The component
// consumes this and renders; the network/offline mechanics live in
// shared/capture-upload.js so the workflow is testable in isolation.
function useMobileCapture({
  token,
  ownerId = "",
  authEnabled = true,
  canWrite,
  selectedProjectId,
  questions,
  sessions = NO_SESSIONS,
  navigate,
  setBusy,
  setFlash,
  refreshProjectCounts,
  lockedCheckpointNoteId = "",
  launchSessionId = "",
  launchCaptureChannel = "",
  returnPath = "",
  now = Date.now,
}) {
  // Keep file objects in memory, scoped to this project just like the caption.
  const [captureMode, setCaptureMode] = useProjectValue(selectedProjectId, "text");
  const [attachmentMenuOpen, setAttachmentMenuOpen] = useState(false);
  const [photoFile, setPhotoFile] = useProjectValue(selectedProjectId, null);
  const [audioFile, setAudioFile] = useProjectValue(selectedProjectId, null);
  const [textNote, setTextNote] = useProjectValue(selectedProjectId, "");
  const [hint, setHint] = useProjectValue(selectedProjectId, "");
  const [voiceNoteType, setVoiceNoteType] = useProjectValue(selectedProjectId, "Observation");
  const [questionChoice, setQuestionId] = useProjectValue(selectedProjectId, null);
  const { sessionId, selectedSessionId, setSessionId, needsSession, rememberedSession } =
    useCaptureSession(selectedProjectId, sessions, launchSessionId, ownerId);
  const [datasetId, setDatasetId] = useProjectValue(selectedProjectId, "");
  const [analysisId, setAnalysisId] = useProjectValue(selectedProjectId, "");
  const [claimId, setClaimId] = useProjectValue(selectedProjectId, "");
  const pendingUploads = useRef(new Map());
  const [pendingDrafts, setPendingDrafts] = useState([]);
  const {
    error: noteError,
    loading: pendingNotesLoading,
    notes: pendingNotes,
    refreshRecentNotes,
    setNotes: setPendingNotes,
  } = useProjectNoteData({ token, selectedProjectId, limit: 10, captureSource: "mobile_capture" });
  const [pendingActionById, setPendingActionById] = useState({});
  const [pendingActionErrors, setPendingActionErrors] = useState({});
  const [analyses, setAnalyses] = useState([]);
  const [claims, setClaims] = useState([]);
  const [pendingError, setPendingError] = useState("");
  // A capture save spans several awaited requests; `uploading` disables the
  // composer actions, and the ref closes the window before React re-renders
  // (two taps delivered to the same render closure).
  const [uploading, setUploading] = useState(false);
  const uploadInFlightRef = useRef(false);
  // OS share-sheet items parked by the service worker. Anyone's web page can
  // POST to the share target, so they are only listed for review here and
  // imported when the user explicitly confirms (importIncomingShares).
  const shareStorage = useMemo(
    () => (shareInboxAvailable() ? createIndexedDbShareStorage() : null),
    []
  );
  const [incomingShares, setIncomingShares] = useState([]);
  const [sharesBusy, setSharesBusy] = useState(false);
  const shareActionInFlightRef = useRef(false);
  // Inbox reads can overlap (mount, visibility, worker message, post-action);
  // only the latest one may set the listed shares.
  const shareReadSeqRef = useRef(0);
  const mountedRef = useRef(false);
  // A trusted share window (see features/bench-capture/trusted-share.js): the
  // person opened it for one session, so shares arriving while it lasts are
  // imported into that session without the review step. `checkedAt` is the
  // clock the remaining time is shown against.
  const [shareTrustState, setShareTrustState] = useState({ checkedAt: 0, trust: null });
  // Shares already handed to an automatic import; a failed one is left for
  // manual review instead of being retried in a loop.
  const autoImportedShareIdsRef = useRef(new Set());
  const autoImportSharesRef = useRef(null);
  // Page details a desktop bookmarklet put in the URL fragment; they prefill
  // the composer and ride along as pointer metadata if the person saves.
  const [clip, setClip] = useProjectValue(selectedProjectId, null);
  const activeQuestions = useMemo(
    () => questions.filter((question) => question.status === "active"),
    [questions]
  );
  // The remembered choice is only a default. Clearing it or restoring
  // a draft takes priority even if the question list arrives later.
  const preferredQuestion = useMemo(
    () => readRememberedCaptureContext(selectedProjectId, ownerId).questionId,
    [selectedProjectId, ownerId]
  );
  const rememberedQuestion = questionChoice === null &&
    activeQuestions.some(question => question.question_id === preferredQuestion);
  const questionId = questionChoice ?? (rememberedQuestion ? preferredQuestion : "");
  const [contextConfirmed, setContextConfirmed] = useProjectValue(selectedProjectId, false);
  const contextCarriedOver = !contextConfirmed && (rememberedQuestion || rememberedSession);

  // Keep the typed capture text on the device until it is saved: a phone
  // backgrounding the browser mid-sentence, or a failed save, must not lose
  // the note. Recovery is offered, never applied (see useLocalDraft).
  const composerDraft = useLocalDraft({
    key: selectedProjectId ? `capture-composer:${selectedProjectId}` : "",
    value: photoFile || audioFile ? hint : textNote,
    // Every field that changes a text submission also starts a new revision.
    // Keep the original time and ID when restoring an unconfirmed revision.
    fields: textNote && !photoFile && !audioFile ? {
      questionId, sessionId: selectedSessionId, datasetId, analysisId, claimId,
      hint, clip, launchCaptureChannel, lockedCheckpointNoteId,
    } : null,
    baseline: "",
  });

  useEffect(() => {
    let canceled = false;
    setPendingDrafts([]);
    setAnalyses([]);
    setClaims([]);
    setPendingError("");
    if (!selectedProjectId) {
      return () => {
        canceled = true;
      };
    }
    Promise.all([
      apiListRequest(buildApiPath("/graph-drafts", { project_id: selectedProjectId, limit: 10 }), {
        token,
      }),
      apiListRequest(buildApiPath("/analyses", { project_id: selectedProjectId, limit: 50 }), {
        token,
      }),
      apiListRequest(buildApiPath("/claims", { project_id: selectedProjectId, limit: 50 }), {
        token,
      }),
    ])
      .then(([draftPage, analysisPage, claimPage]) => {
        if (canceled) {
          return;
        }
        setPendingDrafts(draftPage.data || []);
        setAnalyses(analysisPage.data || []);
        setClaims(claimPage.data || []);
      })
      .catch((err) => {
        if (!canceled) {
          setPendingError(err.message || "Unable to load pending captures.");
        }
      });
    return () => {
      canceled = true;
    };
  }, [selectedProjectId, token]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    const { expired, status } = readShareTargetStatus();
    if (!status && expired === 0) {
      return;
    }
    clearShareTargetStatus();
    const notices = [];
    if (status === "error") {
      notices.push("Shared capture could not be saved. Open Lab Tracker and try again.");
    } else if (status === "empty") {
      notices.push("Shared content was empty.");
    } else if (status === "rejected") {
      notices.push(
        "A share sent from another website was blocked. " +
          "Only your device's share sheet can send items to Lab Tracker."
      );
    } else if (status === "full") {
      notices.push(
        "The shared item was not saved: the share inbox is full. " +
          "Import or discard the shared items waiting for review, then share again."
      );
    } else if (status === "too-large") {
      notices.push(shareTooLargeMessage());
    }
    if (expired > 0) {
      notices.push(expiredSharesMessage(expired));
    }
    if (notices.length > 0) {
      setFlash("", notices.join(" "));
    }
  }, [setFlash]);

  useEffect(() => {
    // Opened by the "Save to Lab Tracker" bookmarklet: prefill, never save.
    if (!selectedProjectId) return;
    const found = readBookmarkletClip();
    if (!found) {
      return;
    }
    clearBookmarkletFragment();
    setClip(found);
    setTextNote(clipComposerText(found));
  }, [selectedProjectId, setClip, setTextNote]);

  const refreshShareTrust = useCallback(() => {
    setShareTrustState({
      checkedAt: now(),
      trust: readShareTrust({ ownerId, projectId: selectedProjectId, now: now() }),
    });
  }, [now, ownerId, selectedProjectId]);

  useEffect(() => {
    refreshShareTrust();
  }, [refreshShareTrust]);

  const shareTrust = shareTrustState.trust;
  useEffect(() => {
    // Count the window down on screen and close it when it expires.
    if (!shareTrust) {
      return undefined;
    }
    const timer = setInterval(refreshShareTrust, 30 * 1000);
    return () => clearInterval(timer);
  }, [refreshShareTrust, shareTrust]);

  useEffect(() => {
    // Another tab can open or stop the window (a `storage` event), and a phone
    // resumed from the background may be past its expiry.
    const handleStorage = (event) => {
      if (!event.key || event.key === SHARE_TRUST_KEY) {
        refreshShareTrust();
      }
    };
    const handleVisibilityChange = () => {
      if (document.visibilityState === "visible") {
        refreshShareTrust();
      }
    };
    window.addEventListener("storage", handleStorage);
    document.addEventListener("visibilitychange", handleVisibilityChange);
    return () => {
      window.removeEventListener("storage", handleStorage);
      document.removeEventListener("visibilitychange", handleVisibilityChange);
    };
  }, [refreshShareTrust]);

  // The window only applies while its session is one of this project's active
  // sessions: a closed session, or another project, gets nothing implicitly.
  const trustedSession = useMemo(
    () =>
      shareTrust
        ? sessions.find((session) => session.session_id === shareTrust.sessionId) || null
        : null,
    [sessions, shareTrust]
  );

  const reloadIncomingShares = useCallback(async () => {
    if (!shareStorage) {
      return;
    }
    const readSeq = shareReadSeqRef.current + 1;
    shareReadSeqRef.current = readSeq;
    // Expiry reads the hook's clock, the same one the trust window reads.
    const { expired, shares } = await listReviewableShares({
      storage: shareStorage,
      now: now(),
    });
    if (expired > 0 && mountedRef.current) {
      // The expired shares are gone whichever read removed them; say so.
      setFlash("", expiredSharesMessage(expired));
    }
    if (mountedRef.current && shareReadSeqRef.current === readSeq) {
      setIncomingShares(shares);
    }
  }, [now, setFlash, shareStorage]);

  const reportShareInboxReadFailure = useCallback(
    (error) => {
      // eslint-disable-next-line no-console
      console.error("Shared capture inbox could not be read:", error);
      if (mountedRef.current) {
        setFlash("", `Shared items could not be loaded for review: ${errorDetail(error)}.`);
      }
    },
    [setFlash]
  );

  useEffect(() => {
    // List (never import) whatever the OS share sheet handed off via the
    // service worker. IndexedDB-less environments have no inbox to read.
    reloadIncomingShares().catch(reportShareInboxReadFailure);
  }, [reloadIncomingShares, reportShareInboxReadFailure]);

  useEffect(() => {
    // The service worker can park a share while this page stays open (e.g. a
    // share sheet launched from another app): re-read the inbox when the
    // worker says so, and whenever the page becomes visible again.
    if (!shareStorage) {
      return undefined;
    }
    const refresh = () => {
      reloadIncomingShares().catch(reportShareInboxReadFailure);
    };
    const handleVisibilityChange = () => {
      if (document.visibilityState === "visible") {
        refresh();
      }
    };
    const handleWorkerMessage = (event) => {
      if (event.data?.type === SHARE_INBOX_UPDATED_MESSAGE) {
        refresh();
      }
    };
    const serviceWorker = typeof navigator === "undefined" ? undefined : navigator.serviceWorker;
    document.addEventListener("visibilitychange", handleVisibilityChange);
    serviceWorker?.addEventListener("message", handleWorkerMessage);
    return () => {
      document.removeEventListener("visibilitychange", handleVisibilityChange);
      serviceWorker?.removeEventListener("message", handleWorkerMessage);
    };
  }, [reloadIncomingShares, reportShareInboxReadFailure, shareStorage]);

  async function refreshImportedProject(projectId) {
    try {
      await Promise.all([refreshProjectCounts(projectId), refreshRecentNotes(projectId)]);
    } catch (error) {
      // eslint-disable-next-line no-console
      console.error("Project refresh after shared capture import failed:", error);
      if (mountedRef.current) {
        setFlash(
          "",
          "Shared captures were imported, but the project view could not be refreshed: " +
            `${errorDetail(error)}.`
        );
      }
    }
  }

  function drainImportedShares(queue) {
    return queue
      .drain({ token, ownerId, authEnabled })
      .then((drainResult) => {
        if (drainResult.dropped.length > 0 && mountedRef.current) {
          setFlash("", droppedUploadsMessage(drainResult.dropped));
        }
        return drainResult;
      })
      .catch((error) => {
        // The imported captures stay queued for the next online/boot
        // retry; make the failure visible rather than silently holding them.
        // eslint-disable-next-line no-console
        console.error("Shared capture upload failed:", error);
        if (mountedRef.current) {
          setFlash(
            "",
            `Shared captures were imported but could not be uploaded yet: ${errorDetail(error)}. ` +
              "They stay queued and will retry when you're back online."
          );
        }
      });
  }

  async function runShareAction(action) {
    shareActionInFlightRef.current = true;
    setSharesBusy(true);
    try {
      await action();
    } finally {
      shareActionInFlightRef.current = false;
      if (mountedRef.current) {
        setSharesBusy(false);
      }
      await reloadIncomingShares().catch(reportShareInboxReadFailure);
    }
  }

  // Imports exactly the shares currently shown for review into the selected
  // project. Only ever called from an explicit user action.
  async function importIncomingShares() {
    if (shareActionInFlightRef.current || !canWrite || incomingShares.length === 0) {
      return;
    }
    if (!selectedProjectId) {
      setFlash("", "Choose a project before importing shared items.");
      return;
    }
    await importShares(incomingShares.map((share) => share.id));
  }

  // Imports the listed shares into the selected project, with a trusted share
  // window's session target and capture_channel when `options` carry them.
  // Imports from every open capture page take turns (Web Locks), each share
  // carries its own idempotency key, and `stillAllowed` is asked again once
  // this page's turn comes, so a trust window stopped meanwhile imports nothing.
  async function importShares(
    shareIds,
    { targets = [], extraMetadata = {}, destination = "", stillAllowed = null } = {}
  ) {
    const queue = getUploadQueue();
    if (!queue || !shareStorage) {
      setFlash("", "Shared items cannot be imported: this browser has no offline upload storage.");
      return false;
    }
    const projectId = selectedProjectId;
    setFlash("", "");
    let imported = true;
    await runShareAction(async () => {
      let result;
      try {
        result = await withShareImportLock(async () => {
          if (stillAllowed && !stillAllowed()) {
            imported = false;
            return { migrated: 0, skipped: 0 };
          }
          return migrateIncomingShares({
            createTextNote: (capture) => createTextCapture({ ...capture, projectId, token }),
            extraMetadata,
            projectId,
            ownerId,
            shareIds,
            storage: shareStorage,
            targets,
            uploadQueue: queue,
          });
        });
      } catch (error) {
        // eslint-disable-next-line no-console
        console.error("Shared capture import failed:", error);
        if (mountedRef.current) {
          setFlash(
            "",
            `Shared captures could not be imported: ${errorDetail(error)}. ` +
              "Shares not yet imported stay in the share inbox for review."
          );
        }
        // The import can fail partway, after earlier shares were already
        // queued: upload those now instead of holding them until the next
        // online/boot drain.
        await drainImportedShares(queue);
        return;
      }
      if (result.migrated === 0) {
        return;
      }
      if (mountedRef.current) {
        const count =
          result.migrated === 1 ? "1 shared capture" : `${result.migrated} shared captures`;
        setFlash(destination ? `${count} saved into ${destination}.` : `${count} imported.`);
      }
      await drainImportedShares(queue);
      await refreshImportedProject(projectId);
    });
    return imported;
  }

  // The stored window, read now: another tab may have stopped it or it may
  // have expired since this page last looked.
  function currentTrustFor(sessionIdToMatch) {
    const current = readShareTrust({ ownerId, projectId: selectedProjectId, now: now() });
    return current && current.sessionId === sessionIdToMatch ? current : null;
  }

  async function autoImportTrustedShares() {
    if (
      !shareTrust ||
      !trustedSession ||
      !canWrite ||
      shareActionInFlightRef.current ||
      incomingShares.length === 0
    ) {
      return;
    }
    const fresh = incomingShares.filter(
      (share) => !autoImportedShareIdsRef.current.has(share.id)
    );
    if (fresh.length === 0) {
      return;
    }
    const sessionIdToMatch = trustedSession.session_id;
    if (!currentTrustFor(sessionIdToMatch)) {
      // Stopped elsewhere or expired: these shares wait for review.
      refreshShareTrust();
      return;
    }
    const freshIds = fresh.map((share) => share.id);
    freshIds.forEach((id) => autoImportedShareIdsRef.current.add(id));
    const imported = await importShares(freshIds, {
      destination: shareTrust.sessionLabel || sessionLabel(trustedSession),
      extraMetadata: { capture_channel: CAPTURE_CHANNEL.SHARE },
      stillAllowed: () => Boolean(currentTrustFor(sessionIdToMatch)),
      targets: sessionTargets(sessionIdToMatch),
    });
    if (!imported) {
      // The window closed while waiting for another page's import: leave
      // these for review, and for a later window if one is opened.
      freshIds.forEach((id) => autoImportedShareIdsRef.current.delete(id));
      if (mountedRef.current) {
        refreshShareTrust();
      }
    }
  }

  useEffect(() => {
    autoImportSharesRef.current = autoImportTrustedShares;
  });

  useEffect(() => {
    // While a trusted share window is open, shares go straight into its
    // session: no confirm step. Anything else waits for review as before.
    Promise.resolve(autoImportSharesRef.current?.()).catch((error) => {
      // eslint-disable-next-line no-console
      console.error("Trusted share import failed:", error);
    });
  }, [canWrite, incomingShares, trustedSession]);

  function trustShares(hours) {
    const session = sessions.find((item) => item.session_id === sessionId) || null;
    if (!canWrite || !selectedProjectId || !session) {
      return;
    }
    if (!ownerId) {
      setFlash("", "The signed-in account is not known yet; try trusting shares again in a moment.");
      return;
    }
    const label = sessionLabel(session);
    const trust = grantShareTrust({
      hours,
      now: now(),
      ownerId,
      projectId: selectedProjectId,
      sessionId: session.session_id,
      sessionLabel: label,
    });
    if (!trust) {
      setFlash(
        "",
        "This browser would not keep a trusted share window, so shared items still wait here for review."
      );
      return;
    }
    setShareTrustState({ checkedAt: now(), trust });
    setFlash(`Shares go straight into ${label} for the next ${hours} h.`);
  }

  function stopShareTrust() {
    revokeShareTrust();
    setShareTrustState({ checkedAt: now(), trust: null });
    setFlash("Trusted shares stopped. Shared items wait here for review again.");
  }

  async function discardIncomingShares() {
    if (shareActionInFlightRef.current || !shareStorage || incomingShares.length === 0) {
      return;
    }
    const shareIds = incomingShares.map((share) => share.id);
    await runShareAction(async () => {
      try {
        const { discarded } = await discardParkedShares({ shareIds, storage: shareStorage });
        if (mountedRef.current) {
          setFlash(
            discarded === 1 ? "1 shared item discarded." : `${discarded} shared items discarded.`
          );
        }
      } catch (error) {
        // eslint-disable-next-line no-console
        console.error("Shared capture discard failed:", error);
        if (mountedRef.current) {
          setFlash("", `Shared items could not be discarded: ${errorDetail(error)}.`);
        }
      }
    });
  }

  function currentTargets() {
    return buildTargets({
      questionId,
      sessionId,
      datasetId,
      analysisId,
      claimId,
      noteId: lockedCheckpointNoteId,
    });
  }

  function captureMetadata({ kind, bundleId = "", file = null, savedAt }) {
    // The checkpoint relationship is a retained note target, not client-authored
    // onboarding metadata. `member_onboarding_*` keys are server-reserved.
    const fromClip = kind === "text" && clip;
    const metadata = buildCaptureMetadata({
      captureMode,
      kind,
      bundleId,
      file,
      hint,
      voiceNoteType,
      now: Number.isFinite(savedAt) ? () => savedAt : Date.now,
      captureChannel: fromClip ? CAPTURE_CHANNEL.BOOKMARKLET : launchCaptureChannel,
    });
    return fromClip ? { ...metadata, ...clipMetadata(clip) } : metadata;
  }

  function clearUploadProgress() {
    pendingUploads.current.delete(selectedProjectId);
  }

  function chooseCaptureMode(mode) {
    setCaptureMode(mode);
    clearUploadProgress();
  }

  function needsPhoto() {
    return captureMode === "photo" || captureMode === "bundle";
  }

  function needsVoice() {
    return captureMode === "voice" || captureMode === "bundle";
  }

  function needsText() {
    return captureMode === "text";
  }

  function composerTextValue() {
    return photoFile || audioFile ? hint : textNote;
  }

  function setComposerText(value) {
    clearUploadProgress();
    if (photoFile || audioFile) {
      setHint(value);
      return;
    }
    if (captureMode !== "text") {
      setCaptureMode("text");
    }
    setTextNote(value);
  }

  function handleComposerTextChange(event) {
    setComposerText(event.target.value);
  }

  function restoreComposerText() {
    const value = composerDraft.restore();
    if (value !== null) {
      setComposerText(value);
      const fields = composerDraft.recoveredFields;
      if (!fields || photoFile || audioFile) return;
      // A deliberate restore takes precedence over a remembered default.
      setContextConfirmed(true);
      const field = name => typeof fields[name] === "string" ? fields[name] : "";
      setQuestionId(field("questionId"));
      setSessionId(field("sessionId"));
      setDatasetId(field("datasetId"));
      setAnalysisId(field("analysisId"));
      setClaimId(field("claimId"));
      setHint(field("hint"));
      const savedClip = fields.clip;
      if (savedClip && typeof savedClip.title === "string" && typeof savedClip.url === "string") {
        setClip(savedClip);
      } else {
        setClip(null);
      }
    }
  }

  // Files share one caption field. Keep both inputs visible when attaching
  // a file to a typed note that also has a short hint.
  function moveTextToCaption() {
    if (!textNote.trim()) return;
    const parts = [textNote.trim(), hint.trim()].filter(Boolean);
    setHint([...new Set(parts)].join("\n"));
    setTextNote("");
  }

  function handlePhotoFileChange(event) {
    const file = event.target.files?.[0] || null;
    event.target.value = "";
    clearUploadProgress();
    setPhotoFile(file);
    if (file) {
      moveTextToCaption();
      setCaptureMode(audioFile ? "bundle" : "photo");
      setAttachmentMenuOpen(false);
    }
  }

  function applyAudioFile(file) {
    clearUploadProgress();
    setAudioFile(file);
    if (file) {
      moveTextToCaption();
      setCaptureMode(photoFile ? "bundle" : "voice");
      setAttachmentMenuOpen(false);
    }
  }

  function handleAudioFileChange(event) {
    const file = event.target.files?.[0] || null;
    event.target.value = "";
    applyAudioFile(file);
  }

  // In-page voice notes: record with the browser microphone and treat the
  // result exactly like a picked audio file. Browsers without MediaRecorder
  // keep the OS-recorder file input instead.
  const recorder = useAudioRecorder({
    enabled: canWrite,
    recordingKey: selectedProjectId,
    filenameBase: "voice-note",
    onRecorded: (file) => applyAudioFile(file),
    setFlash,
  });

  function clearPhotoFile() {
    setPhotoFile(null);
    clearUploadProgress();
    if (audioFile) {
      setCaptureMode("voice");
      return;
    }
    if (hint.trim() && !textNote.trim()) {
      setTextNote(hint.trim());
      setHint("");
    }
    setCaptureMode("text");
  }

  function clearAudioFile() {
    setAudioFile(null);
    clearUploadProgress();
    if (photoFile) {
      setCaptureMode("photo");
      return;
    }
    if (hint.trim() && !textNote.trim()) {
      setTextNote(hint.trim());
      setHint("");
    }
    setCaptureMode("text");
  }

  function startTextCapture() {
    chooseCaptureMode("text");
    if (photoFile || audioFile) {
      setTextNote(hint);
      setHint("");
    }
    setPhotoFile(null);
    setAudioFile(null);
    setAttachmentMenuOpen(false);
  }

  function startBundleCapture() {
    chooseCaptureMode("bundle");
    setAttachmentMenuOpen(false);
  }

  function readyToCapture() {
    if (needsSession) {
      return false;
    }
    if (needsPhoto() && !photoFile) {
      return false;
    }
    if (needsVoice() && !audioFile) {
      return false;
    }
    if (needsText() && !textNote.trim()) {
      return false;
    }
    return true;
  }

  function readyToUpload() {
    if (!selectedProjectId) {
      return false;
    }
    return readyToCapture();
  }

  function setPendingAction(noteId, action) {
    setPendingActionById((current) => ({ ...current, [noteId]: action }));
    setPendingActionErrors((current) => ({ ...current, [noteId]: "" }));
  }

  function clearPendingAction(noteId) {
    setPendingActionById((current) => {
      const next = { ...current };
      delete next[noteId];
      return next;
    });
  }

  function replacePendingNote(updatedNote) {
    if (!updatedNote?.note_id) {
      return;
    }
    setPendingNotes((current) =>
      current.map((item) => (item.note_id === updatedNote.note_id ? updatedNote : item))
    );
  }

  async function transcribePendingNote(note) {
    if (!note || !canWrite || !isAudioCapture(note)) {
      return;
    }
    setPendingAction(note.note_id, "transcribing");
    setFlash("", "");
    try {
      const updated = await apiRequest(`/notes/${note.note_id}/transcript`, {
        body: captureHint(note) ? { prompt: captureHint(note) } : {},
        method: "POST",
        token,
      });
      replacePendingNote(updated);
      setFlash("Voice transcript ready.");
    } catch (err) {
      setPendingActionErrors((current) => ({
        ...current,
        [note.note_id]: err.message || "Failed to transcribe voice note.",
      }));
      setFlash("", err.message || "Failed to transcribe voice note.");
    } finally {
      clearPendingAction(note.note_id);
    }
  }

  // The server compares both metadata and content on replay. Keep each
  // unsent part, including its original timestamp and ID, until confirmed.
  function prepareUpload(draftId, savedAt) {
    const targets = currentTargets();
    const context = JSON.stringify([ownerId, selectedProjectId, targets, hint, voiceNoteType]);
    const pending = pendingUploads.current.get(selectedProjectId);
    if (pending?.context === context) return pending;
    const bundleId = captureMode === "bundle" ? newCaptureId() : "";
    const parts = [];
    function addPart(kind, file = null) {
      parts.push({
        clientCaptureId: kind === "text" && draftId ? draftId : newCaptureId(),
        projectId: selectedProjectId,
        ownerId,
        targets,
        metadata: captureMetadata({ kind, bundleId, file, savedAt: kind === "text" ? savedAt : null }),
        ...(file ? { fileToUpload: file } : { rawContent: textNote.trim() }),
      });
    }
    if (needsPhoto()) {
      addPart("image", photoFile);
    }
    if (needsVoice()) {
      addPart("voice", audioFile);
    }
    if (needsText()) {
      addPart("text");
    }
    const upload = { context, parts, queued: false };
    pendingUploads.current.set(selectedProjectId, upload);
    return upload;
  }

  async function uploadCapture(_event, draftId, savedAt) {
    if (uploadInFlightRef.current || !canWrite) {
      return;
    }
    if (!selectedProjectId) {
      setFlash("", "Choose a project before capture.");
      return;
    }
    if (!readyToUpload()) {
      setFlash("", "Choose the required capture input before upload.");
      return;
    }
    uploadInFlightRef.current = true;
    setUploading(true);
    setBusy(true);
    setFlash("", "");
    try {
      const upload = prepareUpload(draftId, savedAt);
      while (upload.parts.length) {
        const [part] = upload.parts;
        if (upload.queued) {
          // Keep the voice recording with an offline photo.
          if (!(await queueRawFileNoteOffline(part))) {
            throw new Error("The voice recording could not be queued.");
          }
        } else {
          const send = part.fileToUpload ? uploadOrQueueRawFile : createOrQueueTextCapture;
          upload.queued = (await send({ ...part, token })) === OFFLINE_QUEUED;
        }
        upload.parts.shift();
      }

      writeRememberedCaptureContext(selectedProjectId, ownerId, { questionId, sessionId });
      // Typing or choosing another attachment starts a new draft. A late
      // response must not erase that draft or navigate away from it.
      if (pendingUploads.current.get(selectedProjectId) === upload) {
        clearUploadProgress();
        setContextConfirmed(true);
        setClip(null);
        setPhotoFile(null);
        setAudioFile(null);
        setTextNote("");
        setHint("");
        setCaptureMode("text");
        if (returnPath) {
          navigate(returnPath);
        }
      }
      if (upload.queued) {
        setFlash("Capture queued — will upload when you're back online.");
      } else {
        await flashAfterRefresh({
          refresh: () => Promise.all([
            refreshProjectCounts(selectedProjectId),
            refreshRecentNotes(selectedProjectId),
          ]),
          setFlash,
          success: "Capture saved for review.",
        });
      }
      return true;
    } catch (err) {
      setFlash("", err.message || "Capture failed.");
    } finally {
      uploadInFlightRef.current = false;
      setUploading(false);
      setBusy(false);
    }
  }

  return {
    // capture-composer state
    captureMode,
    attachmentMenuOpen,
    setAttachmentMenuOpen,
    photoFile,
    audioFile,
    hint,
    setHint,
    voiceNoteType,
    setVoiceNoteType,
    // context-field selections
    questionId,
    setQuestionId,
    sessionId,
    setSessionId,
    needsSession,
    datasetId,
    setDatasetId,
    analysisId,
    setAnalysisId,
    claimId,
    setClaimId,
    activeQuestions,
    analyses,
    claims,
    contextCarriedOver,
    // OS share-sheet items awaiting explicit review
    incomingShares,
    sharesBusy,
    importIncomingShares,
    discardIncomingShares,
    // trusted share window (per device, per project + session, time-bounded)
    shareTrust: trustedSession ? shareTrust : null,
    shareTrustCheckedAt: shareTrustState.checkedAt,
    trustShares,
    stopShareTrust,
    // page details prefilled by the desktop bookmarklet
    clip,
    // pending-review queue
    pendingDrafts,
    pendingNotes: captureNotes(pendingNotes),
    pendingNotesLoading,
    pendingActionById,
    pendingActionErrors,
    pendingError: noteError || pendingError,
    // derived predicates
    uploading,
    composerTextValue,
    needsVoice,
    readyToCapture,
    // unsent text recovered from this device
    composerDraftSavedAt: composerDraft.recoveredAt,
    restoreComposerText,
    discardComposerDraft: composerDraft.discard,
    // in-page microphone recording
    recordingSupported: recorder.recordingSupported,
    isRecording: recorder.isRecording,
    toggleRecording: recorder.toggleRecording,
    // commands
    handleComposerTextChange,
    handlePhotoFileChange,
    handleAudioFileChange,
    clearPhotoFile,
    clearAudioFile,
    startTextCapture,
    startBundleCapture,
    uploadCapture: composerDraft.onSubmit(uploadCapture),
    transcribePendingNote,
    navigate,
  };
}

export { useMobileCapture };
