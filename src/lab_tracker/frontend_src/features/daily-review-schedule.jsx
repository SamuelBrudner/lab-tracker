import * as React from "react";

import { apiRequest } from "../shared/api.js";
import { formatDate } from "../shared/formatters.js";

const { useCallback, useEffect, useRef, useState } = React;

const BATCH_CADENCE_OPTIONS = [
  { label: "Daily", value: "1440" },
  { label: "Every 12 hours", value: "720" },
  { label: "Weekly", value: "10080" },
];

// Which notes a scheduled draft may send to the drafting provider. The
// values are the server's ExternalContextPolicy enum.
const DEFAULT_EXTERNAL_CONTEXT_POLICY = "own_notes_only";
const EXTERNAL_CONTEXT_POLICY_OPTIONS = [
  { label: "Only my notes", value: "own_notes_only" },
  { label: "All project notes, including colleagues'", value: "project_notes" },
];
const PROVIDER_CONSENT_TEXT =
  "I consent to send my staged captures and project context to the configured external AI provider.";

// The API accepts any cadence of at least an hour (settable via the API, CLI
// or MCP), so a stored cadence outside the presets is shown as its own option
// rather than letting the select display a preset it did not load.
function customCadenceLabel(minutesValue) {
  const minutes = Number(minutesValue);
  if (minutes % 1440 === 0) {
    const days = minutes / 1440;
    return `Every ${days} day${days === 1 ? "" : "s"} (custom)`;
  }
  if (minutes % 60 === 0) {
    const hours = minutes / 60;
    return `Every ${hours} hour${hours === 1 ? "" : "s"} (custom)`;
  }
  return `Every ${minutes} minutes (custom)`;
}

// Built from both the stored cadence and the current selection, so switching
// to a preset never removes the stored custom cadence from the choices.
function cadenceOptions(storedCadenceMinutes, cadenceMinutes) {
  const options = [...BATCH_CADENCE_OPTIONS];
  for (const value of [storedCadenceMinutes, cadenceMinutes]) {
    if (value && !options.some((option) => option.value === value)) {
      options.push({ label: customCadenceLabel(value), value });
    }
  }
  return options;
}

function detectedTimeZone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    return "UTC";
  }
}

// Send only edits made here. In particular a timing change must not undo a
// pause, opt-out or narrower sharing policy saved on another device.
function schedulePatch(settings, values) {
  const patch = {};
  for (const [key, value] of Object.entries(values)) {
    if (value !== settings[key]) patch[key] = value;
  }
  return patch;
}

function DailyReviewScheduleForm({
  token,
  projectId,
  canManage,
  setBusy,
  setFlash,
  onSaved = () => {},
  onRunNow = null,
}) {
  const [settings, setSettings] = useState(null);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [enabled, setEnabled] = useState(true);
  const [cadenceMinutes, setCadenceMinutes] = useState("1440");
  const [runAtLocalTime, setRunAtLocalTime] = useState("18:00");
  const [timezoneName, setTimezoneName] = useState(() => detectedTimeZone());
  const [emailNotificationsEnabled, setEmailNotificationsEnabled] =
    useState(false);
  const [notificationEmail, setNotificationEmail] = useState("");
  const [externalContextPolicy, setExternalContextPolicy] = useState(
    DEFAULT_EXTERNAL_CONTEXT_POLICY
  );
  // The acknowledgement is sent only when the person ticks the box on this
  // save; once the settings row records it, the box is no longer offered.
  const [providerConsent, setProviderConsent] = useState(false);
  // Each load bumps the generation; a response (or failure) from an older
  // load — e.g. for a previously selected project — is ignored so it can never
  // populate the form that "Save cadence" PATCHes into the current project.
  const loadGenerationRef = useRef(0);
  // The project the form currently belongs to (null once unmounted), so a save
  // response for a previously selected project is not shown under this one.
  const currentProjectIdRef = useRef(projectId);

  useEffect(() => {
    currentProjectIdRef.current = projectId;
    return () => {
      currentProjectIdRef.current = null;
    };
  }, [projectId]);

  function showSettings(nextSettings) {
    setSettings(nextSettings);
    setEnabled(Boolean(nextSettings.enabled));
    setCadenceMinutes(String(nextSettings.cadence_minutes || 1440));
    setRunAtLocalTime(nextSettings.run_at_local_time || "18:00");
    setTimezoneName(nextSettings.timezone_name || detectedTimeZone());
    const reviewEmailAvailable =
      nextSettings.review_email_available === true;
    setEmailNotificationsEnabled(
      reviewEmailAvailable &&
        Boolean(nextSettings.email_notifications_enabled)
    );
    setNotificationEmail(
      reviewEmailAvailable ? nextSettings.notification_email || "" : ""
    );
    setExternalContextPolicy(
      nextSettings.external_context_policy || DEFAULT_EXTERNAL_CONTEXT_POLICY
    );
    setProviderConsent(false);
  }

  const loadSettings = useCallback(async () => {
    const generation = ++loadGenerationRef.current;
    const isCurrent = () => generation === loadGenerationRef.current;
    // Until this project's settings load, the form must neither show nor be
    // able to save values loaded (or edited) for a previous project.
    setSettings(null);
    setSaving(false);
    setEnabled(true);
    setCadenceMinutes("1440");
    setRunAtLocalTime("18:00");
    setTimezoneName(detectedTimeZone());
    setEmailNotificationsEnabled(false);
    setNotificationEmail("");
    setExternalContextPolicy(DEFAULT_EXTERNAL_CONTEXT_POLICY);
    setProviderConsent(false);
    if (!projectId) {
      setLoading(false);
      return;
    }
    setLoading(true);
    try {
      const nextSettings = await apiRequest(
        `/projects/${projectId}/graph-draft-batch-settings`,
        { token }
      );
      if (!isCurrent()) {
        return;
      }
      showSettings(nextSettings);
    } catch (err) {
      if (!isCurrent()) {
        return;
      }
      setFlash("", err.message || "Failed to load daily review timing.");
    } finally {
      if (isCurrent()) {
        setLoading(false);
      }
    }
  }, [projectId, setFlash, token]);

  useEffect(() => {
    loadSettings();
    return () => {
      // Invalidate the in-flight load on project change or unmount.
      loadGenerationRef.current += 1;
    };
  }, [loadSettings]);

  async function saveSettings(event) {
    event.preventDefault();
    if (!projectId || !canManage || !settings || saving) {
      return;
    }
    const savedProjectId = projectId;
    const generation = loadGenerationRef.current;
    // The form moved to another project (or unmounted) while this save was in
    // flight: its result belongs to the project that was being edited, so it
    // must neither populate nor be reported as the current project's. The
    // messages avoid saying "previous" because an unmount is not a switch.
    const projectChanged = () => currentProjectIdRef.current !== savedProjectId;
    setSaving(true);
    setBusy(true);
    setFlash("", "");
    try {
      const body = schedulePatch(settings, {
        cadence_minutes: Number(cadenceMinutes),
        enabled,
        external_context_policy: externalContextPolicy,
        run_at_local_time: runAtLocalTime,
        timezone_name: timezoneName,
      });
      if (emailNotificationsEnabled !== Boolean(settings.email_notifications_enabled)) {
        body.email_notifications_enabled = emailNotificationsEnabled;
        body.notification_email = emailNotificationsEnabled ? notificationEmail.trim() : null;
      } else if (emailNotificationsEnabled && notificationEmail.trim() !== settings.notification_email) {
        body.notification_email = notificationEmail.trim();
      }
      if (providerConsent) body.external_provider_acknowledged = true;
      const nextSettings = await apiRequest(
        `/projects/${projectId}/graph-draft-batch-settings`,
        { method: "PATCH", token, body }
      );
      if (projectChanged()) {
        setFlash("Daily review schedule saved for the project you were editing.");
        return;
      }
      if (generation !== loadGenerationRef.current) return;
      showSettings(nextSettings);
      onSaved(nextSettings);
      setFlash("Daily review schedule updated.");
    } catch (err) {
      if (projectChanged()) {
        setFlash(
          "",
          `Failed to update daily review timing for the project you were editing: ${
            err.message || "unknown error"
          }`
        );
        return;
      }
      if (generation === loadGenerationRef.current) {
        setFlash("", err.message || "Failed to update daily review timing.");
      }
    } finally {
      if (generation === loadGenerationRef.current) setSaving(false);
      setBusy(false);
    }
  }

  const runNowDisabled = !canManage || !projectId || loading || saving;
  // Editing and saving are only possible once the current project's settings
  // have loaded, so a failed load can never PATCH values it did not return.
  const disabled = runNowDisabled || !settings;
  const reviewEmailAvailable = settings?.review_email_available === true;

  return (
    <form className="form" onSubmit={saveSettings}>
      <label className="inline toggle-row">
        <input
          type="checkbox"
          checked={enabled}
          disabled={disabled}
          onChange={(event) => setEnabled(event.target.checked)}
        />
        Enabled
      </label>
      <label>
        Cadence
        <select
          value={cadenceMinutes}
          disabled={disabled}
          onChange={(event) => setCadenceMinutes(event.target.value)}
        >
          {cadenceOptions(
            settings ? String(settings.cadence_minutes || 1440) : null,
            cadenceMinutes
          ).map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </label>
      <label>
        Local run time
        <input
          type="time"
          value={runAtLocalTime}
          disabled={disabled}
          onChange={(event) => setRunAtLocalTime(event.target.value)}
        />
      </label>
      <div className="inline">
        <button
          type="button"
          className="btn-secondary"
          aria-pressed={runAtLocalTime === "18:00"}
          disabled={disabled}
          onClick={() => setRunAtLocalTime("18:00")}
        >
          Evening (6:00 PM)
        </button>
        <button
          type="button"
          className="btn-secondary"
          aria-pressed={runAtLocalTime === "06:00"}
          disabled={disabled}
          onClick={() => setRunAtLocalTime("06:00")}
        >
          Morning (6:00 AM)
        </button>
      </div>
      <p className="subtle">
        This is when Lab Tracker drafts the review queue. You still decide what
        enters the research graph.
      </p>
      <label>
        Time zone
        <input
          value={timezoneName}
          disabled={disabled}
          onChange={(event) => setTimezoneName(event.target.value)}
          placeholder="America/New_York"
        />
      </label>
      {settings && !reviewEmailAvailable ? (
        <p className="warn">
          Email cues are unavailable because this host has not configured
          delivery. Saving this schedule cannot opt you into an undeliverable
          notification backlog.
        </p>
      ) : (
        <>
          <label className="inline toggle-row">
            <input
              type="checkbox"
              checked={emailNotificationsEnabled}
              disabled={disabled || !reviewEmailAvailable}
              onChange={(event) =>
                setEmailNotificationsEnabled(event.target.checked)
              }
            />
            Email me when a review is ready
          </label>
          <label>
            Notification email
            <input
              type="email"
              value={notificationEmail}
              disabled={
                disabled ||
                !reviewEmailAvailable ||
                !emailNotificationsEnabled
              }
              required={
                reviewEmailAvailable && emailNotificationsEnabled
              }
              autoComplete="email"
              onChange={(event) => setNotificationEmail(event.target.value)}
              placeholder="name@example.edu"
            />
          </label>
          <p className="subtle">
            The message is a generic, privacy-preserving cue. It does not
            include project names or research content.
          </p>
        </>
      )}
      <label>
        Context sent to the AI provider
        <select
          value={externalContextPolicy}
          disabled={disabled}
          onChange={(event) => setExternalContextPolicy(event.target.value)}
        >
          {EXTERNAL_CONTEXT_POLICY_OPTIONS.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </label>
      <p className="subtle">
        Your own staged captures always go to the provider when the review is
        drafted. &ldquo;All project notes&rdquo; also sends colleagues&apos; recent
        notes as context.
      </p>
      {settings && !settings.external_provider_acknowledged_at ? (
        <label className="inline toggle-row">
          <input
            type="checkbox"
            checked={providerConsent}
            disabled={disabled}
            onChange={(event) => setProviderConsent(event.target.checked)}
          />
          {PROVIDER_CONSENT_TEXT}
        </label>
      ) : null}
      {settings?.external_provider_acknowledged_at ? (
        <p className="subtle">
          Acknowledged {formatDate(settings.external_provider_acknowledged_at)}
        </p>
      ) : null}
      {settings?.next_run_at ? (
        <p className="subtle">Next run: {formatDate(settings.next_run_at)}</p>
      ) : null}
      <div className="inline">
        <button className="btn-primary" disabled={disabled}>
          {loading ? "Loading…" : "Save cadence"}
        </button>
        {onRunNow ? (
          <button
            type="button"
            className="btn-secondary"
            disabled={runNowDisabled}
            onClick={onRunNow}
          >
            Run now
          </button>
        ) : null}
      </div>
    </form>
  );
}

export { BATCH_CADENCE_OPTIONS, DailyReviewScheduleForm, detectedTimeZone };
