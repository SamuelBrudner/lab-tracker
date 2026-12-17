"""Member onboarding on the public LabTrackerAPI."""

from __future__ import annotations

from lab_tracker.api_parts._base import expose
from lab_tracker.services import MemberOnboardingService


class MemberOnboardingApiMixin:
    get_member_onboarding = expose(
        lambda api: api.member_onboarding, MemberOnboardingService.get_member_onboarding
    )

    put_member_onboarding_checkpoint = expose(
        lambda api: api.member_onboarding, MemberOnboardingService.put_checkpoint
    )

    put_member_onboarding_manual_alignment = expose(
        lambda api: api.member_onboarding, MemberOnboardingService.put_manual_alignment
    )

    start_member_onboarding_ai_alignment = expose(
        lambda api: api.member_onboarding, MemberOnboardingService.start_ai_alignment
    )

    list_member_onboarding_owner_queue = expose(
        lambda api: api.member_onboarding, MemberOnboardingService.owner_queue
    )
