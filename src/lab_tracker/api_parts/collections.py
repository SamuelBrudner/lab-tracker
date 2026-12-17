"""Collections on the public LabTrackerAPI."""

from __future__ import annotations

from lab_tracker.api_parts._base import expose, tracked
from lab_tracker.models import UsageEventResourceType, UsageEventVerb
from lab_tracker.services import AcquisitionCollectionService


class CollectionsApiMixin:
    capture_collection_snapshot = tracked(
        lambda api: api.acquisition_collections,
        AcquisitionCollectionService.capture_snapshot,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.ACQUISITION_COLLECTION,
        resource_id_attr="collection_id",
        project_id_attr=None,
    )

    get_acquisition_collection = expose(
        lambda api: api.acquisition_collections,
        AcquisitionCollectionService.get_collection_for_read,
    )

    list_acquisition_collections = expose(
        lambda api: api.acquisition_collections, AcquisitionCollectionService.list_collections
    )

    get_collection_snapshot = expose(
        lambda api: api.acquisition_collections, AcquisitionCollectionService.get_snapshot_for_read
    )

    list_collection_snapshots = expose(
        lambda api: api.acquisition_collections, AcquisitionCollectionService.list_snapshots
    )

    get_collection_manifest = expose(
        lambda api: api.acquisition_collections, AcquisitionCollectionService.get_manifest
    )

    list_collection_members = expose(
        lambda api: api.acquisition_collections, AcquisitionCollectionService.list_members
    )
