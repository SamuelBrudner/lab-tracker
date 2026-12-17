# Provenance export: reasoning that outlives the app

The durable artifact in a lab is the data file — a `.nwb` will still open in ten
years. A running Lab Tracker instance is far less durable. So the reasoning
*about* the data should be able to ride next to the data as a readable file,
independent of any server.

`lt export` writes the PROV-O/JSON-LD provenance of a project's committed
records to self-contained sidecar files. Each sidecar is plain JSON-LD: open it
in any text editor or JSON-LD tool with no Lab Tracker instance running.

## Usage

```bash
lt export --project <PROJECT_ID> --out ./lab-tracker-export
```

This writes one `*.prov.jsonld` file per committed dataset, analysis, and
supported claim into the output directory, plus a printed summary of counts and
files. The export reads every page of results, including projects with
more than 200 records of one kind.

### Co-locate sidecars next to the data

The server stores only *logical* file paths, not where your data physically
lives — the consumer machine knows that. Point `--data-root` at the directory
your dataset paths are relative to, and each dataset's sidecar is also written
next to the resolved data file:

```bash
lt export --project <PROJECT_ID> --data-root /data/rig2 --out ./lab-tracker-export
```

Given a dataset file logical path `raw/session001.nwb`, the reasoning lands at
`/data/rig2/raw/dataset-<id>.prov.jsonld`, beside the `.nwb` it explains.
Files from one dataset in the same folder share one sidecar. The summary
lists that path once.

### Window the analyses

For a progress-report-style slice, bound the analyses by commit time:

```bash
lt export --project <PROJECT_ID> --since 2025-07-01T00:00:00+00:00
```

`--since` is inclusive and `--until` is exclusive. Datasets and claims are
exported in full. The window applies to analyses. Repeating a commit does
not move an analysis to a later reporting period.

Server migration `0068_analysis_committed_at` records the first commit time.
For analyses already committed at upgrade, the server uses their last update
time as an estimate. Earlier versions did not record a separate commit time.

### Add the Ara artifacts

```bash
lt export --project <PROJECT_ID> --ara
```

`--ara` also writes `goal-<id>.ara.jsonld` for each goal and
`question-<id>.ara.jsonld` for each root question (a question with no
parent; a child question's story is told inside its root's subtree). Each
file is the full layered artifact that `GET /goals/{id}/ara-artifact` and
`GET /questions/{id}/ara-artifact` serve, with the `logic`, `src`, `trace`,
and `evidence` layers embedded, and the printed summary counts them as
`ara_goal` and `ara_question`.
The evidence includes notes addressed to the goal, sessions linked to
the goal and their notes. A question's subtree also includes sessions for
which it or a child is the primary question. Both exports include the
source session of each exported dataset and notes attached to that session.
A figure linked through a claim also brings in the analysis that made it and
that analysis's inputs.

## Identifier policy

Each node carries an `@id`. External citations normally use their source URI.
When several versions share a URI in one graph, each gets a stable UUID URN
so a reader can tell which version each record used.

Lab Tracker records use HTTP identifiers. A linked-data identifier is
a *name* your lab commits to, not the address a request happened to arrive on,
so it must not change when the serving host does.

By default, identifiers are rooted at whatever base URL served the request:
`http://127.0.0.1:8000/datasets/…` locally, your LAN IP over the LAN, and so
on. Two exports of the same project through different hosts would then name
the same records differently.

**Before your first archived export, set `LAB_TRACKER_BASE_URL`**
(see [configuration.md](configuration.md)) to the URL your lab commits to
long-term. From then on every provenance `@id` uses that root, byte-identical
regardless of which host, port, or proxy served the request. `lt export`
prints a note when the identifiers it writes are rooted at the URL it happened
to connect to, even when the export contains only Ara files.

## What's inside a sidecar

The documents are produced by the same builders that back the
`GET /datasets/{id}/provenance`, `GET /analyses/{id}/provenance`, and
`GET /claims/{id}/provenance` endpoints — PROV-O entities and activities in
JSON-LD, including content hashes, commit hashes, and the semantic edges back to
the questions each record answers.

The normative class, controlled-concept, and qualified-edge choices are fixed
by the [Lab Tracker public semantic profile](semantic-profile.md).

Alongside the record's own nodes, each sidecar carries the story around it,
so a reader with no running instance still sees the reasoning:

- the linked questions as `lab:ResearchQuestion` nodes with their text,
  status, and terminal reason (a dataset's `lab:QuestionLink` nodes point at
  them);
- the exploration nodes reachable from the record: the decisions, dead ends,
  and pivots that target it or cite it as evidence, plus every node chained
  to one of those through `wasDerivedFrom`, `alsoDependsOn`, or
  `invalidates`;
- the goals and `lab:GoalLink` nodes the record feeds;
- on every record that an accepted AI proposal produced, the curation
  properties `acceptanceMode` (classified in the `acceptanceMode` scheme),
  `acceptedBy` (a `prov:Person` in the same graph), `acceptedAt`,
  `proposalRationale`, `proposalConfidence`, and `reviewNote`. These describe
  how the person accepted the proposal, not the record itself: `confidence`
  stays the researcher's claim confidence and `rationale` the exploration
  node's reasoning.

Captured notes can also carry derivation edges between themselves. Every
batch execution runs deterministic detectors that *propose* `was_derived_from`
provenance links, each labelled with the rule that found it:

- `content_hash_match`: two captures share bytes (the earliest capture is the
  antecedent);
- `exact_id_match`: a capture's own metadata names one session, or a git
  commit that is the `code_version` of exactly one committed analysis;
- `worktree_tree_match`: a capture recorded the git tree of the working copy
  it ran in (`run_git_worktree_tree`, `capture_git_worktree_tree`,
  `hpc_git_worktree_tree`) and the earliest other note of the project records
  that same tree as its commit's own (`repo_git_tree`), so the capture was made
  from exactly that commit's code, even when it ran before the commit existed
  (see [run-capture.md](run-capture.md#code-identity-for-uncommitted-code)).

Proposed and rejected links never appear in an export. Only after a person
accepts a note-to-note link does the derived note's node carry
`wasDerivedFrom` pointing at the antecedent note's `@id`, whatever the basis.
A member's record export includes that link only when both notes are in scope.

Claim nodes in the claim, record-export, and Ara documents carry
`lab:effectiveStatus` (classified in the `claimEffectiveStatus` scheme) next
to the stored `status`: the read-time derivation from `supersedes`, `refutes`,
and `contradicts` relations and committed pivots. The pointers behind it are
the existing `lab:ClaimRelation` nodes (an incoming edge has
`claimRelationTarget` equal to the claim) and `lab:invalidates` on the pivot's
`lab:ExplorationNode`; `prov:wasInvalidatedBy` is deliberately not used. A
scoped export derives the status from the records it contains, so every
derived value is verifiable from the relation and pivot nodes in the same
document. The analysis document carries no pivots and therefore emits no
`effectiveStatus` of its own.

### Where proposed lineage comes from

Lineage links between captures are never guessed into the record: each daily
review run proposes them by rule as `PROPOSED` rows on `GET /provenance-links`,
and a person accepts or rejects each one. The `basis` says which rule:

| `basis` | Proposed when | Link |
| --- | --- | --- |
| `content_hash_match` | Two captured artifacts share a content hash | later capture `was_derived_from` the earliest |
| `exact_id_match` | A capture's metadata names one session or one committed analysis commit | note `was_derived_from` that session or analysis |
| `time_window_match` | A capture that names no session was made (by `format_acquired_at`, else its observed time) inside exactly one window among its project's sessions run by the capture's own author (either author unknown: any session), within the last 14 days | note `was_derived_from` that session |

Overlapping session windows are ambiguous and propose nothing; a pair declined
once is never re-proposed. Only accepted note-to-note links render as
`prov:wasDerivedFrom` in the sidecars. See
[session-suggestions.md](session-suggestions.md) for the time-window rule and
the capture clock it uses.

A daily-review **day log** (one timestamped note grouping a session's short
bench captures) is produced by a deterministic rule, not the drafting model.
When a reviewer accepts it, the committed note carries
`origin_provider=lab_tracker` and `origin_model=deterministic_day_log`, which
the export reports as its `aiProvider`/`aiModel` in place of the batch's model.

The identifiers dereference: `GET` on a dataset, analysis, or claim URI with
`Accept: application/ld+json` returns this same document, so a JSON-LD
consumer can follow any `@id` in a sidecar straight to the live record. When
clients request both JSON and JSON-LD, the higher `q` value wins. A weight of
zero excludes that choice when the other format is acceptable. The
plain-JSON envelope for those records carries the canonical URI as
`meta.iri`, bridging the two representations from the other side.

Member-onboarding checkpoints retain their epistemic boundary in exported
note nodes. The export carries the checkpoint role, its `as_of` time, the
declared `selective` historical coverage, canonical payload/source hashes when
present, the member's alignment mode and resolution time, and the first
separate forward-capture link and completion timestamps when reached. For AI
alignment it also links the checkpoint to the immutable graph-change-set audit
record that contains each operation, source reference, human acceptance mode,
acceptor, and decision time. It does not export arbitrary note metadata.
Together with the existing `prov:wasAttributedTo` edge, this keeps one member's
present-tense orientation from being misread as complete history or lab
consensus after it leaves the application.

## A worked example

A complete dataset sidecar is committed at
[`examples/dataset.prov.jsonld`](examples/dataset.prov.jsonld) — paste it into
the [JSON-LD Playground](https://json-ld.org/playground/) as-is. It is
generated from a fixed fixture through the same builder as the live endpoints,
and a test regenerates it on every run, so it can never drift from what the
code produces. Reading its `@graph` top to bottom:

- **The dataset** (`…/datasets/6fce1866-…`) is a `prov:Entity`: its
  `commitHash` fixes the manifest, `wasGeneratedBy` points at the commit
  activity, and `wasAttributedTo` names the person who committed it. Because
  this record was AI-proposed and human-accepted, `origin` is
  `ai_suggested` and `wasGeneratedBy` *also* lists the drafting change set.
- **The commit activity** (`…/provenance/commit`) `used` the two raw files,
  carries the manifest metadata (including the NWB block), links the
  research `note` and the acquisition `sourceSession`, and holds a
  `questionLink` per question the data addressed.
- **The drafting activity and its software agent** record which provider,
  model, and prompt version proposed the record — `wasAssociatedWith`
  connects them. The proposal is provenance; the person is the one who
  committed.
- **The question links** say what the data *meant*: the primary question was
  `supports`, the secondary `inconclusive`.
- **The file entities** each carry `filePath`, `checksum`, and
  `contentSize` — enough to re-identify the bytes they describe.
- **The people** are `prov:Person` agents; `actedOnBehalfOf` states the
  supervision active when the work happened, with its start date.

Every key in a document reads as plain JSON (no prefixes) and is declared in
one vocabulary registry (`src/lab_tracker/vocabulary.py`): keys map to
standard PROV-O, schema.org, and Dublin Core IRIs where those exist, and to
the `lab:` namespace for research-record concepts of our own (falsification
criteria, question links, curation origin). Every `lab:` IRI dereferences:
`GET /terms` on the instance serves the vocabulary as a human-readable page,
or as JSON-LD with `Accept: application/ld+json`.
