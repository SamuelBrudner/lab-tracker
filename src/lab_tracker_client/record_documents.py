"""Check the record named by an exported JSON-LD document before using it."""

from __future__ import annotations

from typing import Any


def _matches(value: object, suffix: str) -> bool:
    # Public identifiers may have a different host and base path from the API.
    return isinstance(value, str) and value.lower().endswith(suffix.lower())


def record_document_matches(
    document: dict[str, Any], collection: str, record_id: str, layer: str | None = None
) -> bool:
    """Check the requested record and any explicit layer or scope labels."""
    if document.get("error") is not None:
        return False
    record = f"/{collection}/{record_id}"
    identifier = document.get("@id")
    # A compact, single-record export can use the ID itself.
    if not layer and identifier == record_id and not any(
        key in document for key in ("@graph", "scope", "layers", "layer")
    ):
        return True

    if collection not in {"goals", "questions"}:
        graph = document.get("@graph")
        return isinstance(graph, list) and any(
            isinstance(node, dict) and _matches(node.get("@id"), record) for node in graph
        )

    artifact = record + "/ara-artifact"

    def matches_scope(part: dict[str, Any]) -> bool:
        scope = part.get("scope", {})
        return (
            isinstance(scope, dict)
            and str(scope.get("entityId", record_id)).lower() == str(record_id).lower()
            and _matches(scope.get("@id", record), record)
            and scope.get("entityType", collection[:-1]) == collection[:-1]
        )

    def matches_layer(part: object, name: str) -> bool:
        return (
            isinstance(part, dict)
            and _matches(part.get("@id"), f"{artifact}/{name}")
            and part.get("layer", name) == name
            and matches_scope(part)
        )

    if layer:
        return matches_layer(document, layer)
    layers = document.get("layers")
    return (
        _matches(identifier, artifact)
        and matches_scope(document)
        and isinstance(layers, dict)
        and all(matches_layer(part, name) for name, part in layers.items())
    )
