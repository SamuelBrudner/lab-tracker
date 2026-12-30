"""Mutating MCP tool functions and registration."""

from __future__ import annotations

from typing import Any

import httpx
from mcp.types import ToolAnnotations

from lab_tracker.mcp_api_client import (
    QUESTION_STATUS_TEXT,
    QUESTION_STATUS_VALUES,
    UNAVAILABLE_CODE,
    JsonObject,
    LabTrackerAPIError,
    LabTrackerAPIUnavailableError,
    LabTrackerAPIValidationError,
    NoteMetadataScalar,
    client_from_env,
    lab_tracker_api_error,
    lab_tracker_unavailable,
)
from lab_tracker.mcp_evidence_bundle import record_evidence_bundle
from lab_tracker.mcp_tools.hints import next_action, with_next_action
from lab_tracker_client.connection_diagnostics import connection_error_metadata


def _write_tool(
    tool_name: str,
    call: Any,
    *,
    hint: JsonObject | None = None,
) -> JsonObject:
    client = None
    try:
        client = client_from_env()
        payload = call(client)
        return with_next_action(payload, hint) if hint is not None else payload
    except (LabTrackerAPIUnavailableError, httpx.HTTPError) as exc:
        return lab_tracker_unavailable(tool_name, detail=str(exc), **connection_error_metadata(exc))
    except LabTrackerAPIError as exc:
        return lab_tracker_api_error(tool_name, exc)
    finally:
        if client is not None:
            client.close()


def _tool_title(tool: Any) -> str:
    name = str(getattr(tool, "__name__", "lab_tracker_tool"))
    return "Lab Tracker " + name.removeprefix("lab_tracker_").replace("_", " ").title()


def _write_tool_annotations(tool: Any) -> ToolAnnotations:
    name = str(getattr(tool, "__name__", ""))
    return ToolAnnotations(
        title=_tool_title(tool),
        readOnlyHint=False,
        destructiveHint=name
        in {
            "lab_tracker_refactor_question",
            "lab_tracker_update_goal",
            "lab_tracker_commit_graph_draft",
        },
        openWorldHint=True,
    )


def lab_tracker_create_project(
    name: str,
    description: str | None = None,
    status: str | None = None,
) -> JsonObject:
    """Create a project only when the user explicitly asks for a new scope."""
    return _write_tool(
        "lab_tracker_create_project",
        lambda client: client.create_project(
            name=name,
            description=description,
            status=status,
        ),
        hint=next_action(
            "lab_tracker_list_goals",
            "Select or (if the user asks) create the goal/output this project should advance.",
        ),
    )


def lab_tracker_create_question(
    project_id: str,
    text: str,
    question_type: str = "other",
    hypothesis: str | None = None,
    status: str | None = None,
    parent_question_ids: list[str] | None = None,
    origin: str | None = None,
) -> JsonObject:
    """Create a question after project/goal scope is known.

    Only when the user asks. This commits a canonical record immediately; the default
    staged status is a lifecycle state, not a review gate. Pass origin="ai_executed"
    when you authored the text.
    """
    return _write_tool(
        "lab_tracker_create_question",
        lambda client: client.create_question(
            project_id=project_id,
            text=text,
            question_type=question_type,
            hypothesis=hypothesis,
            status=status,
            parent_question_ids=parent_question_ids,
            origin=origin,
        ),
        hint=next_action(
            "lab_tracker_link_node_to_goal",
            "Link important questions to the goal they advance.",
        ),
    )


def lab_tracker_refactor_question(
    question_id: str,
    replacement_text: str,
    replacement_question_type: str = "other",
    replacement_status: str = "staged",
    reason: str = "",
    replacement_hypothesis: str | None = None,
    replacement_parent_question_ids: list[str] | None = None,
    child_question_ids_to_reparent: list[str] | None = None,
    note_ids_to_retarget: list[str] | None = None,
) -> JsonObject:
    """Supersede a question with a replacement and optional child/note moves.

    Destructive: this supersedes a canonical question and re-points its children/notes.
    Only call it when the user explicitly asks; confirm before superseding.
    """
    return _write_tool(
        "lab_tracker_refactor_question",
        lambda client: _refactor_question(
            client,
            question_id=question_id,
            replacement_text=replacement_text,
            replacement_question_type=replacement_question_type,
            replacement_status=replacement_status,
            reason=reason,
            replacement_hypothesis=replacement_hypothesis,
            replacement_parent_question_ids=replacement_parent_question_ids,
            child_question_ids_to_reparent=child_question_ids_to_reparent,
            note_ids_to_retarget=note_ids_to_retarget,
        ),
        hint=next_action(
            "lab_tracker_get_decision_context",
            "Reload context for the replacement question before follow-up writes.",
        ),
    )


def _refactor_question(
    client: Any,
    *,
    question_id: str,
    replacement_text: str,
    replacement_question_type: str,
    replacement_status: str,
    reason: str,
    replacement_hypothesis: str | None,
    replacement_parent_question_ids: list[str] | None,
    child_question_ids_to_reparent: list[str] | None,
    note_ids_to_retarget: list[str] | None,
) -> JsonObject:
    if replacement_status not in QUESTION_STATUS_VALUES:
        raise LabTrackerAPIError(
            f"Invalid replacement status {replacement_status!r}. "
            f"Allowed statuses: {QUESTION_STATUS_TEXT}.",
        )
    return client.refactor_question(
        question_id=question_id,
        replacement_text=replacement_text,
        replacement_question_type=replacement_question_type,
        replacement_status=replacement_status,
        replacement_hypothesis=replacement_hypothesis,
        replacement_parent_question_ids=replacement_parent_question_ids,
        reason=reason,
        child_question_ids_to_reparent=child_question_ids_to_reparent,
        note_ids_to_retarget=note_ids_to_retarget,
    )


def lab_tracker_create_note(
    project_id: str,
    raw_content: str,
    transcribed_text: str | None = None,
    targets: list[dict[str, str]] | None = None,
    metadata: dict[str, NoteMetadataScalar] | None = None,
    status: str | None = None,
    origin: str | None = None,
) -> JsonObject:
    """Create a text note when the user asks to record source context.

    The note is created staged (status defaults to staged) and feeds the human review
    queue; status="committed" bypasses that queue and is refused for
    stage_evidence-scoped tokens. Pass origin="ai_executed" when you authored the
    content.
    """
    return _write_tool(
        "lab_tracker_create_note",
        lambda client: client.create_note(
            project_id=project_id,
            raw_content=raw_content,
            transcribed_text=transcribed_text,
            targets=targets,
            metadata=metadata,
            status=status,
            origin=origin,
        ),
        hint=next_action(
            "lab_tracker_create_question",
            "If the note raises a durable research question, create or link it next.",
        ),
    )


def lab_tracker_create_dataset(
    project_id: str,
    primary_question_id: str,
    secondary_question_ids: list[str] | None = None,
    commit_manifest: JsonObject | None = None,
    commit_hash: str | None = None,
    status: str | None = "staged",
    origin: str | None = None,
) -> JsonObject:
    """Create a dataset before analyses, claims, and visualizations.

    Only when the user asks. This commits a canonical record immediately; the staged
    status is a lifecycle state, not a review gate that a human still has to accept.
    Pass origin="ai_executed" when you authored the record.
    """
    return _write_tool(
        "lab_tracker_create_dataset",
        lambda client: client.create_dataset(
            project_id=project_id,
            primary_question_id=primary_question_id,
            secondary_question_ids=secondary_question_ids,
            commit_manifest=commit_manifest,
            commit_hash=commit_hash,
            status=status,
            origin=origin,
        ),
        hint=next_action(
            "lab_tracker_create_analysis",
            "Record the analysis that uses this dataset before creating claims.",
        ),
    )


def lab_tracker_create_analysis(
    project_id: str,
    dataset_ids: list[str],
    method_hash: str,
    code_version: str,
    environment_hash: str | None = None,
    status: str | None = "staged",
    origin: str | None = None,
) -> JsonObject:
    """Create an analysis after datasets and before claims or figures.

    Only when the user asks. This commits a canonical record immediately; the staged
    status is a lifecycle state, not a review gate. Pass origin="ai_executed" when
    you authored the record.
    """
    return _write_tool(
        "lab_tracker_create_analysis",
        lambda client: client.create_analysis(
            project_id=project_id,
            dataset_ids=dataset_ids,
            method_hash=method_hash,
            code_version=code_version,
            environment_hash=environment_hash,
            status=status,
            origin=origin,
        ),
        hint=next_action(
            "lab_tracker_create_claim",
            "Summarize what this analysis supports or refutes as a claim.",
        ),
    )


def lab_tracker_create_claim(
    project_id: str,
    statement: str,
    confidence: float,
    status: str | None = "proposed",
    falsification_criteria: str | None = None,
    verification_plan: str | None = None,
    refuting_outcome: str | None = None,
    supported_by_dataset_ids: list[str] | None = None,
    supported_by_analysis_ids: list[str] | None = None,
    answers_question_ids: list[str] | None = None,
    external_citations: list[JsonObject] | None = None,
    origin: str | None = None,
) -> JsonObject:
    """Create a claim after linking supporting datasets or analyses.

    Only when the user asks. This commits a canonical record immediately; the proposed
    status is a lifecycle state, not a review gate. Pass origin="ai_executed" when
    you authored the statement.
    """
    return _write_tool(
        "lab_tracker_create_claim",
        lambda client: client.create_claim(
            project_id=project_id,
            statement=statement,
            confidence=confidence,
            status=status,
            falsification_criteria=falsification_criteria,
            verification_plan=verification_plan,
            refuting_outcome=refuting_outcome,
            supported_by_dataset_ids=supported_by_dataset_ids,
            supported_by_analysis_ids=supported_by_analysis_ids,
            answers_question_ids=answers_question_ids,
            external_citations=external_citations,
            origin=origin,
        ),
        hint=next_action(
            "lab_tracker_create_visualization",
            "If a figure communicates this claim, register or upload it next.",
        ),
    )


def lab_tracker_create_claim_edge(
    claim_id: str,
    target_claim_id: str,
    relation: str,
) -> JsonObject:
    """Create a typed claim-to-claim logic edge such as refutes or extends.

    Create only when the user states the relationship; refutes/contradicts in particular
    is a durable, strong epistemic claim in the graph.
    """
    return _write_tool(
        "lab_tracker_create_claim_edge",
        lambda client: client.create_claim_edge(
            claim_id=claim_id,
            target_claim_id=target_claim_id,
            relation=relation,
        ),
    )


def lab_tracker_create_visualization(
    analysis_id: str,
    viz_type: str,
    file_path: str,
    caption: str | None = None,
    related_claim_ids: list[str] | None = None,
    origin: str | None = None,
) -> JsonObject:
    """Register a visualization after its analysis and related claims exist.

    Only when the user asks; this commits a canonical record immediately. Pass
    origin="ai_executed" when you authored the record.
    """
    return _write_tool(
        "lab_tracker_create_visualization",
        lambda client: client.create_visualization(
            analysis_id=analysis_id,
            viz_type=viz_type,
            file_path=file_path,
            caption=caption,
            related_claim_ids=related_claim_ids,
            origin=origin,
        ),
        hint=next_action(
            "lab_tracker_upload_visualization_file",
            "Upload the local figure asset if file_path is not already managed storage.",
        ),
    )


def lab_tracker_create_goal(
    project_id: str,
    goal_type: str,
    title: str,
    summary: str | None = None,
    status: str | None = "planned",
    target_date: str | None = None,
    external_ref: str | None = None,
    attributes: JsonObject | None = None,
    origin: str | None = None,
) -> JsonObject:
    """Create a goal/output before linking questions, datasets, or claims.

    Only when the user asks; this commits a canonical record immediately. Pass
    origin="ai_executed" when you authored the record.
    """
    return _write_tool(
        "lab_tracker_create_goal",
        lambda client: client.create_goal(
            project_id=project_id,
            goal_type=goal_type,
            title=title,
            summary=summary,
            status=status,
            target_date=target_date,
            external_ref=external_ref,
            attributes=attributes,
            origin=origin,
        ),
        hint=next_action(
            "lab_tracker_link_node_to_goal",
            "Link existing questions or evidence nodes that advance this goal.",
        ),
    )


def lab_tracker_update_goal(
    goal_id: str,
    goal_type: str | None = None,
    title: str | None = None,
    summary: str | None = None,
    status: str | None = None,
    target_date: str | None = None,
    external_ref: str | None = None,
    attributes: JsonObject | None = None,
    clear_target_date: bool = False,
    clear_external_ref: bool = False,
) -> JsonObject:
    """Update a Lab Tracker goal/output.

    Destructive: overwrites the canonical goal's fields in place. Only call it when the
    user explicitly asks; confirm before overwriting. Set a clear flag to remove the
    corresponding nullable value; omitted values are left unchanged.
    """
    return _write_tool(
        "lab_tracker_update_goal",
        lambda client: client.update_goal(
            goal_id=goal_id,
            goal_type=goal_type,
            title=title,
            summary=summary,
            status=status,
            target_date=target_date,
            external_ref=external_ref,
            attributes=attributes,
            clear_target_date=clear_target_date,
            clear_external_ref=clear_external_ref,
        ),
        hint=next_action(
            "lab_tracker_next_questions",
            "After changing goal state, re-rank open questions on active goals.",
        ),
    )


def lab_tracker_link_node_to_goal(
    goal_id: str,
    entity_type: str,
    entity_id: str,
    relation: str,
    link_status: str | None = None,
    slot: str | None = None,
) -> JsonObject:
    """Tag an existing graph node in relation to a goal/output.

    Omit link_status to keep any prior decision. New links start as candidates.
    """
    return _write_tool(
        "lab_tracker_link_node_to_goal",
        lambda client: client.link_node_to_goal(
            goal_id=goal_id,
            entity_type=entity_type,
            entity_id=entity_id,
            relation=relation,
            link_status=link_status,
            slot=slot,
        ),
        hint=next_action(
            "lab_tracker_next_questions",
            "Use goal links to rank the next open questions.",
        ),
    )


def lab_tracker_upload_visualization_file(
    viz_id: str,
    file_path: str,
    content_type: str | None = None,
) -> JsonObject:
    """Upload a local file into managed storage for a visualization node."""
    return _write_tool(
        "lab_tracker_upload_visualization_file",
        lambda client: client.upload_visualization_file(
            viz_id=viz_id,
            file_path=file_path,
            content_type=content_type,
        ),
        hint=next_action(
            "lab_tracker_get_decision_context",
            "Reload context before using this visualization in writing or slides.",
        ),
    )


def lab_tracker_request_graph_draft(
    note_id: str,
    mode: str = "graph_context",
    user_hint: str | None = None,
) -> JsonObject:
    """Ask the server-side model to propose graph changes from a staged note.

    Creates a change set for a person to review in the Daily Review queue; the agent
    can neither accept nor commit it. mode is graph_context (default) or image_only;
    user_hint steers the draft. Only when the user asks.
    """
    return _write_tool(
        "lab_tracker_request_graph_draft",
        lambda client: client.request_graph_draft(
            note_id=note_id,
            mode=mode,
            user_hint=user_hint,
        ),
        hint=next_action(
            "lab_tracker_list_my_drafts",
            "The proposal lands in the human review queue; list it, never accept or commit it.",
        ),
    )


def lab_tracker_run_graph_draft_batch(
    project_id: str,
    user_hint: str | None = None,
) -> JsonObject:
    """Draft the project's staged notes now, as the daily review would.

    POST /batches/run-now: the server-side model proposes graph changes for the
    staged notes not yet drafted, assigned to the token's user for review. Needs an
    all-scope or graph_curate token with contributor access. The returned run is
    `ready` with a change_set_id when the host drafted synchronously, or `pending`
    when the host queues drafting for its background worker; then poll
    lab_tracker_list_my_drafts until the draft appears. Where the project owner has
    delegated curation, the server applies the admitted proposals when the run
    executes, so the draft may already be committed. Only when the user asks.
    """
    return _write_tool(
        "lab_tracker_run_graph_draft_batch",
        lambda client: client.run_graph_draft_batch(project_id=project_id, user_hint=user_hint),
        hint=next_action(
            "lab_tracker_list_my_drafts",
            "A ready run names its change_set_id; a pending run drafts in the "
            "background, so list the queue until the draft appears, then read it with "
            "lab_tracker_get_graph_draft before acting.",
        ),
    )


def lab_tracker_accept_graph_draft_operations(
    change_set_id: str,
    operation_ids: list[str] | None = None,
) -> JsonObject:
    """Accept a draft's proposals under the project owner's delegated-curation grant.

    Without operation_ids, POST /graph-drafts/{id}/accept-all accepts every valid
    proposal the grant admits and leaves the rest proposed for a person. With
    operation_ids, each is accepted in turn (PATCH status=accepted) and the result
    reports `accepted` (persisted, even if a later id is refused) and `refused` (the
    id with the server's reason) side by side, plus the draft after the last accept;
    an empty list is an error. The server refuses (403) unless the token was minted
    at the Curate graph (delegated) level and the project has delegated curation on,
    and never a proposal outside the grant or one a person already decided; every
    accept is recorded as auto_accepted. Editing, rejecting, and deferring are a
    person's verdicts. Only when the user asks.
    """

    def call(client: Any) -> JsonObject:
        if operation_ids is None:
            return client.accept_all_graph_draft_operations(change_set_id)
        if not operation_ids:
            raise LabTrackerAPIValidationError(
                "operation_ids must name at least one operation; omit it to accept "
                "every proposal the grant admits.",
                code="validation_error",
            )
        return _accept_each(client, change_set_id, operation_ids)

    result = _write_tool(
        "lab_tracker_accept_graph_draft_operations",
        call,
        hint=next_action(
            "lab_tracker_commit_graph_draft",
            "Commit only once every proposal is decided; a draft with proposals left "
            "for a person stays in the review queue.",
            arguments={"change_set_id": change_set_id},
        ),
    )

    return _review_after_uncertain_write(result, change_set_id)


def _review_after_uncertain_write(result: JsonObject, change_set_id: str) -> JsonObject:
    error = result.get("error") or {}
    refused = (result.get("data") or {}).get("refused", [])
    if error.get("code") in {"invalid_response", UNAVAILABLE_CODE} or any(
        item.get("code") == "acceptance_unconfirmed" for item in refused
    ):
        result["next_action"] = next_action(
            "lab_tracker_get_graph_draft",
            "The decision may have been saved. Read the draft before repeating any write.",
            arguments={"change_set_id": change_set_id},
        )
    return result


def _accept_each(client: Any, change_set_id: str, operation_ids: list[str]) -> JsonObject:
    """Accept ids one by one; what persisted and what was refused both come back."""

    accepted: list[str] = []
    refused: list[JsonObject] = []
    change_set: JsonObject | None = None
    # The server refuses a second decision on an already accepted operation.
    seen: set[str] = set()
    for operation_id in operation_ids:
        if operation_id.lower() in seen:
            continue
        seen.add(operation_id.lower())
        try:
            payload = client.accept_graph_draft_operation(
                change_set_id=change_set_id, operation_id=operation_id
            )
        except LabTrackerAPIError as exc:
            uncertain = (
                isinstance(exc, LabTrackerAPIUnavailableError) or exc.code == "invalid_response"
            )
            refused.append(
                {
                    "operation_id": operation_id,
                    "code": "acceptance_unconfirmed"
                    if uncertain
                    else exc.code or "lab_tracker_api_error",
                    "message": "Read the draft to confirm the decision." if uncertain else str(exc),
                    "status_code": exc.status_code,
                }
            )
            continue
        # A successful PATCH can save a validation error and leave the proposal open.
        change_set = payload.get("data")
        operation = next(
            (
                item
                for item in (change_set or {}).get("operations", [])
                if item["operation_id"].lower() == operation_id.lower()
            ),
            None,
        )
        if operation and operation["status"] == "accepted":
            accepted.append(operation_id)
            continue
        error = (operation or {}).get("error_metadata") or {}
        refused.append(
            {
                "operation_id": operation_id,
                "code": "validation_error" if error.get("message") else "acceptance_unconfirmed",
                "message": error.get("message") or "The draft did not confirm acceptance.",
                "status_code": None,
            }
        )
    return {"data": {"accepted": accepted, "refused": refused, "change_set": change_set}}


def lab_tracker_commit_graph_draft(change_set_id: str, message: str) -> JsonObject:
    """Commit a draft's accepted proposals under the delegated-curation grant.

    POST /graph-drafts/{id}/commit with a non-empty message. The server refuses
    (403) unless the token was minted at the Curate graph (delegated) level, the
    token's user is a project owner, the project has delegated curation on, every
    accepted proposal is within the grant, and no proposal is left undecided. The
    committed records carry origin=ai_suggested and acceptance_mode=auto_accepted.
    Only when the user asks.
    """
    result = _write_tool(
        "lab_tracker_commit_graph_draft",
        lambda client: client.commit_graph_draft(change_set_id=change_set_id, message=message),
        hint=next_action(
            "lab_tracker_get_graph_draft",
            "Confirm the committed draft and report what was applied to the user.",
            arguments={"change_set_id": change_set_id},
        ),
    )

    return _review_after_uncertain_write(result, change_set_id)


def lab_tracker_record_evidence_bundle(
    project_id: str,
    primary_question_id: str | None = None,
    dataset: JsonObject | None = None,
    analysis: JsonObject | None = None,
    claim: JsonObject | None = None,
    visualization: JsonObject | None = None,
    source_note: JsonObject | None = None,
    dry_run: bool = True,
    idempotency_key: str | None = None,
    origin: str | None = None,
) -> JsonObject:
    """Preview or atomically record an evidence bundle; defaults to dry-run.

    dry_run defaults to true and only previews. Pass dry_run=false to commit ONLY when
    the user has explicitly asked you to record the bundle — the created dataset, analysis,
    claim, visualization, and source note are canonical graph records, not proposals for
    later review. A non-blank idempotency_key is required whenever dry_run=false; an
    identical replay reuses the first result and conflicting key reuse is rejected.

    Component inputs remain flat MCP objects. Supply dataset_id, analysis_id, claim_id,
    viz_id/visualization_id, or note_id to reuse an existing component; otherwise supply
    that component's create fields. With dry_run=false the graph records are committed
    through one atomic bundle endpoint. A requested local visualization upload is a
    client-side follow-up after that commit; an attachment failure is reported explicitly
    and does not roll the graph records back.

    A stage_evidence-scoped token may only preview (dry_run=true); committing needs an
    all-scope writable token. origin applies to every component the bundle creates.
    """
    return _record_evidence_bundle_tool(
        project_id=project_id,
        primary_question_id=primary_question_id,
        dataset=dataset,
        analysis=analysis,
        claim=claim,
        visualization=visualization,
        source_note=source_note,
        dry_run=dry_run,
        idempotency_key=idempotency_key,
        origin=origin,
        allow_local_files=True,
    )


def _hosted_record_evidence_bundle(
    project_id: str,
    primary_question_id: str | None = None,
    dataset: JsonObject | None = None,
    analysis: JsonObject | None = None,
    claim: JsonObject | None = None,
    visualization: JsonObject | None = None,
    source_note: JsonObject | None = None,
    dry_run: bool = True,
    idempotency_key: str | None = None,
    origin: str | None = None,
) -> JsonObject:
    """Preview or atomically record an evidence bundle; defaults to dry-run.

    dry_run defaults to true and only previews. Pass dry_run=false to commit ONLY when
    the user has explicitly asked you to record the bundle — the created dataset, analysis,
    claim, visualization, and source note are canonical graph records, not proposals for
    later review. A non-blank idempotency_key is required whenever dry_run=false; an
    identical replay reuses the first result and conflicting key reuse is rejected.

    Component inputs remain flat MCP objects. Supply dataset_id, analysis_id, claim_id,
    viz_id/visualization_id, or note_id to reuse an existing component; otherwise supply
    that component's create fields. This hosted server never reads local files, so
    visualization upload_file/upload_file_path are refused; record the visualization's
    file_path locator instead.

    A stage_evidence-scoped token may only preview (dry_run=true); committing needs an
    all-scope writable token. origin applies to every component the bundle creates.
    """
    return _record_evidence_bundle_tool(
        project_id=project_id,
        primary_question_id=primary_question_id,
        dataset=dataset,
        analysis=analysis,
        claim=claim,
        visualization=visualization,
        source_note=source_note,
        dry_run=dry_run,
        idempotency_key=idempotency_key,
        origin=origin,
        allow_local_files=False,
    )


def _record_evidence_bundle_tool(
    *,
    project_id: str,
    primary_question_id: str | None,
    dataset: JsonObject | None,
    analysis: JsonObject | None,
    claim: JsonObject | None,
    visualization: JsonObject | None,
    source_note: JsonObject | None,
    dry_run: bool,
    idempotency_key: str | None,
    origin: str | None,
    allow_local_files: bool,
) -> JsonObject:
    return _write_tool(
        "lab_tracker_record_evidence_bundle",
        lambda client: record_evidence_bundle(
            client,
            project_id=project_id,
            primary_question_id=primary_question_id,
            dataset=dataset,
            analysis=analysis,
            claim=claim,
            visualization=visualization,
            source_note=source_note,
            dry_run=dry_run,
            idempotency_key=idempotency_key,
            origin=origin,
            allow_local_files=allow_local_files,
        ),
        hint=next_action(
            "lab_tracker_get_decision_context",
            "Reload decision context after recording the evidence bundle.",
        ),
    )


WRITE_TOOLS = (
    lab_tracker_create_project,
    lab_tracker_create_question,
    lab_tracker_refactor_question,
    lab_tracker_create_note,
    lab_tracker_create_dataset,
    lab_tracker_create_analysis,
    lab_tracker_create_claim,
    lab_tracker_create_claim_edge,
    lab_tracker_create_visualization,
    lab_tracker_create_goal,
    lab_tracker_update_goal,
    lab_tracker_link_node_to_goal,
    lab_tracker_upload_visualization_file,
    lab_tracker_request_graph_draft,
    lab_tracker_run_graph_draft_batch,
    lab_tracker_accept_graph_draft_operations,
    lab_tracker_commit_graph_draft,
    lab_tracker_record_evidence_bundle,
)


# Tools that read files from the MCP host's filesystem. A hosted server serves
# remote callers, so it must never register these (review M35).
LOCAL_FILE_WRITE_TOOLS = (lab_tracker_upload_visualization_file,)


def register_write_tools(server: Any) -> None:
    for tool in WRITE_TOOLS:
        title = _tool_title(tool)
        server.tool(title=title, annotations=_write_tool_annotations(tool))(tool)


def register_hosted_write_tools(server: Any) -> None:
    """Register write tools for a hosted server that explicitly opted into writes.

    Tools that read local host files are skipped, and the evidence-bundle tool is
    registered under its usual name in a variant that refuses local uploads.
    """
    for tool in WRITE_TOOLS:
        if tool in LOCAL_FILE_WRITE_TOOLS:
            continue
        implementation = (
            _hosted_record_evidence_bundle if tool is lab_tracker_record_evidence_bundle else tool
        )
        server.tool(
            name=tool.__name__,
            title=_tool_title(tool),
            annotations=_write_tool_annotations(tool),
        )(implementation)
