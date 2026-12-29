"""Original WAX214: the transmit power scale of each radio (Full / Half / Quarter), mocked AP."""

import asyncio

import pytest

from custom_components.netgear_wax import client_wax214
from custom_components.netgear_wax.wax_pending import expected_scale, parse_changes
from custom_components.netgear_wax.wax_ssid import (
    POWER_SCALES,
    flag_form,
    parse_power_scale,
    parse_ssid_config,
    scale_delta_ok,
    scale_form,
)
from tests.test_wax214 import response
from tests.test_wax214_apply import BASE, paths
from tests.test_wax214_ssid_staging import AP, logged_in
from tests.test_wax_pending import page

pytestmark = pytest.mark.asyncio


def scale_page(device="wifi0", selected="0", extra=""):
    """The part of network/wifi_device?device=... that holds the radio's transmit power scale."""
    options = "".join(
        f'<option value="{value}"{" selected" if value == selected else ""}>{label}</option>'
        for value, label in POWER_SCALES.items()
    )
    return f'<table><tr name="transmitpowerscale"><td><select name="cbid.wireless.{device}.tpscale">{options}</select></td></tr>{extra}</table>'


REAL_SLEEP = asyncio.sleep


@pytest.fixture(autouse=True)
def fast_sleep(monkeypatch):
    async def instant(delay=0, *args):
        await REAL_SLEEP(0)

    monkeypatch.setattr(client_wax214.asyncio, "sleep", instant)


# -- reading the current value -----------------------------------------------------------------


@pytest.mark.parametrize("selected,expected", [("0", "0"), ("1", "1"), ("2", "2")])
async def test_the_selected_option_is_the_current_scale(selected, expected):
    assert parse_power_scale(scale_page(selected=selected), "wifi0") == expected


async def test_a_page_without_a_marked_option_reads_as_the_first_option():
    assert parse_power_scale(scale_page(selected="none"), "wifi0") == "0"


@pytest.mark.parametrize(
    "document,device",
    [
        (scale_page(), "wifi2"),
        (scale_page(device="wifi1"), "wifi0"),
        ("<html>nothing</html>", "wifi0"),
        (None, "wifi0"),
        (5, "wifi0"),
        (scale_page() + scale_page(), "wifi0"),  # two fields: not understood
        (
            scale_page().replace('<option value="2">', '<option value="7" selected>'),
            "wifi0",
        ),  # a marked option with an unknown value
        (
            '<input name="cbid.wireless.wifi0.tpscale" value="1">',
            "wifi0",
        ),  # not a select
    ],
)
async def test_a_page_that_is_not_understood_gives_none(document, device):
    assert parse_power_scale(document, device) is None


# -- the request body and the exact-change check ------------------------------------------------


async def test_the_body_is_the_complete_unchanged_flag_set_plus_the_scale():
    slots = parse_ssid_config(AP)
    form = scale_form(slots, "wifi1", "1")
    expected = flag_form(slots, min(slots), "0", slots[min(slots)].bands["0"])
    assert form == {**expected, "cbid.wireless.wifi1.tpscale": "1"}
    assert sum(1 for key in form if key.endswith(".tpscale")) == 1


@pytest.mark.parametrize(
    "device,scale",
    [("wifi2", "1"), ("wifi0", "3"), ("wifi0", ""), ("", "0"), ("wifi0", 1)],
)
async def test_an_unknown_radio_or_scale_builds_nothing(device, scale):
    with pytest.raises(ValueError):
        scale_form(parse_ssid_config(AP), device, scale)


async def test_without_profiles_nothing_is_built():
    with pytest.raises(ValueError):
        scale_form({}, "wifi0", "1")


def changes(*entries):
    return parse_changes(page(*entries))


async def test_only_the_radios_own_option_may_appear():
    assert scale_delta_ok([], changes(("wireless.wifi0.tpscale", "1")), "wifi0", "1")


@pytest.mark.parametrize(
    "after",
    [
        (("wireless.wifi0.tpscale", "2"),),  # wrong value
        (
            ("wireless.wifi0.tpscale", "1"),
            ("wireless.wifi1_ssid_1.disabled", "1"),
        ),  # collateral change
        (("wireless.wifi1.tpscale", "1"),),  # the other radio
        (),  # nothing staged at all
    ],
)
async def test_anything_else_is_refused(after):
    assert not scale_delta_ok([], changes(*after), "wifi0", "1")


async def test_staging_the_saved_value_again_removes_the_option_and_is_accepted_when_replacing_a_staged_one():
    assert scale_delta_ok(changes(("wireless.wifi0.tpscale", "1")), [], "wifi0", "0")


async def test_earlier_changes_must_stay_exactly_as_they_were():
    earlier = changes(("wireless.wifi1_ssid_2.hidden", "1"))
    assert scale_delta_ok(
        earlier,
        changes(("wireless.wifi1_ssid_2.hidden", "1"), ("wireless.wifi0.tpscale", "1")),
        "wifi0",
        "1",
    )
    assert not scale_delta_ok(
        earlier,
        changes(("wireless.wifi1_ssid_2.hidden", "0"), ("wireless.wifi0.tpscale", "1")),
        "wifi0",
        "1",
    )
    assert not scale_delta_ok(
        earlier, changes(("wireless.wifi0.tpscale", "1")), "wifi0", "1"
    )


# -- plain words -------------------------------------------------------------------------------


async def test_the_expected_scales_come_from_the_staged_list():
    assert expected_scale(
        changes(
            ("wireless.wifi0.tpscale", "1"),
            ("wireless.wifi1.tpscale", "0"),
            ("wireless.wifi0.tpscale_other", "2"),
            ("wireless.wifi1_ssid_1.disabled", "1"),
        )
    ) == {"wifi0": "1", "wifi1": "0"}
    assert (
        expected_scale(changes(("wireless.wifi0.tpscale", "9"))) == {}
        and expected_scale([]) == {}
    )


# -- staging through the client ------------------------------------------------------------------

HALF = page(("wireless.wifi0.tpscale", "1"))


async def test_staging_a_scale_posts_the_verified_body_and_checks_the_result():
    client = logged_in(
        [
            response(AP),
            response(scale_page("wifi0", "0")),
            response("0"),
            response(""),
            response("1"),
            response(HALF),
            response(AP),
        ],
        [response("")],
    )
    await client._stage_power_scale("wifi0", "1")
    assert client._session.post.call_args.kwargs["data"] == scale_form(
        parse_ssid_config(AP), "wifi0", "1"
    )
    assert (
        client._session.post.call_args.args[0].path
        == f"{BASE}/admin/network/wireless_device"
    )
    assert paths(client)[1] == f"{BASE}/admin/network/wifi_device?device=wifi0"
    assert ("wireless.wifi0.tpscale", "1") in client._our_changes


async def test_a_scale_the_configuration_already_has_is_not_sent_again():
    client = logged_in([response(AP), response(scale_page("wifi1", "2"))])
    await client._stage_power_scale("wifi1", "2")
    client._session.post.assert_not_called()


@pytest.mark.parametrize("device,scale", [("wifi2", "1"), ("wifi0", "5")])
async def test_an_invalid_radio_or_scale_sends_nothing(device, scale):
    client = logged_in([response(AP)])
    with pytest.raises(ValueError):
        await client._stage_power_scale(device, scale)
    client._session.post.assert_not_called()


async def test_an_unreadable_current_scale_stops_before_anything_is_sent():
    client = logged_in([response(AP), response("<html>nothing</html>")])
    with pytest.raises(ValueError, match="could not be read"):
        await client._stage_power_scale("wifi0", "1")
    client._session.post.assert_not_called()


async def test_a_scale_never_mixes_with_changes_home_assistant_did_not_stage():
    client = logged_in(
        [
            response(AP),
            response(scale_page()),
            response("1"),
            response(page(("wireless.wifi1_ssid_2.hidden", "1"))),
        ]
    )
    with pytest.raises(ValueError, match="did not stage"):
        await client._stage_power_scale("wifi0", "1")
    client._session.post.assert_not_called()


async def test_a_surprising_result_on_a_clean_access_point_requires_manual_review():
    surprise = page(
        ("wireless.wifi0.tpscale", "1"), ("wireless.wifi1_ssid_1.disabled", "1")
    )
    client = logged_in(
        [
            response(AP),
            response(scale_page()),
            response("0"),
            response(""),
            response("2"),
            response(surprise),
            response(""),
            response(""),
        ],
        [response("")],
    )
    with pytest.raises(ValueError, match="review pending changes"):
        await client._stage_power_scale("wifi0", "1")
    assert not any("revert" in path for path in paths(client))
    assert not client._our_changes


# -- reading it back after an apply --------------------------------------------------------------


async def test_the_saved_scale_is_checked_after_an_apply_and_a_mismatch_keeps_the_reminder():
    from tests.test_wax214_apply import reply_for, shown

    client = logged_in(
        [
            response("1"),
            response(HALF),
            response(""),
            response(reply_for("wireless")),
            response("OK"),
            response("finish"),
            response({"wifinets": []}),
            response(scale_page("wifi0", "0")),
        ]
    )
    with pytest.raises(ValueError, match="transmit power scale is not as requested"):
        await client.async_apply_changes(shown(HALF))
    assert client.inactive_commit is not None and client.inactive_commit["scale"] == {
        "wifi0": "1"
    }


async def test_a_matching_scale_after_an_apply_finishes_cleanly():
    from tests.test_wax214_apply import reply_for, shown

    client = logged_in(
        [
            response("1"),
            response(HALF),
            response(""),
            response(reply_for("wireless")),
            response("OK"),
            response("finish"),
            response({"wifinets": []}),
            response(scale_page("wifi0", "1")),
        ]
    )
    await client.async_apply_changes(shown(HALF))
    assert client.inactive_commit is None


@pytest.mark.parametrize(
    "gets", [[response(status=500)], [response("<html>nothing</html>")]]
)
async def test_a_scale_that_cannot_be_read_back_is_skipped_not_failed(gets):
    client = logged_in(gets)
    await client._verify_power_scale({"wifi0": "1"})


async def test_nothing_is_read_when_no_scale_changed():
    client = logged_in([])
    await client._verify_power_scale({})
    await client._verify_power_scale(None)
    client._session.get.assert_not_called()
