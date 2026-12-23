"""Access the registered tools with the test administrator's credentials."""

from functools import partial

import pytest

from tests.support.mcp import call_data_tool


@pytest.fixture
def ask(client, admin_auth_headers):
    return partial(call_data_tool, client, admin_auth_headers)
