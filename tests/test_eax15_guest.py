"""EAX15 guest-network save; the field list is what the stock page serialized for a WPA2 guest network."""

import json
from http.cookies import SimpleCookie
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qsl

import pytest

from custom_components.netgear_wax.client_eax15 import NetgearEax15Client
from custom_components.netgear_wax.eax15_guest import (
    GuestFormError,
    build_post,
    guest_enabled,
    parse_page,
)

pytestmark = pytest.mark.asyncio

# The 78 names, in order, that the stock page posted (captured without sending it).
STOCK_NAMES = (
    "submit_flag wifi2GHzSSID wifiAPMode wifiSSIDBroadcast wifiAllowGuest wifiSecOptions wifiWEPAuthType "
    "wifiWEPEncrStr wifi2GHzKeyNum wifiWEPKey1 wifiWEPKey2 wifiWEPKey3 wifiWEPKey4 wifi2GHzPassword "
    "wifi5GHzSSID wifiAPMode5g wifiSSIDBroadcast5g wifiAllowGuest5g wifiPwd5g wifiSecOptions5g wifiWEPAuthType5g "
    "wifiWEPEncrStr5g wifi5GHzKeyNum wifiWEPKey5g1 wifiWEPKey5g2 wifiWEPKey5g3 wifiWEPKey5g4 wifi5GHzPassword "
    "wifi5GHzSSID2 wifiAPMode5g2 wifiSSIDBroadcast5g2 wifiAllowGuest5g2 wifiPwd5g2 wifiSecOptions5g2 "
    "wifiWEPAuthType5g2 wifiWEPEncrStr5g2 wifi5GHzKeyNum2 wifiWEPKey5g12 wifiWEPKey5g22 wifiWEPKey5g32 "
    "wifiWEPKey5g42 wifi5GHzPassword2 "
    "enable_ap ssid ssid_bc sec_type wep_auth wep_enc wep_key_no key1 key2 key3 key4 passphrase verify_pwd "
    "enable_ap_5g ssid_5g ssid_bc_5g sec_type_5g wep_auth_5g wep_enc_5g wep_key_no_5g key5g1 key5g2 key5g3 key5g4 "
    "passphrase_5g verify_pwd_5g "
    "ssid_5g2 sec_type_5g2 wep_auth_5g2 wep_enc_5g2 wep_key_no_5g2 key5g12 key5g22 key5g32 key5g42 passphrase_5g2"
).split()


def page(
    ap="1",
    ap5="1",
    sec="6",
    sec5="6",
    ssid="Guest&#95;EXT",
    password="guestpass",
    extra="",
):
    return f"""<html><form id="guestNetworkForm" method="post" action="/wifi.cgi?/guestNetwork.htm timestamp=774311781"></form>
<script>
var confMode = "2", sta_5g = "2", have_wireless_an2 = "0";
var SSID = $.xss_replace("{ssid}"); var password = $.xss_replace("{password}");
var APEnable = "{ap}", broadcast = "1", security = "{sec}", authType = "", encrLen = "", keyNum = "",
key1 = "", key2 = "", key3 = "", key4 = "", allowGuest = "0";
var SSID5g = $.xss_replace("{ssid}5"); var password5g = $.xss_replace("{password}");
var APEnable5g = "{ap5}", broadcast5g = "1", security5g = "{sec5}", keyNum5g = "",
key5g1 = "", key5g2 = "", key5g3 = "", key5g4 = "", allowGuest5g = "0";
var SSID5g2 = $.xss_replace(""); var password5g2 = $.xss_replace("");
var APEnable5g2 = "", broadcast5g2 = "", security5g2 = "", keyNum5g2 = "",
key5g12 = "", key5g22 = "", key5g32 = "", key5g42 = "", allowGuest5g2 = "";
{extra}</script></html>"""


def test_the_post_has_exactly_the_fields_the_stock_page_sends():
    _, values = parse_page(page())
    pairs = build_post(values, "2.4GHz", True)
    assert [name for name, _ in pairs] == STOCK_NAMES and len(STOCK_NAMES) == 78
    off = dict(build_post(values, "2.4GHz", False))
    assert (
        off["wifiAPMode"] == "0" and "enable_ap" not in off
    )  # only the changed flag differs
    post = dict(pairs)
    assert (
        post["wifiAPMode"] == "1"
        and post["wifiAPMode5g"] == "1"
        and post["enable_ap_5g"] == "1"
    )
    assert (
        post["wifiAPMode5g2"] == "0"
        and post["wifiSecOptions5g2"] == "1"
        and post["sec_type_5g2"] == "None"
    )
    assert post["wifiSecOptions"] == "6" and post["sec_type"] == "WPA2-PSK"
    assert (
        post["wifi5GHzSSID2"]
        == post["ssid_5g2"]
        == post["wifi5GHzSSID"]
        == "Guest_EXT5"
    )
    assert (
        post["wifi2GHzSSID"] == post["ssid"] == "Guest_EXT"
    )  # entities decoded, as the page does
    assert (
        post["wifi2GHzPassword"]
        == post["passphrase"]
        == post["verify_pwd"]
        == "guestpass"
    )
    assert (
        post["wifiWEPAuthType"] == "2"
        and post["wifiWEPEncrStr"] == "5"
        and post["wifi2GHzKeyNum"] == "1"
    )
    assert "verify_pwd_5g2" not in post and post["passphrase_5g2"] == ""


def test_the_visible_enable_flag_follows_the_hidden_one():
    _, values = parse_page(page(ap="0", ap5="0"))
    on = dict(build_post(values, "5GHz", True))
    assert on["wifiAPMode5g"] == "1" and on["enable_ap_5g"] == "1"
    assert on["wifiAPMode"] == "0" and "enable_ap" not in on


def test_page_values_are_read_and_the_action_is_taken_from_the_form():
    action, values = parse_page(page(ap="1", ap5="0"))
    assert action == "/wifi.cgi?/guestNetwork.htm%20timestamp=774311781"
    assert guest_enabled(values) == {"2.4GHz": True, "5GHz": False}


@pytest.mark.parametrize("sec", ["1", ""])
def test_a_guest_network_without_security_is_never_switched_on(sec):
    _, values = parse_page(page(ap="0", sec=sec if sec else "1"))
    with pytest.raises(GuestFormError, match="without WPA2/WPA3"):
        build_post(values, "2.4GHz", True)


def test_switching_an_open_guest_network_off_is_allowed():
    _, values = parse_page(page(ap="1", sec="1", password=""))
    assert dict(build_post(values, "2.4GHz", False))["wifiAPMode"] == "0"


@pytest.mark.parametrize(
    "sec, what", [("2", "WEP"), ("5", "WPA-PSK"), ("11", "WPA2/WPA3")]
)
def test_security_types_the_stock_save_would_rewrite_are_refused(sec, what):
    _, values = parse_page(page(sec=sec))
    with pytest.raises(GuestFormError, match=what):
        build_post(values, "5GHz", False)


@pytest.mark.parametrize(
    "name, password", [("Guest\\x", "pass"), ("Guest", "pa`ss"), ('Gu"est', "pass")]
)
def test_text_the_stock_page_escapes_is_refused_not_guessed(name, password):
    raw = page(ssid=name.replace('"', "&#34;"), password=password)
    _, values = parse_page(raw)
    with pytest.raises(GuestFormError, match="not re-saved safely"):
        build_post(values, "2.4GHz", False)


def test_a_wpa3_or_mixed_network_keeps_its_code():
    _, values = parse_page(page(sec="10", sec5="7"))
    post = dict(build_post(values, "2.4GHz", False))
    assert post["wifiSecOptions"] == "10" and post["sec_type"] == "WPA3"
    assert post["wifiSecOptions5g"] == "7" and post["sec_type_5g"] == "WPA/WPA2"


def test_a_page_missing_its_values_is_rejected_instead_of_resaved_empty():
    raw = page().replace(
        'var APEnable = "1", broadcast = "1", security = "6"',
        'var other = "1", x = "1", y = "6"',
    )
    with pytest.raises(GuestFormError, match="missing values"):
        parse_page(raw)


def test_a_page_without_its_form_is_rejected():
    with pytest.raises(GuestFormError, match="missing its form"):
        parse_page("<html>nothing</html>")


# --- through the client -------------------------------------------------------------------------------------

LOGIN_PAGE = '<form id="loginForm" method="post" action="http://192.0.2.20/admin.cgi?/start.htm timestamp=123456"></form>'


def make_client(get_pages, post_pages):
    session = Mock()

    def response(value):
        body = json.dumps(value) if isinstance(value, dict) else value
        result = Mock(status=200, headers={})
        result.cookies = SimpleCookie("SESSIONID=private-cookie")
        result.content.read = AsyncMock(side_effect=[body.encode(), b""])
        context = AsyncMock()
        context.__aenter__.return_value = result
        return context

    session.get.side_effect = [response(page) for page in get_pages]
    session.post.side_effect = [response(page) for page in post_pages]
    return NetgearEax15Client("admin", "private-password", "192.0.2.20", 80, session)


def status(guest24=False, guest5=False):
    radio = lambda guest: {
        "ap_info": {"ssid": "Office"},
        "guest_info": {"wireless_ap": "on" if guest else "off"},
    }
    return {
        "version": {"firmware_version": "V1", "hardware_version": "EAX15"},
        "wifi0": radio(guest24),
        "wifi1": radio(guest5),
    }


@patch("custom_components.netgear_wax.client_eax15.asyncio.sleep", new=AsyncMock())
async def test_switching_a_band_on_posts_the_whole_form_and_confirms_it():
    client = make_client(
        [LOGIN_PAGE, page(ap="0"), status(guest24=True)],
        [{"status": "1"}, {"status": "1", "wait": "12"}],
    )
    await client.async_set_guest("2.4GHz", True)
    post = client._session.post.call_args_list[1]
    assert (
        str(post.args[0])
        == "http://192.0.2.20/wifi.cgi?/guestNetwork.htm%20timestamp=774311781"
    )
    sent = dict(parse_qsl(post.kwargs["data"], keep_blank_values=True))
    assert sent["wifiAPMode"] == "1" and sent["enable_ap"] == "1" and len(sent) == 78
    assert client.metrics["radios"]["2.4GHz"]["guest_enabled"] is True


@patch("custom_components.netgear_wax.client_eax15.asyncio.sleep", new=AsyncMock())
async def test_a_band_that_is_already_as_requested_is_not_written():
    client = make_client([LOGIN_PAGE, page(ap="1")], [{"status": "1"}])
    await client.async_set_guest("2.4GHz", True)
    assert client._session.post.call_count == 1  # only the login


@patch("custom_components.netgear_wax.client_eax15.asyncio.sleep", new=AsyncMock())
async def test_a_refused_save_is_an_error():
    client = make_client([LOGIN_PAGE, page(ap="0")], [{"status": "1"}, {"status": "0"}])
    with pytest.raises(ValueError, match="did not accept"):
        await client.async_set_guest("2.4GHz", True)


@patch("custom_components.netgear_wax.client_eax15.asyncio.sleep", new=AsyncMock())
async def test_an_unconfirmed_change_is_reported_not_assumed():
    client = make_client(
        [LOGIN_PAGE, page(ap="0")] + [status(guest24=False)] * 10,
        [{"status": "1"}, {"status": "1"}],
    )
    with pytest.raises(ValueError, match="could not be confirmed"):
        await client.async_set_guest("2.4GHz", True)


async def test_an_unsafe_page_writes_nothing():
    client = make_client([LOGIN_PAGE, page(ap="0", sec="1")], [{"status": "1"}])
    with pytest.raises(ValueError, match="without WPA2/WPA3"):
        await client.async_set_guest("2.4GHz", True)
    assert client._session.post.call_count == 1


async def test_guest_switches_exist_per_band_off_by_default_and_follow_the_status():
    from types import SimpleNamespace

    from custom_components.netgear_wax import switch as switch_platform
    from custom_components.netgear_wax.const import DOMAIN

    client = make_client([], [])
    client.metrics["radios"]["2.4GHz"]["guest_enabled"] = True
    client.metrics["radios"]["5GHz"]["guest_enabled"] = False
    coordinator = Mock(client=client)
    coordinator.get_device_name.return_value = "EAX15"
    coordinator.get_mac.return_value = "00:11:22:33:44:04"
    hass = SimpleNamespace(data={DOMAIN: {"entry": coordinator}})
    added = []
    await switch_platform.async_setup_entry(
        hass, SimpleNamespace(entry_id="entry"), added.extend
    )
    guest = {
        entity._attr_name: entity
        for entity in added
        if entity.unique_id.startswith("00:11:22:33:44:04_guest_wifi_")
    }
    assert set(guest) == {"EAX15 2.4GHz guest Wi-Fi", "EAX15 5GHz guest Wi-Fi"}
    assert (
        guest["EAX15 2.4GHz guest Wi-Fi"].is_on is True
        and guest["EAX15 5GHz guest Wi-Fi"].is_on is False
    )
    assert not any(entity.entity_registry_enabled_default for entity in guest.values())


# --- changing the name and passphrase ----------------------------------------------------------------------------


def test_a_new_name_and_passphrase_replace_only_that_band_and_keep_the_flags():
    _, values = parse_page(page())
    post = dict(build_post(values, "2.4GHz", None, "Visitors", "new-pass-word"))
    assert post["wifi2GHzSSID"] == post["ssid"] == "Visitors"
    assert (
        post["wifi2GHzPassword"]
        == post["passphrase"]
        == post["verify_pwd"]
        == "new-pass-word"
    )
    assert (
        post["wifi5GHzSSID"] == "Guest_EXT5" and post["wifi5GHzPassword"] == "guestpass"
    )
    assert post["wifiAPMode"] == "1" and post["wifiAPMode5g"] == "1"  # on/off untouched
    assert [
        name for name, _ in build_post(values, "2.4GHz", None, "Visitors")
    ] == STOCK_NAMES


def test_the_name_is_shared_with_the_second_5ghz_slot_like_the_stock_page_does():
    _, values = parse_page(page())
    post = dict(build_post(values, "5GHz", None, "Visitors5"))
    assert (
        post["wifi5GHzSSID"] == post["wifi5GHzSSID2"] == post["ssid_5g2"] == "Visitors5"
    )


@pytest.mark.parametrize(
    "ssid,password",
    [
        ("", None),
        ("x" * 33, None),
        ('a"b', None),
        ("a\\b", None),
        ("a`b", None),
        ("a<b", None),
        ("café", None),
        (" lead", None),
        (None, "short"),
        (None, "x" * 64),
        (None, 'pass"word1'),
        (None, "päss-word-1"),
        (None, "trailing-space "),
    ],
)
def test_names_and_passphrases_the_stock_page_would_mangle_are_refused(ssid, password):
    _, values = parse_page(page())
    with pytest.raises(GuestFormError):
        build_post(values, "2.4GHz", None, ssid, password)


def test_a_guest_name_equal_to_a_main_network_name_is_refused():
    _, values = parse_page(page(extra='var SSID_wifi = "Home", SSID5g_wifi = "Home5";'))
    with pytest.raises(GuestFormError, match="differ"):
        build_post(values, "2.4GHz", None, "Home5")
    with pytest.raises(GuestFormError, match="differ"):
        build_post(values, "2.4GHz", None, "Other", reserved=("Other",))


def test_an_open_guest_network_is_not_given_a_name_or_passphrase_change():
    _, values = parse_page(page(sec="1"))
    with pytest.raises(GuestFormError, match="WPA2/WPA3"):
        build_post(values, "2.4GHz", None, "Visitors")


# --- both bands in one change ----------------------------------------------------------------------------------------


def test_both_bands_get_the_same_name_and_passphrase_in_one_post():
    _, values = parse_page(page())
    post = dict(build_post(values, "both", None, "OneGuest", "shared-pass-123"))
    assert (
        post["wifi2GHzSSID"] == post["ssid"] == "OneGuest"
        and post["wifi5GHzSSID"] == post["ssid_5g"] == "OneGuest"
    )
    assert post["wifi2GHzPassword"] == post["wifi5GHzPassword"] == "shared-pass-123"
    assert (
        post["passphrase"]
        == post["verify_pwd"]
        == post["passphrase_5g"]
        == post["verify_pwd_5g"]
        == "shared-pass-123"
    )
    assert post["wifiAPMode"] == "1" and post["wifiAPMode5g"] == "1"  # on/off untouched
    assert [
        name for name, _ in build_post(values, "both", None, "OneGuest")
    ] == STOCK_NAMES


def test_one_band_still_changes_only_its_own_slot():
    _, values = parse_page(page())
    post = dict(build_post(values, "5GHz", None, "OnlyFive", "five-pass-1234"))
    assert post["wifi5GHzSSID"] == "OnlyFive" and post["wifi2GHzSSID"] == "Guest_EXT"
    assert post["wifi2GHzPassword"] == "guestpass"


def test_both_bands_are_refused_when_either_has_no_wpa2_security():
    _, values = parse_page(page(sec5="1"))
    with pytest.raises(GuestFormError, match="WPA2/WPA3"):
        build_post(values, "both", None, "OneGuest")


def layout(sta_5g):
    """The page in the given 5 GHz layout, with a second 5 GHz slot that has settings of its own."""
    _, values = parse_page(page())
    values.update(
        sta_5g=sta_5g,
        SSID5g2="OtherGuest5",
        security5g2="6",
        password5g2="other-password",
    )
    return values


@pytest.mark.parametrize("band", ["5GHz", "both"])
@pytest.mark.parametrize(
    "change",
    [
        {"ssid": "OneGuest"},
        {"password": "shared-pass-123"},
        {"enable": True},
        {"enable": False},
    ],
)
def test_a_5ghz_change_is_refused_when_the_second_slot_name_wins(band, change):
    with pytest.raises(GuestFormError, match="layout"):
        build_post(layout("1"), band, **change)


def test_a_2ghz_change_still_works_when_the_second_slot_name_wins():
    post = dict(
        build_post(layout("1"), "2.4GHz", ssid="OneGuest", password="shared-pass-123")
    )
    assert (
        post["wifi2GHzSSID"] == "OneGuest"
        and post["wifi2GHzPassword"] == "shared-pass-123"
    )
    assert (
        post["wifi5GHzSSID"] == post["wifi5GHzSSID2"] == "OtherGuest5"
    )  # as the stock page mirrors it
    assert post["wifi5GHzPassword2"] == "other-password"


@pytest.mark.parametrize("band", ["5GHz", "both"])
def test_a_5ghz_name_reaches_both_slots_in_the_other_layout(band):
    post = dict(build_post(layout("2"), band, ssid="OneGuest"))
    assert post["wifi5GHzSSID"] == post["wifi5GHzSSID2"] == "OneGuest"


async def test_the_refused_layout_writes_nothing():
    client = make_client(
        [LOGIN_PAGE, page().replace('sta_5g = "2"', 'sta_5g = "1"')], [{"status": "1"}]
    )
    with pytest.raises(ValueError, match="layout"):
        await client.async_set_guest_wifi("both", ssid="OneGuest")
    assert client._session.post.call_count == 1  # only the login


def test_an_unknown_band_is_still_refused():
    _, values = parse_page(page())
    with pytest.raises(GuestFormError, match="Unknown"):
        build_post(values, "6GHz", None, "x-name")
