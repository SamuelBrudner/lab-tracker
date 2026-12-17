"""Document-local graph identifiers for versioned external references."""

from __future__ import annotations

import json
from collections.abc import Iterable
from uuid import NAMESPACE_URL, uuid5

from lab_tracker.models import ExternalArtifactReference


def artifact_revision_id(artifact: ExternalArtifactReference) -> str:
    """A deterministic IRI, including the address and the exact version it names."""
    identity = (artifact.uri, artifact.kind.value, artifact.source_system, artifact.content_hash)
    return uuid5(NAMESPACE_URL, json.dumps(identity, separators=(",", ":"))).urn


class ArtifactIds:
    """Keep the original URI where it identifies exactly one version in the graph."""

    def __init__(self, artifacts: Iterable[ExternalArtifactReference]) -> None:
        first: dict[str, str] = {}
        self._ambiguous: set[str] = set()
        for artifact in artifacts:
            revision = artifact_revision_id(artifact)
            if first.setdefault(artifact.uri, revision) != revision:
                self._ambiguous.add(artifact.uri)

    def __call__(self, artifact: ExternalArtifactReference) -> str:
        if artifact.uri in self._ambiguous:
            return artifact_revision_id(artifact)
        return artifact.uri
