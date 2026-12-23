import pytest

from lab_tracker.auth import AuthService, Role
from lab_tracker.errors import AuthError
from tests.support.accounts import make_actor
from tests.support.api import repository_backed_api


def test_auth_service_register_and_authenticate():
    service = AuthService()
    user = service.register_user("sam", "secret", Role.ADMIN)
    authenticated = service.authenticate("sam", "secret")
    assert authenticated.user_id == user.user_id


def test_role_required_for_writes():
    api = repository_backed_api()
    viewer = make_actor(Role.VIEWER)
    with pytest.raises(AuthError):
        api.create_project("Nope", actor=viewer)
