"""Original WAX214 restart: the exact request, and the factory-reset field that must never be sent."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from custom_components.netgear_wax.button import NetgearRebootButton
from custom_components.netgear_wax.client_wax214 import (
    REBOOT_FIELDS,
    NetgearWax214Client,
    NetgearWax214V2Client,
)
from tests.test_wax214 import STOK, make_client, response, login_response

pytestmark = pytest.mark.asyncio

# Synthetic structure from the inspected admin_system/applyreboot template.
ACKNOWLEDGEMENT = '<p id="countdownString"></p><script>myinterval = setInterval("a()", 1000);</script>'


def button_for(client):
    coordinator = SimpleNamespace(
        client=client,
        _update_lock=asyncio.Lock(),
        get_device_name=lambda: "Office",
        get_mac=lambda: "00:11:22:33:44:55",
    )
    return NetgearRebootButton(coordinator, SimpleNamespace(entry_id="ap"))


async def test_the_restart_follows_the_pages_own_sequence_and_sends_only_the_reboot_field():
    client = make_client([response("")], [response(ACKNOWLEDGEMENT)])
    client._logged_in, client._stok = True, STOK
    order = Mock()
    order.attach_mock(client._session.get, "get")
    order.attach_mock(client._session.post, "post")
    await client.async_reboot()
    assert [call[0] for call in order.mock_calls] == ["get", "post"]
    assert [call[1][0].path.rsplit("/", 1)[1] for call in order.mock_calls] == [
        "ajax_setCsrf",
        "flashops",
    ]
    assert order.mock_calls[1][2]["data"] == {"reboot": "Reboot the device"}


async def test_the_factory_reset_field_is_never_sent():
    # The restart form also holds "Restore to Factory Default" (field `reset`): only `reboot` may be posted.
    assert set(REBOOT_FIELDS) == {"reboot"}
    assert (
        "reset" not in "".join(REBOOT_FIELDS)
        and "factory" not in "".join(REBOOT_FIELDS.values()).lower()
    )
    client = make_client([response("")], [response(ACKNOWLEDGEMENT)])
    client._logged_in, client._stok = True, STOK
    await client.async_reboot()
    sent = client._session.post.call_args.kwargs["data"]
    assert set(sent) == {"reboot"}
    assert client._session.post.call_args.args[0].path.endswith("/system/flashops")


async def test_an_ap_error_is_reported_and_not_hidden():
    client = make_client([response("")], [response(status=500)])
    client._logged_in, client._stok = True, STOK
    with pytest.raises(aiohttp.ClientError):
        await client.async_reboot()


async def test_nothing_is_posted_when_the_token_step_fails():
    client = make_client([response(status=500)])
    client._logged_in, client._stok = True, STOK
    with pytest.raises(aiohttp.ClientError):
        await client.async_reboot()
    client._session.post.assert_not_called()


async def test_only_the_original_revision_offers_a_restart_and_it_starts_disabled():
    assert NetgearWax214Client.supports_reboot is True
    assert NetgearWax214Client.reboot_enabled_by_default is False
    assert NetgearWax214V2Client.supports_reboot is False


async def test_the_button_starts_disabled_only_where_the_client_asks_for_it():
    assert button_for(make_client()).entity_registry_enabled_default is False
    other = SimpleNamespace(supports_reboot=True, firmware_install_in_progress=False)
    assert button_for(other).entity_registry_enabled_default is True


async def test_pressing_the_button_requests_one_restart_under_the_refresh_lock():
    client = make_client()
    client.async_reboot = AsyncMock()
    button = button_for(client)
    await button.async_press()
    client.async_reboot.assert_awaited_once()
    assert not button._coordinator._update_lock.locked()


@pytest.mark.parametrize("status", [302, 401, 403])
async def test_expiry_after_submission_never_reauthenticates_or_repeats_reboot(status):
    client = make_client(
        [response("")], [response(status=status, headers={"Location": "/cgi-bin/luci"})]
    )
    client._logged_in, client._stok = True, STOK
    client.async_login = AsyncMock()
    with pytest.raises(ValueError, match="session expired"):
        await client.async_reboot()
    client._session.post.assert_called_once()
    client.async_login.assert_not_awaited()
    assert client._session.post.call_args.kwargs["data"] == {
        "reboot": "Reboot the device"
    }
    assert not client._logged_in and client._stok == "" and client._cookies == {}


@pytest.mark.parametrize(
    "document",
    [
        "",
        "<html>CSRF check failed</html>",
        '<form action="flashops"><input name="reboot"></form>',
        '<p id="countdownString"></p>',
        '<script>setInterval("x()",1000)</script>',
    ],
)
async def test_http_200_without_reboot_acknowledgement_is_an_error(document):
    client = make_client([response("")], [response(document)])
    client._logged_in, client._stok = True, STOK
    with pytest.raises(ValueError, match="not acknowledged"):
        await client.async_reboot()
    client._session.post.assert_called_once()
    assert not client._logged_in


@pytest.mark.parametrize(
    "failure",
    [TimeoutError(), aiohttp.ClientConnectionError(), asyncio.CancelledError()],
)
async def test_uncertain_submission_clears_session_without_retries(failure):
    client = make_client([response("")])
    client._logged_in, client._stok = True, STOK
    client._session.post.side_effect = failure
    expected = (
        aiohttp.ClientError
        if isinstance(failure, aiohttp.ClientError)
        else type(failure)
    )
    with pytest.raises(expected):
        await client.async_reboot()
    client._session.post.assert_called_once()
    assert not client._logged_in and client._stok == "" and client._cookies == {}


async def test_expiry_during_read_only_preflight_can_renew_before_single_reboot():
    client = make_client(
        [response(status=302, headers={"Location": "/cgi-bin/luci"}), response("")],
        [login_response(), response(ACKNOWLEDGEMENT)],
    )
    client._logged_in, client._stok = True, "a" * 32
    await client.async_reboot()
    posts = client._session.post.call_args_list
    assert len(posts) == 2
    assert posts[0].args[0].path == "/cgi-bin/luci"
    assert posts[1].args[0].path == f"/cgi-bin/luci/;stok={STOK}/admin/system/flashops"
    assert posts[1].kwargs["data"] == {"reboot": "Reboot the device"}
    assert not client._logged_in


async def test_successful_acknowledgement_invalidates_old_session():
    client = make_client([response("")], [response(ACKNOWLEDGEMENT)])
    client._logged_in, client._stok = True, STOK
    client._cookies = {"sysauth": "test-session"}
    client._leds_read_at = 100
    await client.async_reboot()
    assert not client._logged_in and client._stok == "" and client._cookies == {}
    assert client._leds_read_at is None
