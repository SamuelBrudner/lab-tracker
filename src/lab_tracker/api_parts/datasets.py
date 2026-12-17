"""Datasets on the public LabTrackerAPI."""

from __future__ import annotations

from lab_tracker.api_parts._base import expose, tracked
from lab_tracker.models import UsageEventResourceType, UsageEventVerb
from lab_tracker.services import DatasetService, DataStoreService


class DatasetsApiMixin:
    create_dataset = tracked(
        lambda api: api.datasets,
        DatasetService.create_dataset,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.DATASET,
        resource_id_attr="dataset_id",
    )

    get_dataset = expose(lambda api: api.datasets, DatasetService.get_dataset)

    get_dataset_for_read = expose(lambda api: api.datasets, DatasetService.get_dataset_for_read)

    list_datasets = expose(lambda api: api.datasets, DatasetService.list_datasets)

    update_dataset = tracked(
        lambda api: api.datasets,
        DatasetService.update_dataset,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.DATASET,
        resource_id_arg="dataset_id",
    )

    delete_dataset = tracked(
        lambda api: api.datasets,
        DatasetService.delete_dataset,
        verb=UsageEventVerb.DELETE,
        resource_type=UsageEventResourceType.DATASET,
        resource_id_arg="dataset_id",
    )

    create_data_store = tracked(
        lambda api: api.data_stores,
        DataStoreService.create_data_store,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.DATA_STORE,
        resource_id_attr="store_id",
    )

    get_data_store = expose(lambda api: api.data_stores, DataStoreService.get_data_store)

    get_data_store_for_read = expose(
        lambda api: api.data_stores, DataStoreService.get_data_store_for_read
    )

    list_data_stores = expose(lambda api: api.data_stores, DataStoreService.list_data_stores)
