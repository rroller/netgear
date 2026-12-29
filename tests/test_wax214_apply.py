"""Original WAX214: reading, discarding and applying staged changes (mocked AP)."""

import asyncio

import aiohttp
import pytest

from custom_components.netgear_wax import client_wax214
from tests.test_wax214 import STOK, make_client, response
from custom_components.netgear_wax.wax_pending import parse_changes
from tests.test_wax_pending import GUEST_OFF, page

pytestmark = pytest.mark.asyncio

CHANGES_PAGE = page(*GUEST_OFF)
REPLY_WITH_STEP = f"<html><script>apply_xhr.get('/cgi-bin/luci/;stok={STOK}/servicectl/restart/dhcp,wireless', null, f);</script></html>"
BASE = f"/cgi-bin/luci/;stok={STOK}"


def shown(document=CHANGES_PAGE):
    """The (option, value) pairs of a pending list, as the client just staged them."""
    return {(change.path, change.value) for change in parse_changes(document)}


def overview(*live):
    """A status reply in which the given SSID slots are up with a real BSSID."""
    networks = [
        {
            "networkname": slot,
            "ifname": "ath1",
            "ssid": slot.upper(),
            "up": "true",
            "bssid": "00:11:22:33:44:77",
            "assoclist": {},
        }
        for slot in live
    ]
    return {
        "wifinets": [
            {
                "device": "wifi1",
                "opmode": "ap",
                "band": {"a": True},
                "networks": networks,
            }
        ]
    }


def logged_in(gets):
    client = make_client(gets)
    client._logged_in, client._stok = True, STOK
    return client


REAL_SLEEP = asyncio.sleep


@pytest.fixture(autouse=True)
def fast_sleep(monkeypatch):
    # Waits become instant but still hand control back to the event loop, so timeouts can fire.
    async def instant(delay=0, *args):
        await REAL_SLEEP(0)

    monkeypatch.setattr(client_wax214.asyncio, "sleep", instant)


def paths(client):
    return [call.args[0].path_qs for call in client._session.get.call_args_list]


async def test_nothing_pending_is_an_empty_list_after_one_request():
    client = logged_in([response("0")])
    assert await client._read_pending() == []
    assert paths(client) == [f"{BASE}/admin/uci/changes_amount"]


async def test_pending_changes_are_read_and_checked_against_the_aps_own_count():
    client = logged_in([response("3"), response(CHANGES_PAGE)])
    changes = await client._read_pending()
    assert [change.path for change in changes] == [
        "dhcp.guest.ignore",
        "wireless.wifi1.ath_count",
        "wireless.wifi1_ssid_3.disabled",
    ]
    assert paths(client)[1] == f"{BASE}/admin/uci/changes"


@pytest.mark.parametrize(
    "count,body",
    [
        ("4", CHANGES_PAGE),
        ("2", CHANGES_PAGE),
        ("3", "<html>nothing here</html>"),
        ("many", CHANGES_PAGE),
        ("", CHANGES_PAGE),
    ],
)
async def test_a_list_that_is_not_fully_understood_is_never_returned(count, body):
    client = logged_in([response(count), response(body)])
    with pytest.raises(ValueError, match="pending"):
        await client._read_pending()


async def test_discarding_reverts_and_verifies_that_nothing_is_pending():
    client = logged_in([response(""), response(""), response("0")])
    await client.async_discard_changes()
    assert paths(client) == [
        f"{BASE}/admin/system/ajax_setCsrf",
        f"{BASE}/admin/uci/revert?redir=",
        f"{BASE}/admin/uci/changes_amount",
    ]


async def test_a_discard_that_leaves_changes_behind_is_an_error():
    client = logged_in(
        [response(""), response(""), response("3"), response(CHANGES_PAGE)]
    )
    with pytest.raises(ValueError, match="still has pending"):
        await client.async_discard_changes()


async def test_apply_follows_the_aps_own_sequence_and_confirms_from_the_running_state():
    client = logged_in(
        [
            response("3"),
            response(CHANGES_PAGE),  # what is pending
            response(""),
            response(REPLY_WITH_STEP),  # token, saveapply (commit)
            response("OK"),  # restart step
            response("/etc/config/network"),
            response("/etc/config/wireless"),
            response("finish"),
            response(overview("wifi0_ssid_2", "wifi1_ssid_1")),  # guest SSID is off now
        ]
    )
    live = await client.async_apply_changes(shown())
    assert live == {
        "wifi0_ssid_2",
        "wifi1_ssid_1",
    }  # the slots that are up with a real BSSID
    assert paths(client) == [
        f"{BASE}/admin/uci/changes_amount",
        f"{BASE}/admin/uci/changes",
        f"{BASE}/admin/system/ajax_setCsrf",
        f"{BASE}/admin/uci/saveapply?redir=",
        f"{BASE}/servicectl/restart/dhcp,wireless",
        f"{BASE}/servicectl/status",
        f"{BASE}/servicectl/status",
        f"{BASE}/servicectl/status",
        f"{BASE}/admin/status/overview?status=1",
    ]


async def test_apply_refuses_when_nothing_is_pending():
    client = logged_in([response("0")])
    with pytest.raises(ValueError, match="no pending changes"):
        await client.async_apply_changes(shown())
    assert paths(client) == [f"{BASE}/admin/uci/changes_amount"]


async def test_apply_refuses_changes_that_are_not_the_ones_that_were_staged():
    client = logged_in([response("3"), response(CHANGES_PAGE)])
    with pytest.raises(ValueError, match="not the ones that were staged"):
        await client.async_apply_changes(set(sorted(shown())[:2]))
    assert not any("saveapply" in path for path in paths(client))


def reply_for(services):
    return f"<html><script>apply_xhr.get('/cgi-bin/luci/;stok={STOK}/servicectl/restart/{services}', null, f);</script></html>"


@pytest.mark.parametrize(
    "services", ["wireless", "dhcp,wireless", "network", "network,wireless", "dhcp"]
)
async def test_the_restart_the_reply_asks_for_is_the_restart_that_is_sent(services):
    """A name or password change only restarts "wireless"; the reply decides, not a fixed string."""
    client = logged_in(
        [
            response("3"),
            response(CHANGES_PAGE),
            response(""),
            response(reply_for(services)),
            response("OK"),
            response("finish"),
            response(overview("wifi1_ssid_1")),
        ]
    )
    await client.async_apply_changes(shown())
    restarts = [path for path in paths(client) if "servicectl/restart" in path]
    assert restarts == [f"{BASE}/servicectl/restart/{services}"]


@pytest.mark.parametrize(
    "services", ["firewall", "wireless,firewall", "system", "dhcp,../admin", "uci"]
)
async def test_a_restart_naming_an_unknown_service_is_refused_and_nothing_is_restarted(
    services,
):
    client = logged_in(
        [
            response("3"),
            response(CHANGES_PAGE),
            response(""),
            response(reply_for(services)),
        ]
    )
    with pytest.raises(ValueError, match="unexpected restart"):
        await client.async_apply_changes(shown())
    assert not any("servicectl" in path for path in paths(client))


async def test_a_reply_that_names_no_restart_still_activates_the_commit_with_the_proven_default():
    """The commit is never left inactive: without a named restart the DHCP and Wireless restart is sent."""
    client = logged_in(
        [
            response("3"),
            response(CHANGES_PAGE),
            response(""),
            response("<html>committed</html>"),
            response("OK"),
            response("finish"),
            response(overview("wifi1_ssid_1")),
        ]
    )
    await client.async_apply_changes(shown())
    assert [path for path in paths(client) if "servicectl/restart" in path] == [
        f"{BASE}/servicectl/restart/dhcp,wireless"
    ]


async def test_a_connection_error_on_the_restart_call_is_not_resent_and_the_poll_decides():
    gets = [
        response("3"),
        response(CHANGES_PAGE),
        response(""),
        response(REPLY_WITH_STEP),
        aiohttp.ClientConnectionError(),
        response("finish"),
        response(overview("wifi1_ssid_1")),
    ]
    client = logged_in([])
    client._session.get.side_effect = gets
    await client.async_apply_changes(shown())
    assert sum("restart" in path for path in paths(client)) == 1


async def test_a_busy_ap_during_the_status_poll_is_tolerated():
    gets = [
        response("3"),
        response(CHANGES_PAGE),
        response(""),
        response(REPLY_WITH_STEP),
        response("ok"),
        aiohttp.ClientConnectionError(),
        response("", status=500),
        response("finish"),
        response(overview("wifi1_ssid_1")),
    ]
    client = logged_in([])
    client._session.get.side_effect = gets
    await client.async_apply_changes(shown())


async def test_an_apply_that_never_finishes_times_out_with_a_clear_error(monkeypatch):
    monkeypatch.setattr(client_wax214, "APPLY_FINISH_TIMEOUT", 0.05)
    client = logged_in([])
    head = [
        response("3"),
        response(CHANGES_PAGE),
        response(""),
        response(REPLY_WITH_STEP),
        response("ok"),
    ]
    client._session.get.side_effect = lambda *a, **k: (
        head.pop(0) if head else response("/etc/config/network")
    )
    with pytest.raises(ValueError, match="did not finish applying"):
        await client.async_apply_changes(shown())


async def test_a_running_state_that_does_not_follow_is_reported_as_committed_but_not_active(
    monkeypatch,
):
    monkeypatch.setattr(client_wax214, "APPLY_CONFIRM_TIMEOUT", 0.05)
    client = logged_in([])
    head = [
        response("3"),
        response(CHANGES_PAGE),
        response(""),
        response(REPLY_WITH_STEP),
        response("ok"),
        response("finish"),
    ]
    # the guest SSID (wifi1_ssid_3) is still live although it was switched off
    client._session.get.side_effect = lambda *a, **k: (
        head.pop(0) if head else response(overview("wifi1_ssid_3"))
    )
    with pytest.raises(ValueError, match="running state did not follow"):
        await client.async_apply_changes(shown())


async def test_a_session_that_ends_in_the_middle_is_reported_and_the_apply_is_not_repeated():
    client = logged_in(
        [response("3"), response(CHANGES_PAGE), response(""), response(status=403)]
    )
    with pytest.raises(ValueError, match="session ended during the apply"):
        await client.async_apply_changes(shown())
    assert client._logged_in is False
    assert sum("saveapply" in path for path in paths(client)) == 1
    assert not any("servicectl" in path for path in paths(client))


async def test_the_session_token_is_part_of_every_service_control_path():
    client = make_client()
    with pytest.raises(ValueError, match="token"):
        client._base_path("servicectl/status")
    client._stok = STOK
    assert client._base_path("servicectl/status") == f"{BASE}/servicectl/status"


async def test_a_successful_discard_forgets_what_was_staged():
    client = logged_in([response(""), response(""), response("0")])
    client._our_changes = {("wireless.wifi1_ssid_3.disabled", "1")}
    await client.async_discard_changes()
    assert not client._our_changes


# -- the saved-but-not-running safeguard (client side) ---------------------------------------------

EXPECTED_OFF = {"wifi1_ssid_3": False}


async def test_a_successful_apply_leaves_no_saved_but_not_running_record():
    client = logged_in(
        [
            response("3"),
            response(CHANGES_PAGE),
            response(""),
            response(REPLY_WITH_STEP),
            response("OK"),
            response("finish"),
            response(overview("wifi1_ssid_1")),
        ]
    )
    await client.async_apply_changes(shown())
    assert client.inactive_commit is None


async def test_an_unexpected_restart_after_the_commit_leaves_the_record_with_the_default_restart():
    client = logged_in(
        [
            response("3"),
            response(CHANGES_PAGE),
            response(""),
            response(reply_for("firewall")),
        ]
    )
    with pytest.raises(ValueError, match="unexpected restart"):
        await client.async_apply_changes(shown())
    assert client.inactive_commit == {
        "services": "dhcp,wireless",
        "expected": {"wifi1_ssid_3": False},
        "names": {},
        "hidden": {},
        "scale": {},
    }


async def test_a_restart_that_never_finishes_leaves_the_record_with_the_services_asked_for(
    monkeypatch,
):
    monkeypatch.setattr(client_wax214, "APPLY_FINISH_TIMEOUT", 0.05)
    client = logged_in([])
    head = [
        response("3"),
        response(CHANGES_PAGE),
        response(""),
        response(reply_for("wireless")),
        response("ok"),
    ]
    client._session.get.side_effect = lambda *a, **k: (
        head.pop(0) if head else response("/etc/config/network")
    )
    with pytest.raises(ValueError, match="did not finish applying"):
        await client.async_apply_changes(shown())
    assert client.inactive_commit == {
        "services": "wireless",
        "expected": {"wifi1_ssid_3": False},
        "names": {},
        "hidden": {},
        "scale": {},
    }


async def test_a_running_state_that_does_not_follow_leaves_the_record(monkeypatch):
    monkeypatch.setattr(client_wax214, "APPLY_CONFIRM_TIMEOUT", 0.05)
    client = logged_in([])
    head = [
        response("3"),
        response(CHANGES_PAGE),
        response(""),
        response(REPLY_WITH_STEP),
        response("ok"),
        response("finish"),
    ]
    client._session.get.side_effect = lambda *a, **k: (
        head.pop(0) if head else response(overview("wifi1_ssid_3"))
    )
    with pytest.raises(ValueError, match="running state did not follow"):
        await client.async_apply_changes(shown())
    assert client.inactive_commit is not None


async def test_a_session_that_ends_after_the_commit_leaves_the_record():
    client = logged_in(
        [
            response("3"),
            response(CHANGES_PAGE),
            response(""),
            response(REPLY_WITH_STEP),
            response(status=403),
        ]
    )
    with pytest.raises(ValueError, match="session ended during the apply"):
        await client.async_apply_changes(shown())
    assert client.inactive_commit is not None


async def test_a_failure_before_the_commit_leaves_no_record():
    client = logged_in([response("3"), response(CHANGES_PAGE), response(status=500)])
    with pytest.raises(aiohttp.ClientError):
        await client.async_apply_changes(shown())
    assert client.inactive_commit is None


async def test_activating_that_does_not_end_up_running_keeps_the_record(monkeypatch):
    monkeypatch.setattr(client_wax214, "APPLY_CONFIRM_TIMEOUT", 0.05)
    client = logged_in([])
    head = [response("0"), response("OK"), response("finish")]
    client._session.get.side_effect = lambda *a, **k: (
        head.pop(0) if head else response(overview("wifi1_ssid_3"))
    )
    client.inactive_commit = {"services": "wireless", "expected": dict(EXPECTED_OFF)}
    with pytest.raises(ValueError, match="running state did not follow"):
        await client.async_activate_commit()
    assert client.inactive_commit is not None


async def test_activating_with_nothing_waiting_sends_nothing():
    client = logged_in([])
    with pytest.raises(ValueError, match="no saved changes"):
        await client.async_activate_commit()
    client._session.get.assert_not_called()


async def test_a_session_that_ends_during_the_activation_keeps_the_record():
    client = logged_in([response("0"), response(status=403)])
    client.inactive_commit = {"services": "wireless", "expected": {}}
    with pytest.raises(ValueError, match="session ended during the activation"):
        await client.async_activate_commit()
    assert client.inactive_commit is not None


# -- reading the running name and the saved hidden flag back after an apply ------------------------

from types import SimpleNamespace  # noqa: E402

from custom_components.netgear_wax.wax_pending import (
    expected_hidden,
    expected_names,
    parse_changes,
)  # noqa: E402
from tests.test_wax_ssid import dialog_page  # noqa: E402


def named_overview(slot, ssid):
    """A status reply in which one slot is up under the given running name."""
    network = {
        "networkname": slot,
        "ifname": "ath1",
        "ssid": ssid,
        "up": "true",
        "bssid": "00:11:22:33:44:77",
        "assoclist": {},
    }
    return {
        "wifinets": [
            {
                "device": "wifi1",
                "opmode": "ap",
                "band": {"a": True},
                "networks": [network],
            }
        ]
    }


def profile(**bands):
    return SimpleNamespace(
        bands={"0": bands.get("band0", False), "1": bands.get("band1", False)}
    )


async def test_the_names_and_hidden_flags_that_changed_are_read_from_the_staged_list():
    changes = parse_changes(
        page(
            ("wireless.wifi1_ssid_3.ssid", "guest"),
            ("wireless.wifi0_ssid_3.ssid", "guest"),
            ("wireless.wifi1_ssid_3.hidden", "0"),
            ("wireless.wifi1_ssid_2.hidden", "1"),
            ("wireless.wifi1_ssid_3.key", "hunter2-secret"),
            ("wireless.wifi1_ssid_1.disabled", "1"),
        )
    )
    assert expected_names(changes) == {"wifi1_ssid_3": "guest", "wifi0_ssid_3": "guest"}
    assert expected_hidden(changes) == {"3": False, "2": True}
    assert "hunter2" not in repr(expected_names(changes)) + repr(
        expected_hidden(changes)
    )
    assert expected_names([]) == {} and expected_hidden([]) == {}


async def test_a_rename_is_confirmed_only_when_the_running_name_follows_ignoring_case():
    client = logged_in(
        [
            response(named_overview("wifi1_ssid_3", "OldName")),
            response(named_overview("wifi1_ssid_3", "Guest")),
        ]
    )
    live = await client._confirm_runtime({}, {"wifi1_ssid_3": "guest"})
    assert live == {"wifi1_ssid_3"}
    assert (
        len(paths(client)) == 2
    )  # the first read still showed the old name, so it waited


async def test_a_rename_that_never_shows_up_is_reported(monkeypatch):
    monkeypatch.setattr(client_wax214, "APPLY_CONFIRM_TIMEOUT", 0.05)
    client = logged_in([])
    client._session.get.side_effect = lambda *a, **k: response(
        named_overview("wifi1_ssid_3", "OldName")
    )
    with pytest.raises(ValueError, match="running state did not follow"):
        await client._confirm_runtime({}, {"wifi1_ssid_3": "guest"})


async def test_a_renamed_profile_that_is_switched_off_has_no_running_name_to_check():
    client = logged_in([response(overview("wifi1_ssid_1"))])
    client.ssid_config = {3: profile()}  # both bands off in the saved configuration
    assert await client._confirm_runtime({}, {"wifi1_ssid_3": "guest"}) == {
        "wifi1_ssid_1"
    }
    assert len(paths(client)) == 1  # nothing to wait for


async def test_a_renamed_profile_that_should_be_on_is_waited_for(monkeypatch):
    monkeypatch.setattr(client_wax214, "APPLY_CONFIRM_TIMEOUT", 0.05)
    client = logged_in([])
    client._session.get.side_effect = lambda *a, **k: response(overview("wifi1_ssid_1"))
    client.ssid_config = {
        3: profile(band1=True)
    }  # 5 GHz is on, yet the network is not up
    with pytest.raises(ValueError, match="running state did not follow"):
        await client._confirm_runtime({}, {"wifi1_ssid_3": "guest"})


async def test_a_profile_switched_on_by_the_same_apply_is_waited_for_even_if_the_cache_says_off(
    monkeypatch,
):
    monkeypatch.setattr(client_wax214, "APPLY_CONFIRM_TIMEOUT", 0.05)
    client = logged_in([])
    client._session.get.side_effect = lambda *a, **k: response(overview("wifi1_ssid_1"))
    client.ssid_config = {3: profile()}
    with pytest.raises(ValueError, match="running state did not follow"):
        await client._confirm_runtime({"wifi1_ssid_3": True}, {"wifi1_ssid_3": "guest"})


async def test_a_full_apply_with_a_rename_waits_for_the_new_name():
    changes = page(("wireless.wifi1_ssid_3.ssid", "guest"))
    client = logged_in(
        [
            response("1"),
            response(changes),
            response(""),
            response(reply_for("wireless")),
            response("OK"),
            response("finish"),
            response(named_overview("wifi1_ssid_3", "test")),
            response(named_overview("wifi1_ssid_3", "Guest")),
        ]
    )
    client.ssid_config = {3: profile(band1=True)}
    await client.async_apply_changes(shown(changes))
    assert client.inactive_commit is None
    assert paths(client).count(f"{BASE}/admin/status/overview?status=1") == 2


async def test_the_saved_record_keeps_what_was_expected_so_an_activation_can_check_it_too():
    staged = page(
        ("wireless.wifi1_ssid_3.ssid", "guest"), ("wireless.wifi1_ssid_3.hidden", "0")
    )
    client = logged_in(
        [response("2"), response(staged), response(""), response(reply_for("firewall"))]
    )
    with pytest.raises(ValueError, match="unexpected restart"):
        await client.async_apply_changes(shown(staged))
    assert client.inactive_commit["names"] == {
        "wifi1_ssid_3": "guest"
    } and client.inactive_commit["hidden"] == {"3": False}


async def test_activating_checks_the_name_and_the_hidden_flag_that_were_expected():
    client = logged_in(
        [
            response("0"),
            response("OK"),
            response("finish"),
            response(named_overview("wifi1_ssid_3", "guest")),
            response(dialog_page(number=3, hidden="0")),
        ]
    )
    client.ssid_config = {3: profile(band1=True)}
    client.inactive_commit = {
        "services": "wireless",
        "expected": {},
        "names": {"wifi1_ssid_3": "guest"},
        "hidden": {"3": False},
    }
    await client.async_activate_commit()
    assert client.inactive_commit is None


async def test_a_hidden_flag_that_is_not_as_requested_is_reported_and_keeps_the_reminder():
    staged = page(("wireless.wifi1_ssid_3.hidden", "0"))
    client = logged_in(
        [
            response("1"),
            response(staged),
            response(""),
            response(reply_for("wireless")),
            response("OK"),
            response("finish"),
            response(overview("wifi1_ssid_1")),
            response(dialog_page(number=3, hidden="1")),
        ]
    )
    client.ssid_config = {3: profile(band1=True)}
    with pytest.raises(ValueError, match="visibility is not as requested"):
        await client.async_apply_changes(shown(staged))
    assert client.inactive_commit is not None


@pytest.mark.parametrize(
    "gets,config",
    [
        ([response(status=500)], {3: profile()}),  # page cannot be read
        (
            [response("<html>no radios here</html>")],
            {3: profile()},
        ),  # page not understood
        ([], {}),  # unknown profile: nothing is read
    ],
)
async def test_a_hidden_flag_that_cannot_be_read_back_is_skipped_not_failed(
    gets, config
):
    client = logged_in(gets)
    client.ssid_config = config
    await client._verify_hidden({"3": False})


async def test_nothing_is_read_when_no_hidden_flag_changed():
    client = logged_in([])
    client.ssid_config = {3: profile()}
    await client._verify_hidden({})
    await client._verify_hidden(None)
    client._session.get.assert_not_called()


# -- hard cases: a lost commit reply, a session that ends while waiting, a poll that fails ---------------

from unittest.mock import AsyncMock

from custom_components.netgear_wax.client_wax220 import _SessionExpired  # noqa: E402


async def test_a_commit_that_the_ap_never_accepted_leaves_no_reminder():
    client = logged_in(
        [
            response("3"),
            response(CHANGES_PAGE),
            response(""),
            aiohttp.ClientConnectionError(),
            response("3"),
            response(CHANGES_PAGE),
        ]
    )
    with pytest.raises(aiohttp.ClientError, match="management request failed"):
        await client.async_apply_changes(shown())
    assert client.inactive_commit is None  # the changes are still waiting, as they were


@pytest.mark.parametrize("error", [aiohttp.ClientConnectionError(), TimeoutError()])
async def test_an_unreadable_list_after_a_lost_reply_is_treated_as_committed(error):
    client = logged_in(
        [
            response("3"),
            response(CHANGES_PAGE),
            response(""),
            error,
            aiohttp.ClientConnectionError(),
        ]
    )
    with pytest.raises(ValueError, match="reply was lost"):
        await client.async_apply_changes(shown())
    assert (
        client.inactive_commit is not None
    )  # a reminder that can be cleared beats a forgotten commit


async def test_a_session_that_ends_while_waiting_for_the_restart_is_renewed_and_the_restart_is_not_resent():
    client = logged_in(
        [
            response("3"),
            response(CHANGES_PAGE),
            response(""),
            response(REPLY_WITH_STEP),
            response("ok"),
            response(status=403),
            response("finish"),
            response(overview("wifi0_ssid_2", "wifi1_ssid_1")),
        ]
    )
    client.async_login = AsyncMock()
    live = await client.async_apply_changes(shown())
    assert live == {"wifi0_ssid_2", "wifi1_ssid_1"}
    client.async_login.assert_awaited_once()  # one fresh login
    assert sum("servicectl/restart" in path for path in paths(client)) == 1


async def test_a_session_that_ends_again_straight_after_a_new_login_is_still_reported_as_an_error():
    client = logged_in(
        [
            response("3"),
            response(CHANGES_PAGE),
            response(""),
            response(REPLY_WITH_STEP),
            response("ok"),
            response(status=403),
            response(status=403),
        ]
    )
    client.async_login = AsyncMock()
    with pytest.raises(ValueError, match="session ended during the apply"):
        await client.async_apply_changes(shown())
    assert client.inactive_commit is not None  # committed: the reminder stays


async def test_failed_or_unreadable_status_polls_while_confirming_are_waited_out():
    client = logged_in(
        [
            response("3"),
            response(CHANGES_PAGE),
            response(""),
            response(REPLY_WITH_STEP),
            response("ok"),
            response("finish"),
            aiohttp.ClientConnectionError(),
            response("<html>not json</html>"),
            response(overview("wifi0_ssid_2", "wifi1_ssid_1")),
        ]
    )
    assert await client.async_apply_changes(shown()) == {"wifi0_ssid_2", "wifi1_ssid_1"}


async def test_a_list_that_differs_in_content_although_the_count_matches_is_never_applied():
    client = logged_in([response("3"), response(CHANGES_PAGE)])
    staged = {
        ("wireless.wifi1_ssid_3.disabled", "1"),
        ("wireless.wifi1.ath_count", "1"),
        ("dhcp.guest.ignore", "0"),
    }  # one value differs
    with pytest.raises(ValueError, match="not the ones that were staged"):
        await client.async_apply_changes(staged)
    assert not any("saveapply" in path for path in paths(client))


async def test_the_exact_list_that_was_staged_is_applied():
    client = logged_in(
        [
            response("3"),
            response(CHANGES_PAGE),
            response(""),
            response(REPLY_WITH_STEP),
            response("ok"),
            response("finish"),
            response(overview("wifi0_ssid_2", "wifi1_ssid_1")),
        ]
    )
    assert await client.async_apply_changes(shown())


async def test_a_verification_read_whose_session_ended_logs_in_once_more_and_a_failing_login_only_skips_it():
    client = logged_in([])
    client.async_login = AsyncMock()
    answers = [_SessionExpired(), True]

    async def read_state(key):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    await client._verify_setting({3: True}, read_state, "x")
    assert client.async_login.await_count == 1
    client.async_login = AsyncMock(side_effect=ValueError("busy"))
    answers[:] = [_SessionExpired()]
    await client._verify_setting({3: True}, read_state, "x")  # skipped, not an error


@pytest.mark.parametrize(
    "bad",
    [
        {"error": "unavailable"},
        {"wifinets": None},
        {"wifinets": [{}]},
        {"wifinets": [{"device": "wifi0", "opmode": "ap", "networks": [{}]}]},
    ],
)
async def test_malformed_status_cannot_confirm_disabled_networks(bad, monkeypatch):
    import json

    client = logged_in([])
    client.inactive_commit = {"services": "dhcp,wireless"}
    client._patient_request = AsyncMock(return_value=json.dumps(bad))
    monkeypatch.setattr(client_wax214, "APPLY_CONFIRM_TIMEOUT", 0.01)
    with pytest.raises(ValueError, match="running state did not follow"):
        await client._confirm_runtime({"wifi0_ssid_1": False})
    assert client.inactive_commit is not None
