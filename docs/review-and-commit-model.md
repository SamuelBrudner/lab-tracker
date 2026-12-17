# Review and commit model: why the gates are asymmetric

Lab Tracker gates AI-proposed changes behind human review, but lets people
commit directly. That asymmetry is deliberate, and this note records it so it is
read as a design decision rather than an oversight.

## The decision

**People commit directly; only AI proposals are human-gated.** There is no
mandatory peer- or PI-approval step on human-authored records, and there is no
default separation-of-duties requirement. The human review energy is spent
entirely on machine output.

This follows the retained-v1 surface, which deliberately defers dataset review
policy, request, queue, and UI, and keeps direct commit "without an approval
gate." Second-person approval is a possible *optional governance* layer on top
of direct commit, not the default lifecycle. See
[retained-v1-surface.md](retained-v1-surface.md) (Deferred Workflows and the
Restoration Ledger).

## Who can do what

**Direct human writes.** Creating and committing a dataset, analysis, claim, or
visualization needs only project `contributor` rights. Nothing else reviews it.
The record's honesty comes from the enforced graph invariants — the Birth
Requirement, content-addressed commit hashes, evidence-backed `supported` claims
— not from a second person signing off.

A repeat commit with no changes returns the committed analysis. Sending
claims or visualizations with a repeat commit returns HTTP 422. Check the
existing records and add any new claims or visualizations separately.
Changing a prediction's text resets the date used to decide whether it
was made before the evidence arrived.

**AI graph-draft review.** An AI draft is proposed, never committed. The gate is
the person assigned to turn proposals into graph edges:

- The draft **review assignee** accepts, edits, or rejects each proposed
  operation, and may submit the draft for review. For note-scoped drafts this is
  the creator; for scheduled batches it is the staged-note author assigned by
  the batch run, while `created_by` remains the scheduler or triggering
  principal.
- Only a project **owner** commits, and commit requires at least one accepted
  operation and a non-empty message.
- The `review` action can only *reject* or *request changes* — there is no
  separate "approved" state. An owner expresses approval by committing.
- Commit is allowed from `ready` as well as `submitted`, so the
  submit -> review -> commit loop is available but not required.

A consequence worth stating plainly: a draft assigned to a *contributor* does
require an owner to commit it, so there is real separation there; a draft
assigned to a project owner may be committed by that same owner. That is intended
— the solo scientist reviewing and committing their own AI drafts is the primary
flow, not an edge case to be gated away.

Only interactive human sessions operate this gate at all: a delegated service
token or an automation principal may draft but can never accept or commit. See
the human-commit gate in `auth.py` / `project_authorization.py`.

The one exception is **delegated curation**
([delegated-curation.md](delegated-curation.md)): a project owner may grant,
at an interactive session and with an explicit acknowledgement, that the
drafting pass and `graph_curate`-scoped tokens apply a bounded class of
proposals on their own — links only under `organize`, every valid proposal
except a clarification request under `full`. The grant relaxes *who* may
accept and commit, never *how*: those principals may only accept, a commit
still needs owner authority and every proposal decided, and each accept is
recorded as `auto_accepted` against the person of record rather than as a
review that happened.

Capture-setup tips on a daily-review batch draft
([session-suggestions.md](session-suggestions.md#capture-setup-tips-in-the-daily-review))
sit outside this gate: they are advice for the person, not operations, so
nobody accepts or commits them, and they count for nothing in the
zero-accepted rule (a draft whose only content is tips still has no accepted
operation to commit, and a submit closes it as `rejected`).

## What is deliberately not enforced

- **A mandatory review step on human writes.** Deferred; would resurrect the
  retired dataset-review workflow.
- **Reviewer != committer separation of duties.** Not required by default; it
  would break the solo-scientist flow. If a lab wants it, it belongs behind a
  per-project opt-in (optional governance), added on top of direct commit rather
  than replacing it.

## How honesty is preserved without a peer gate

The graph stays "honest about its own curation" through provenance, not through
forced review:

- Each accepted AI operation records **how** it was accepted (`human_selected`
  vs `bulk_accepted`), so a rubber-stamped batch is never mistaken for
  per-operation scrutiny. See [curation-states.md](curation-states.md).
  Adding a comment keeps the original approval time and method. A later
  manual correction gets its own revision without the draft's commit date.
- Each draft reference must name a single record. **Accept all** and
  commit block conflicting sets of note links. If the note gained another
  link after review, check the current links before approving a replacement.
- Every applied entity carries an `origin` (`user` / `ai_suggested` /
  `user_revised`) plus the change set, provider, model, and prompt version, so
  AI contribution and human curation remain distinguishable in PROV-O export.
- Set-aside captures name a reason, so skipped review degrades visible coverage
  rather than silent trust.

### Negative-knowledge operations

The labels that record what did not work, or what was set aside, commit through
the same audited service paths a person would use, never through a shortcut:

- `merge_questions` commits through `QuestionService.refactor_question`: the
  source question becomes `superseded`, a `QuestionRefactor` audit row records
  the reason, and the replacement question is stamped with the draft's origin,
  change set, provider, model, and prompt version.
- `retire_note` commits through `NoteService.archive_note` with the reason
  limited to `superseded` or `reviewed_not_relevant`; the archive stamps record
  who retired the note and why.
- `abandon_question` is the normal question update with `status=abandoned` and
  a required `terminal_reason`, so no question is closed without a stated reason.
- `resolve_prediction` is the normal claim update with `status` set to
  `supported` or `rejected` (the validator refuses any other status, and
  `rejected` needs a `terminal_reason`); `ClaimService` still requires
  support links for `supported`, so an under-evidenced resolution fails at
  accept time rather than applying silently.

The boundary, in one line: **enforce structural invariants and record
provenance on every path; require a second person only for AI output, and only
optionally for humans.**
