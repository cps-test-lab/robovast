# Copyright (C) 2026 Frederik Pasch
# SPDX-License-Identifier: Apache-2.0
"""``stop_exec_container`` on the real transport, not a fake of it.

The other tests of this verb (``test_exec_tools.py``, ``test_no_dangling_cluster_flag.py``)
supply a fake transport, which proves the CLI and the MCP tool *reach* the interface. This
one calls the real method, and pins its signature against the interface.
"""

from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from tests.service.null_service import NullService
@pytest.fixture
def manager():
    """Stand in for the exec manager. It is a *property*, so it is patched on the class --
    nothing here starts a container or touches Docker."""
    mgr = MagicMock()
    with patch.object(NullService, "_exec_manager",
                      new_callable=PropertyMock, return_value=mgr):
        yield mgr


def test_it_stops_the_slot_of_the_source_it_names(manager):
    """A campaign or an image family is its own key; nothing else is stopped."""
    from robovast.service.container_exec import user_slot
    manager.stop.return_value = "stopped"
    transport = object.__new__(NullService)

    assert transport.stop_exec_container(campaign_id="c-1") == "stopped"
    manager.stop.assert_called_once_with(user_slot(("campaign", "c-1")))
    manager.stop.reset_mock()
    transport.stop_exec_container(image_family="family:x")
    manager.stop.assert_called_once_with(user_slot(("image_family", "family:x")))


def test_a_workspace_is_stopped_by_its_id_whatever_it_was_named_by(manager):
    """The name and the id of one workspace address one container."""
    from robovast.service.container_exec import user_slot
    transport = object.__new__(NullService)
    transport.store = MagicMock()
    transport.store.registry.require.return_value = {"workspace_id": "ws-0001"}

    transport.stop_exec_container(workspace_id="my-workspace")

    transport.store.registry.require.assert_called_once_with("my-workspace")
    manager.stop.assert_called_once_with(user_slot(("workspace", "ws-0001")))


@pytest.mark.parametrize("kwargs", [{}, {"workspace_id": "w", "campaign_id": "c"}])
def test_it_refuses_anything_but_one_source(manager, kwargs):
    """No source would leave nothing to stop by; two would be a guess between them."""
    transport = object.__new__(NullService)
    transport.store = MagicMock()

    with pytest.raises(ValueError, match="exactly one of"):
        transport.stop_exec_container(**kwargs)
    manager.stop.assert_not_called()


def test_it_takes_the_interfaces_arguments():
    """The signature the interface declares."""
    import inspect

    from robovast.service.interface import RobovastInterface

    declared = inspect.signature(RobovastInterface.stop_exec_container)
    actual = inspect.signature(NullService.stop_exec_container)
    assert list(actual.parameters) == list(declared.parameters) == [
        "self", "workspace_id", "campaign_id", "image_family"]
