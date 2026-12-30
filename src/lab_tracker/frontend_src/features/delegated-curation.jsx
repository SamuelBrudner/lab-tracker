import * as React from "react";

import { apiRequest } from "../shared/api.js";
import { formatDate } from "../shared/formatters.js";

const { useCallback, useEffect, useRef, useState } = React;

// The project owner's grant: what the drafting pass and Curate graph
// (delegated) tokens may apply on their own. Values are the server's
// DelegatedCurationPolicy enum.
const DELEGATED_CURATION_OPTIONS = [
  {
    value: "off",
    label: "Off — a person reviews every proposal",
    detail: "Every AI proposal waits in the review queue until someone accepts and commits it.",
  },
  {
    value: "organize",
    label: "Organize only — link captures into the graph",
    detail:
      "AI may apply links from notes to questions, sessions, datasets, and analyses, and " +
      "from records to goals. New records, retirements, question closures, and claim " +
      "resolutions still wait for a person.",
  },
  {
    value: "full",
    label: "Everything — apply every valid proposal",
    detail:
      "AI may apply every proposal it drafts, including new records, retirements, " +
      "question closures, and claim resolutions. Clarification requests always wait " +
      "for a person.",
  },
];
const GRANT_CONSENT_TEXT =
  "I understand that AI will change this project's graph without anyone reviewing those changes, and that each one is recorded as auto-accepted under my grant.";

function optionFor(value) {
  return DELEGATED_CURATION_OPTIONS.find((option) => option.value === value) || null;
}

async function projectGrant(projectId, token, body) {
  const settings = await apiRequest(
    `/projects/${projectId}/graph-draft-batch-settings/project-default`,
    { token, expectedStatus: 200, ...(body ? { method: "PATCH", body } : {}) }
  );
  // A personal schedule always says "off", even when the project grants access.
  if (
    settings?.project_id !== projectId ||
    settings.user_id !== null ||
    !optionFor(settings.delegated_curation) ||
    (body && settings.delegated_curation !== body.delegated_curation)
  ) {
    throw new Error("Could not verify the project grant.");
  }
  return settings;
}

function DelegatedCurationForm({ token, projectId, setBusy, setFlash }) {
  const [settings, setSettings] = useState(null);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const [policy, setPolicy] = useState("off");
  const [consent, setConsent] = useState(false);
  // Ignore both read and write replies once the account or project changes.
  const generationRef = useRef(0);

  const loadSettings = useCallback(async () => {
    const request = ++generationRef.current;
    setSettings(null);
    setError("");
    setSaving(false);
    setConsent(false);
    if (!projectId) return;
    try {
      const next = await projectGrant(projectId, token);
      if (request !== generationRef.current) return;
      setSettings(next);
      setPolicy(next.delegated_curation);
    } catch {
      if (request === generationRef.current) {
        setError("Could not load delegated curation. The current grant is unknown.");
      }
    }
  }, [projectId, token]);

  useEffect(() => {
    loadSettings();
    return () => {
      generationRef.current += 1;
    };
  }, [loadSettings]);

  const stored = settings?.delegated_curation;
  const needsConsent = policy !== stored && policy !== "off";
  const canSave = settings && !saving && policy !== stored && (!needsConsent || consent);

  async function save(event) {
    event.preventDefault();
    if (!canSave) return;
    const request = generationRef.current;
    setSaving(true);
    setBusy(true);
    setFlash("", "");
    try {
      const next = await projectGrant(projectId, token, {
        delegated_curation: policy,
        ...(needsConsent ? { delegated_curation_acknowledged: true } : {}),
      });
      if (request !== generationRef.current) return;
      setSettings(next);
      setConsent(false);
      setFlash(
        next.delegated_curation === "off"
          ? "Delegated curation is off; every proposal waits for a person again."
          : `Delegated curation set to "${next.delegated_curation}".`
      );
    } catch {
      if (request === generationRef.current) {
        setSettings(null);
        setError("Could not confirm the delegated curation change. Reload to check the current grant.");
      }
    } finally {
      if (request === generationRef.current) setSaving(false);
      setBusy(false);
    }
  }

  if (!projectId) return null;
  if (error) {
    return (
      <div role="alert">
        <p className="flash error">{error}</p>
        <button type="button" className="btn-secondary" onClick={loadSettings}>
          Reload delegated curation
        </button>
      </div>
    );
  }
  if (!settings) return <p className="subtle">Loading delegated curation…</p>;

  const selected = optionFor(policy);

  return (
    <form className="form" onSubmit={save} aria-label="Delegated curation settings">
      <label>
        Delegated curation
        <select
          value={policy}
          disabled={saving}
          onChange={(event) => {
            setPolicy(event.target.value);
            setConsent(false);
          }}
        >
          {DELEGATED_CURATION_OPTIONS.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </label>
      {selected ? <p className="subtle">{selected.detail}</p> : null}
      <p className="subtle">
        Applies to the daily review, to drafts requested from a capture, and to agents
        connected with a Curate graph (delegated) token. Editing, rejecting, and deferring
        proposals stay yours.
      </p>
      {needsConsent ? (
        <label className="inline toggle-row">
          <input
            type="checkbox"
            checked={consent}
            disabled={saving}
            onChange={(event) => setConsent(event.target.checked)}
          />
          {GRANT_CONSENT_TEXT}
        </label>
      ) : null}
      {settings.delegated_curation_granted_at ? (
        <p className="subtle">
          Granted {formatDate(settings.delegated_curation_granted_at)} ({stored})
        </p>
      ) : null}
      <div className="inline">
        <button className="btn-primary" disabled={!canSave}>
          {saving ? "Saving…" : "Save delegated curation"}
        </button>
      </div>
    </form>
  );
}

export { DELEGATED_CURATION_OPTIONS, DelegatedCurationForm };
