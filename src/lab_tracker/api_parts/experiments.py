"""Experiments on the public LabTrackerAPI."""

from __future__ import annotations

from lab_tracker.api_parts._base import expose, tracked
from lab_tracker.models import UsageEventResourceType, UsageEventVerb
from lab_tracker.services import ExperimentService


class ExperimentsApiMixin:
    create_experiment = tracked(
        lambda api: api.experiments,
        ExperimentService.create_experiment,
        verb=UsageEventVerb.CREATE,
        resource_type=UsageEventResourceType.EXPERIMENT,
        resource_id_attr="experiment_id",
    )

    get_experiment = expose(lambda api: api.experiments, ExperimentService.get_experiment)

    get_experiment_for_read = expose(
        lambda api: api.experiments, ExperimentService.get_experiment_for_read
    )

    query_experiments = expose(lambda api: api.experiments, ExperimentService.query_experiments)

    update_experiment = tracked(
        lambda api: api.experiments,
        ExperimentService.update_experiment,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.EXPERIMENT,
        resource_id_arg="experiment_id",
    )

    add_experiment_session = tracked(
        lambda api: api.experiments,
        ExperimentService.add_session,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.EXPERIMENT,
        resource_id_arg="experiment_id",
    )

    remove_experiment_session = tracked(
        lambda api: api.experiments,
        ExperimentService.remove_session,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.EXPERIMENT,
        resource_id_arg="experiment_id",
    )

    add_experiment_dataset = tracked(
        lambda api: api.experiments,
        ExperimentService.add_dataset,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.EXPERIMENT,
        resource_id_arg="experiment_id",
    )

    remove_experiment_dataset = tracked(
        lambda api: api.experiments,
        ExperimentService.remove_dataset,
        verb=UsageEventVerb.UPDATE,
        resource_type=UsageEventResourceType.EXPERIMENT,
        resource_id_arg="experiment_id",
    )

    query_experiment_sessions = expose(
        lambda api: api.experiments, ExperimentService.query_sessions
    )

    query_experiment_datasets = expose(
        lambda api: api.experiments, ExperimentService.query_datasets
    )
