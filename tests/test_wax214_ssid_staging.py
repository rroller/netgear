"""Original WAX214: staging SSID changes (on or off, name, hidden flag, password) through the client (mocked AP)."""

import pytest

from custom_components.netgear_wax.wax_ssid import flag_form, parse_ssid_config
from tests.test_wax214 import STOK, make_client, response
from tests.test_wax214_apply import BASE, paths
from tests.test_wax_pending import GUEST_OFF, page
from tests.test_wax_ssid import AP, ssid_page

pytestmark = pytest.mark.asyncio

AP_GUEST_OFF = ssid_page(
    ("HomeNet-1", False, False, True),
    ("HomeNet-2", False, True, False),
    ("NETGEAR123456_3", True, False, False),
    ("NETGEAR123456_4", False, False, False),
)
CHANGES = page(*GUEST_OFF)
WIRELESS = f"{BASE}/admin/network/wireless_device"


def logged_in(gets, posts=()):
    client = make_client(gets, posts)
    client._logged_in, client._stok = True, STOK
    return client


async def test_switching_the_guest_ssid_off_posts_the_verified_body_and_checks_the_result():
    client = logged_in(
        [
            response(AP),
            response("0"),
            response(""),
            response("3"),
            response(CHANGES),
            response(AP_GUEST_OFF),
        ],
        [response("")],
    )
    await client._stage_ssid(3, "1", False)
    post = client._session.post.call_args
    assert post.args[0].path == f"{BASE}/admin/network/wireless_device"
    assert post.kwargs["data"] == flag_form(parse_ssid_config(AP), 3, "1", False)
    assert paths(client) == [
        WIRELESS,
        f"{BASE}/admin/uci/changes_amount",
        f"{BASE}/admin/system/ajax_setCsrf",
        f"{BASE}/admin/uci/changes_amount",
        f"{BASE}/admin/uci/changes",
    ]
    assert ("wireless.wifi1_ssid_3.disabled", "1") in client._our_changes


async def test_a_change_the_configuration_already_has_is_not_sent_again():
    client = logged_in([response(AP)])
    await client._stage_ssid(3, "1", True)
    client._session.post.assert_not_called()
    assert paths(client) == [f"{BASE}/admin/network/wireless_device"]


@pytest.mark.parametrize("number,band", [(0, "1"), (5, "1"), (3, "2")])
async def test_an_unknown_profile_or_band_sends_nothing(number, band):
    client = logged_in([response(AP)])
    with pytest.raises(ValueError, match="Unknown"):
        await client._stage_ssid(number, band, False)
    client._session.post.assert_not_called()


async def test_changes_that_home_assistant_did_not_stage_are_never_mixed_with_new_ones():
    other = page(("wireless.wifi1_ssid_2.hidden", "1"))
    client = logged_in([response(AP), response("1"), response(other)])
    with pytest.raises(ValueError, match="did not stage"):
        await client._stage_ssid(3, "1", False)
    client._session.post.assert_not_called()


async def test_changes_that_this_integration_staged_earlier_may_be_stacked():
    earlier = page(("wireless.wifi1_ssid_2.hidden", "1"))
    both = page(("wireless.wifi1_ssid_2.hidden", "1"), *GUEST_OFF)
    client = logged_in(
        [
            response(AP),
            response("1"),
            response(earlier),
            response(""),
            response("4"),
            response(both),
            response(AP_GUEST_OFF),
        ],
        [response("")],
    )
    client._our_changes = {("wireless.wifi1_ssid_2.hidden", "1")}
    await client._stage_ssid(3, "1", False)
    assert len(client._our_changes) == 4
    assert ("wireless.wifi1_ssid_2.hidden", "1") in client._our_changes and (
        "dhcp.guest.ignore",
        "1",
    ) in client._our_changes


async def test_a_surprising_result_on_a_clean_access_point_requires_manual_review():
    """The partial request that once also switched the main networks off must not trigger a global revert of potentially concurrent changes."""
    surprise = page(*GUEST_OFF, ("wireless.wifi1_ssid_1.disabled", "1"))
    client = logged_in(
        [
            response(AP),
            response("0"),
            response(""),
            response("4"),
            response(surprise),
            response(""),
            response(""),
        ],
        [response("")],
    )
    with pytest.raises(ValueError, match="review pending changes"):
        await client._stage_ssid(3, "1", False)
    assert not any("revert" in path for path in paths(client))
    assert not client._our_changes


async def test_a_surprising_result_on_top_of_earlier_changes_is_reported_but_not_reverted():
    earlier = page(("wireless.wifi1_ssid_2.hidden", "1"))
    surprise = page(
        ("wireless.wifi1_ssid_2.hidden", "1"),
        *GUEST_OFF,
        ("wireless.wifi1_ssid_1.disabled", "1"),
    )
    client = logged_in(
        [
            response(AP),
            response("1"),
            response(earlier),
            response(""),
            response("5"),
            response(surprise),
        ],
        [response("")],
    )
    client._our_changes = {("wireless.wifi1_ssid_2.hidden", "1")}
    with pytest.raises(ValueError, match="exactly the requested change") as caught:
        await client._stage_ssid(3, "1", False)
    assert "discarded" not in str(caught.value)
    assert not any("revert" in path for path in paths(client))


async def test_an_unreadable_wireless_page_is_an_error_and_nothing_is_sent():
    client = logged_in([response("<html>unexpected</html>")])
    with pytest.raises(ValueError, match="could not be read"):
        await client._stage_ssid(3, "1", False)
    client._session.post.assert_not_called()


# -- renaming through the client ---------------------------------------------------------------

RENAMED = ssid_page(
    ("HomeNet-1", False, False, True),
    ("HomeNet-2", False, True, False),
    ("NewName", True, False, True),
    ("NETGEAR123456_4", False, False, False),
)
RENAME_CHANGES = page(
    ("wireless.wifi0_ssid_3.ssid", "newname"), ("wireless.wifi1_ssid_3.ssid", "newname")
)


async def test_renaming_posts_the_verified_body_and_checks_the_result():
    from custom_components.netgear_wax.wax_ssid import rename_form

    client = logged_in(
        [
            response(AP),
            response("0"),
            response(""),
            response("2"),
            response(RENAME_CHANGES),
            response(RENAMED),
        ],
        [response("")],
    )
    await client._stage_ssid_name(3, "NewName")
    assert client._session.post.call_args.kwargs["data"] == rename_form(
        parse_ssid_config(AP), 3, "NewName"
    )
    assert paths(client) == [
        WIRELESS,
        f"{BASE}/admin/uci/changes_amount",
        f"{BASE}/admin/system/ajax_setCsrf",
        f"{BASE}/admin/uci/changes_amount",
        f"{BASE}/admin/uci/changes",
    ]
    assert ("wireless.wifi1_ssid_3.ssid", "newname") in client._our_changes


async def test_a_name_the_configuration_already_has_is_not_sent_again():
    client = logged_in([response(AP)])
    await client._stage_ssid_name(3, "NETGEAR123456_3")
    client._session.post.assert_not_called()
    assert paths(client) == [WIRELESS]


@pytest.mark.parametrize("number,name", [(3, ""), (3, " x"), (3, "x" * 33), (9, "ok")])
async def test_an_invalid_name_or_profile_sends_nothing(number, name):
    client = logged_in([response(AP)])
    with pytest.raises(ValueError):
        await client._stage_ssid_name(number, name)
    client._session.post.assert_not_called()


async def test_a_rename_never_mixes_with_changes_home_assistant_did_not_stage():
    client = logged_in(
        [
            response(AP),
            response("1"),
            response(page(("wireless.wifi1_ssid_2.hidden", "1"))),
        ]
    )
    with pytest.raises(ValueError, match="did not stage"):
        await client._stage_ssid_name(3, "NewName")
    client._session.post.assert_not_called()


async def test_a_surprising_result_of_a_rename_on_a_clean_access_point_requires_manual_review():
    surprise = page(
        ("wireless.wifi0_ssid_3.ssid", "newname"),
        ("wireless.wifi1_ssid_3.ssid", "newname"),
        ("wireless.wifi1_ssid_1.disabled", "1"),
    )
    client = logged_in(
        [
            response(AP),
            response("0"),
            response(""),
            response("3"),
            response(surprise),
            response(""),
            response(""),
        ],
        [response("")],
    )
    with pytest.raises(ValueError, match="review pending changes"):
        await client._stage_ssid_name(3, "NewName")
    assert not any("revert" in path for path in paths(client))
    assert not client._our_changes


# -- hide the name through the client -------------------------------------------------------------

from tests.test_wax_ssid import dialog_page  # noqa: E402

DIALOG = f"{BASE}/admin/network/wifi_Encryption_Combined?netId=wifi0.network3"
HIDDEN_CHANGES = page(
    ("wireless.wifi0_ssid_3.hidden", "1"), ("wireless.wifi1_ssid_3.hidden", "1")
)


async def test_hiding_posts_the_verified_body_and_checks_the_result():
    from custom_components.netgear_wax.wax_ssid import hide_form

    client = logged_in(
        [
            response(AP),
            response(dialog_page(hidden="0")),
            response("0"),
            response(""),
            response("2"),
            response(HIDDEN_CHANGES),
            response(AP),
        ],
        [response("")],
    )
    await client._stage_ssid_hidden(3, True)
    assert client._session.post.call_args.kwargs["data"] == hide_form(
        parse_ssid_config(AP), 3, True
    )
    assert paths(client) == [
        WIRELESS,
        DIALOG,
        f"{BASE}/admin/uci/changes_amount",
        f"{BASE}/admin/system/ajax_setCsrf",
        f"{BASE}/admin/uci/changes_amount",
        f"{BASE}/admin/uci/changes",
    ]


async def test_a_hidden_state_that_is_already_set_is_not_sent_again():
    client = logged_in([response(AP), response(dialog_page(hidden="1"))])
    await client._stage_ssid_hidden(3, True)
    client._session.post.assert_not_called()


async def test_an_unreadable_dialog_sends_nothing_when_hiding():
    client = logged_in([response(AP), response("<html>unexpected</html>")])
    with pytest.raises(ValueError, match="could not be read"):
        await client._stage_ssid_hidden(3, True)
    client._session.post.assert_not_called()


async def test_hiding_never_mixes_with_changes_home_assistant_did_not_stage():
    other = page(("wireless.wifi1_ssid_2.hidden", "1"))
    client = logged_in(
        [response(AP), response(dialog_page()), response("1"), response(other)]
    )
    with pytest.raises(ValueError, match="did not stage"):
        await client._stage_ssid_hidden(3, True)
    client._session.post.assert_not_called()


async def test_a_surprising_result_of_hiding_on_a_clean_access_point_requires_manual_review():
    surprise = page(
        ("wireless.wifi0_ssid_3.hidden", "1"),
        ("wireless.wifi1_ssid_3.hidden", "1"),
        ("wireless.wifi1_ssid_1.disabled", "1"),
    )
    client = logged_in(
        [
            response(AP),
            response(dialog_page()),
            response("0"),
            response(""),
            response("3"),
            response(surprise),
            response(""),
            response(""),
        ],
        [response("")],
    )
    with pytest.raises(ValueError, match="review pending changes"):
        await client._stage_ssid_hidden(3, True)
    assert not any("revert" in path for path in paths(client))


# -- the password through the client --------------------------------------------------------------

SECRET = "hunter2-secret"
KEY_CHANGES = page(
    *[
        (f"wireless.wifi{b}_ssid_3.{o}", SECRET)
        for b in "01"
        for o in ("key", "sae_password")
    ]
)


async def test_changing_the_password_posts_the_verified_body_and_never_leaks_it():
    from custom_components.netgear_wax.wax_ssid import password_form

    client = logged_in(
        [
            response(AP),
            response(dialog_page(mode="psk2")),
            response("0"),
            response(""),
            response("4"),
            response(KEY_CHANGES),
            response(AP),
        ],
        [response("")],
    )
    await client._stage_ssid_password(3, "Passw0rd!x")
    data = client._session.post.call_args.kwargs["data"]
    assert data == password_form(parse_ssid_config(AP), 3, "psk2", "Passw0rd!x")
    assert data["cbid.wireless.wifi0_ssid_3.encryption"] == "psk2+ccmp"
    # the staged list never keeps the value: it is dropped at parse time
    assert SECRET not in repr(client._our_changes)


@pytest.mark.parametrize("mode", ["sae-mixed", "psk-mixed", "none"])
async def test_a_network_that_is_not_wpa2_is_refused_before_anything_is_sent(mode):
    client = logged_in([response(AP), response(dialog_page(mode=mode))])
    with pytest.raises(ValueError, match="WPA2") as caught:
        await client._stage_ssid_password(3, "Passw0rd!x")
    client._session.post.assert_not_called()
    assert "Passw0rd" not in str(caught.value)


@pytest.mark.parametrize("password", ["short", "", "tab\tpass1"])
async def test_an_invalid_password_is_refused_before_anything_is_sent_and_is_not_echoed(
    password,
):
    client = logged_in([response(AP), response(dialog_page())])
    with pytest.raises(ValueError) as caught:
        await client._stage_ssid_password(3, password)
    client._session.post.assert_not_called()
    assert password == "" or password not in str(caught.value)


async def test_the_six_collateral_changes_seen_with_an_un_normalised_body_are_refused_for_manual_review():
    collateral = page(
        *[
            (f"wireless.wifi{b}_ssid_3.{o}", v)
            for b in "01"
            for o, v in (
                ("encryption", "psk2"),
                ("ieee80211w", "0"),
                ("security", "psk2"),
            )
        ]
    )
    client = logged_in(
        [
            response(AP),
            response(dialog_page()),
            response("0"),
            response(""),
            response("6"),
            response(collateral),
            response(""),
            response(""),
        ],
        [response("")],
    )
    with pytest.raises(ValueError, match="review pending changes"):
        await client._stage_ssid_password(3, "Passw0rd!x")
    assert not any("revert" in path for path in paths(client))


async def test_the_password_never_appears_in_the_request_path_or_in_an_error_chain():
    client = logged_in(
        [
            response(AP),
            response(dialog_page()),
            response("0"),
            response(""),
            response("0"),
            response("0"),
            response(""),
            response(""),
        ],
        [response("")],
    )
    with pytest.raises(ValueError) as caught:
        await client._stage_ssid_password(
            3, "Passw0rd!x"
        )  # nothing staged: the AP did not take it
    chain, error = [], caught.value
    while error is not None:
        chain.append(str(error))
        error = error.__cause__ or error.__context__
    assert not any("Passw0rd" in text for text in chain)
    assert not any("Passw0rd" in path for path in paths(client))
