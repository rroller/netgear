"""SSID configuration of the original WAX214: parsing the Wireless page and building the request."""

import pytest

from custom_components.netgear_wax.wax_pending import parse_changes
from custom_components.netgear_wax.wax_ssid import (
    Slot,
    flag_form,
    parse_ssid_config,
    staged_delta_ok,
)
from tests.test_wax_pending import page


def ssid_page(*profiles):
    """The Wireless page's script statements for each profile: (name, guest, 2.4 GHz on, 5 GHz on)."""
    parts = []
    for number, (name, guest, on24, on5) in enumerate(profiles, start=1):
        v24, v5 = ("0" if on24 else "1"), ("0" if on5 else "1")
        parts.append(
            f'var iface_bindfunc_array = {{}}; var name = "cbid.wireless.wifix_ssid_{number}.ssid"; '
            f"var ssid = repSpecHTML(\"{name}\",1); var encryption = 'psk2'; "
            f'var is_check = ( false || \'{v24}\'=="0" || \'{v5}\'=="0" ) ?"checked":""; '
            f'var temp = {{\'guest_network\': var gn_value = \'{"Enable" if guest else "Disable"}\' || "Disable"; '
            f'var is_check = gn_value == "Disable" ? "":"checked"; '
            f"'24g': var name = \"wireless.wifi0_ssid_{number}.disabled\"; var is_check = '{v24}'==\"0\"?\"checked\":\"\"; var is_disabled = ''; var opmode = 'ap'; "
            f"'5g': var name = \"wireless.wifi1_ssid_{number}.disabled\"; var is_check = '{v5}'==\"0\"?\"checked\":\"\"; var is_disabled = ''; var opmode = 'ap'; "
        )
    return "<html><script>" + "".join(parts) + "</script></html>"


# The access point used in the live tests: HomeNet-1 (5 GHz), HomeNet-2 (2.4 GHz), a guest SSID (5 GHz), one off.
AP = ssid_page(
    ("HomeNet-1", False, False, True),
    ("HomeNet-2", False, True, False),
    ("NETGEAR123456_3", True, False, True),
    ("NETGEAR123456_4", False, False, False),
)


def test_the_configured_profiles_are_read_from_the_page():
    slots = parse_ssid_config(AP)
    assert slots == {
        1: Slot(1, "HomeNet-1", False, {"0": False, "1": True}),
        2: Slot(2, "HomeNet-2", False, {"0": True, "1": False}),
        3: Slot(3, "NETGEAR123456_3", True, {"0": False, "1": True}),
        4: Slot(4, "NETGEAR123456_4", False, {"0": False, "1": False}),
    }
    assert [slots[n].enabled for n in slots] == [True, True, True, False]


def test_names_are_unescaped():
    slots = parse_ssid_config(
        ssid_page(
            ("Lab &amp; Office", False, True, True),
            ("b", False, False, False),
            ("c", False, False, False),
            ("d", False, False, False),
        )
    )
    assert slots[1].name == "Lab & Office"


@pytest.mark.parametrize("document", [None, 5, "", "<html></html>"])
def test_other_documents_are_never_mistaken_for_a_configuration(document):
    assert parse_ssid_config(document) is None


def test_a_page_that_is_missing_something_is_not_understood():
    assert (
        parse_ssid_config(
            AP.replace(
                "wireless.wifi1_ssid_2.disabled", "wireless.wifi1_ssid_9.disabled"
            )
        )
        is None
    )
    assert (
        parse_ssid_config(
            AP.replace("var gn_value = 'Enable' ||", "var other = 'Enable' ||")
        )
        is None
    )
    assert (
        parse_ssid_config(
            AP.replace(
                '"cbid.wireless.wifix_ssid_4.ssid"', '"cbid.wireless.wifix_ssid_9.ssid"'
            )
        )
        is None
    )


def test_switching_the_guest_ssid_off_builds_exactly_the_flag_set_that_was_verified_on_the_ap():
    form = flag_form(parse_ssid_config(AP), 3, "1", False)
    expected = {
        "submitType": "0",
        "cbid.dhcp.guest.ignore": "1",
        "cbid.wireless.wifi0.ath_count": "1",
        "cbid.wireless.wifi1.ath_count": "1",
        "cbid.wireless.wifix_ssid_1.disabled": "0",
        "cbid.wireless.wifix_ssid_2.disabled": "0",
        "cbid.wireless.wifix_ssid_3.disabled": "1",
        "cbid.wireless.wifix_ssid_4.disabled": "1",
        "wireless.wifi0_ssid_1.disabled": "1",
        "wireless.wifi1_ssid_1.disabled": "0",
        "wireless.wifi0_ssid_2.disabled": "0",
        "wireless.wifi1_ssid_2.disabled": "1",
        "cbid.wireless.wifix_ssid_1.guest_network": "0",
        "cbid.wireless.wifix_ssid_2.guest_network": "0",
    }
    for number in range(1, 9):
        on = {(1, "1"), (2, "0")}
        for band in "01":
            expected[f"cbid.wireless.wifi{band}_ssid_{number}.disabled"] = (
                "0" if (number, band) in on else "1"
            )
    assert form == expected
    assert len(form) == 14 + 16 == 30  # the 30 fields of the verified request


def test_switching_it_back_on_restores_the_count_the_guest_flag_and_the_enabled_marker():
    off = ssid_page(
        ("HomeNet-1", False, False, True),
        ("HomeNet-2", False, True, False),
        ("NETGEAR123456_3", True, False, False),
        ("NETGEAR123456_4", False, False, False),
    )
    form = flag_form(parse_ssid_config(off), 3, "1", True)
    assert form["cbid.wireless.wifix_ssid_3.disabled"] == "0"
    assert form["cbid.wireless.wifi1_ssid_3.disabled"] == "0"
    assert (
        form["wireless.wifi1_ssid_3.disabled"] == "0"
        and form["wireless.wifi0_ssid_3.disabled"] == "1"
    )
    assert form["cbid.wireless.wifix_ssid_3.guest_network"] == "1"
    assert form["cbid.wireless.wifi1.ath_count"] == "2"
    assert form["cbid.dhcp.guest.ignore"] == "0"


def test_the_last_network_on_a_band_going_off_makes_its_count_zero():
    form = flag_form(
        parse_ssid_config(
            ssid_page(
                ("a", False, False, True),
                ("b", False, False, False),
                ("c", False, False, False),
                ("d", False, False, False),
            )
        ),
        1,
        "1",
        False,
    )
    assert form["cbid.wireless.wifi1.ath_count"] == "0"
    assert form["cbid.wireless.wifix_ssid_1.disabled"] == "1"


def test_a_profile_that_stays_on_one_band_keeps_its_master_marker_when_the_other_band_goes_off():
    both = ssid_page(
        ("a", False, True, True),
        ("b", False, False, False),
        ("c", False, False, False),
        ("d", False, False, False),
    )
    form = flag_form(parse_ssid_config(both), 1, "0", False)
    assert form["cbid.wireless.wifix_ssid_1.disabled"] == "0"
    assert (
        form["wireless.wifi0_ssid_1.disabled"] == "1"
        and form["wireless.wifi1_ssid_1.disabled"] == "0"
    )


@pytest.mark.parametrize("number,band", [(0, "1"), (5, "1"), (3, "2"), (3, 1)])
def test_an_unknown_profile_or_band_builds_nothing(number, band):
    with pytest.raises(ValueError):
        flag_form(parse_ssid_config(AP), number, band, True)


def test_the_input_configuration_is_never_modified():
    slots = parse_ssid_config(AP)
    before = {n: (s.name, s.guest, dict(s.bands)) for n, s in slots.items()}
    flag_form(slots, 3, "1", False)
    assert {n: (s.name, s.guest, dict(s.bands)) for n, s in slots.items()} == before


GUEST_OFF = (
    ("dhcp.guest.ignore", "1"),
    ("wireless.wifi1.ath_count", "1"),
    ("wireless.wifi1_ssid_3.disabled", "1"),
)


def test_a_staged_result_is_accepted_only_when_it_is_exactly_the_wanted_change():
    after = parse_changes(page(*GUEST_OFF))
    assert staged_delta_ok([], after, 3, "1", False)
    # other things already waiting are fine as long as they are untouched
    other = parse_changes(page(("wireless.wifi1_ssid_2.hidden", "1")))
    both = parse_changes(page(("wireless.wifi1_ssid_2.hidden", "1"), *GUEST_OFF))
    assert staged_delta_ok(other, both, 3, "1", False)


@pytest.mark.parametrize(
    "extra",
    [
        ("wireless.wifi1_ssid_1.disabled", "1"),
        ("wireless.wifi0_ssid_2.disabled", "1"),
        ("wireless.wifi1_ssid_3.hidden", "1"),
        ("network.lan.ipaddr", "192.0.2.9"),
    ],
)
def test_any_additional_change_makes_the_result_unacceptable(extra):
    """The partial request that once switched the main networks off must never be accepted."""
    assert not staged_delta_ok(
        [], parse_changes(page(*GUEST_OFF, extra)), 3, "1", False
    )


def test_a_missing_or_wrong_flag_or_a_vanished_earlier_change_is_unacceptable():
    assert not staged_delta_ok(
        [], parse_changes(page(("wireless.wifi1.ath_count", "1"))), 3, "1", False
    )
    assert not staged_delta_ok(
        [], parse_changes(page(("wireless.wifi1_ssid_3.disabled", "0"))), 3, "1", False
    )
    earlier = parse_changes(page(("wireless.wifi1_ssid_2.hidden", "1")))
    assert not staged_delta_ok(earlier, parse_changes(page(*GUEST_OFF)), 3, "1", False)
    assert not staged_delta_ok(
        earlier,
        parse_changes(page(("wireless.wifi1_ssid_2.hidden", "0"), *GUEST_OFF)),
        3,
        "1",
        False,
    )


# -- renaming ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["Home", "a", "a" * 32, "é" * 16, "Café WiFi", "HomeNet-1-2.4"]
)
def test_valid_ssid_names_are_accepted(name):
    from custom_components.netgear_wax.wax_ssid import validate_ssid_name

    assert validate_ssid_name(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        " ",
        " lead",
        "trail ",
        "a" * 33,
        "é" * 17,
        "tab\there",
        "new\nline",
        "bell\x07",
        "del\x7f",
        None,
        5,
    ],
)
def test_invalid_ssid_names_are_refused(name):
    from custom_components.netgear_wax.wax_ssid import validate_ssid_name

    with pytest.raises(ValueError):
        validate_ssid_name(name)


def test_the_rename_body_is_the_current_state_plus_the_name_and_changes_no_flag():
    from custom_components.netgear_wax.wax_ssid import rename_form

    slots = parse_ssid_config(AP)
    form = rename_form(slots, 3, "NewName")
    expected = flag_form(
        slots, 3, "0", False
    )  # the guest SSID is not on 2.4 GHz: a no-op for every flag
    expected["cbid.wireless.wifix_ssid_3.ssid"] = "NewName"
    assert form == expected and len(form) == 34  # 33 flag fields plus the name
    # a profile that is on keeps every flag as it is
    on = rename_form(slots, 1, "HomeNet-12")
    assert (
        on["cbid.wireless.wifix_ssid_1.disabled"] == "0"
        and on["wireless.wifi1_ssid_1.disabled"] == "0"
    )
    assert on["cbid.wireless.wifix_ssid_1.ssid"] == "HomeNet-12"


def test_a_rename_of_an_unknown_profile_or_with_a_bad_name_builds_nothing():
    from custom_components.netgear_wax.wax_ssid import rename_form

    for number, name in ((0, "x"), (5, "x"), (3, ""), (3, "x" * 40)):
        with pytest.raises(ValueError):
            rename_form(parse_ssid_config(AP), number, name)


def test_a_rename_is_accepted_only_when_it_is_exactly_the_name_on_both_bands():
    from custom_components.netgear_wax.wax_ssid import rename_delta_ok

    both = parse_changes(
        page(
            ("wireless.wifi0_ssid_3.ssid", "newname"),
            ("wireless.wifi1_ssid_3.ssid", "newname"),
        )
    )
    assert rename_delta_ok([], both, 3, "NewName")  # the AP's list shows lowercase
    assert not rename_delta_ok([], both, 3, "Other")
    one = parse_changes(page(("wireless.wifi1_ssid_3.ssid", "newname")))
    assert not rename_delta_ok([], one, 3, "NewName")
    extra = parse_changes(
        page(
            ("wireless.wifi0_ssid_3.ssid", "newname"),
            ("wireless.wifi1_ssid_3.ssid", "newname"),
            ("wireless.wifi1_ssid_1.disabled", "1"),
        )
    )
    assert not rename_delta_ok([], extra, 3, "NewName")


def test_a_rename_may_replace_an_earlier_name_but_never_disturb_other_staged_changes():
    from custom_components.netgear_wax.wax_ssid import rename_delta_ok

    earlier = parse_changes(
        page(
            ("wireless.wifi0_ssid_3.ssid", "first"),
            ("wireless.wifi1_ssid_3.ssid", "first"),
            ("wireless.wifi1_ssid_2.hidden", "1"),
        )
    )
    replaced = parse_changes(
        page(
            ("wireless.wifi0_ssid_3.ssid", "second"),
            ("wireless.wifi1_ssid_3.ssid", "second"),
            ("wireless.wifi1_ssid_2.hidden", "1"),
        )
    )
    assert rename_delta_ok(earlier, replaced, 3, "Second")
    disturbed = parse_changes(
        page(
            ("wireless.wifi0_ssid_3.ssid", "second"),
            ("wireless.wifi1_ssid_3.ssid", "second"),
            ("wireless.wifi1_ssid_2.hidden", "0"),
        )
    )
    assert not rename_delta_ok(earlier, disturbed, 3, "Second")


# -- hide the name and change the password (the Edit dialog) --------------------------------------


def dialog_page(number=3, hidden="0", mode="psk2", key="hunter2-secret"):
    """The relevant part of a profile's Edit dialog page, as served: radios, a select and text inputs."""
    n = f"cbid.wireless.wifi0_ssid_{number}"
    modes = "".join(
        f'<option value="{m}"{" selected" if m == mode else ""}>{m}</option>'
        for m in ("none", "psk2", "psk-mixed", "sae-mixed")
    )
    return (
        f'<html><form name="guestNetworkEncryption"><input type="radio" name="{n}.hidden" value="1"{" checked" if hidden == "1" else ""}>'
        f'<input type="radio" name="{n}.hidden" value="0"{" checked" if hidden == "0" else ""}>'
        f'<select name="{n}.encryption">{modes}</select><input type="text" name="{n}.key" value="{key}"></form></html>'
    )


def test_the_hidden_state_and_security_mode_are_read_from_the_dialog_page_and_the_key_is_never_read():
    from custom_components.netgear_wax.wax_ssid import parse_hidden, parse_security_mode

    assert parse_hidden(dialog_page(hidden="0"), 3) is False
    assert parse_hidden(dialog_page(hidden="1"), 3) is True
    assert parse_security_mode(dialog_page(mode="psk2"), 3) == "psk2"
    assert parse_security_mode(dialog_page(mode="sae-mixed"), 3) == "sae-mixed"
    # a select without a selected option reports its first option, as a browser does
    assert parse_security_mode(dialog_page(mode="unlisted"), 3) == "none"
    assert "hunter2" not in repr(
        (parse_hidden(dialog_page(), 3), parse_security_mode(dialog_page(), 3))
    )


@pytest.mark.parametrize(
    "document", [None, 5, "", "<html></html>", dialog_page(number=2)]
)
def test_a_dialog_page_that_is_not_understood_is_never_mistaken_for_a_state(document):
    from custom_components.netgear_wax.wax_ssid import parse_hidden, parse_security_mode

    assert parse_hidden(document, 3) is None
    assert parse_security_mode(document, 3) is None


def test_a_dialog_with_no_or_several_checked_hidden_radios_is_not_understood():
    from custom_components.netgear_wax.wax_ssid import parse_hidden

    none = dialog_page().replace(" checked", "")
    both = dialog_page().replace('value="1">', 'value="1" checked>')
    assert parse_hidden(none, 3) is None and parse_hidden(both, 3) is None


def test_the_hide_body_is_the_eight_fields_that_were_verified_on_the_ap():
    from custom_components.netgear_wax.wax_ssid import hide_form

    slots = parse_ssid_config(AP)
    guest = hide_form(slots, 3, True)
    assert guest == {
        "fromEncr": "wifi0.network3",
        "opmode": "ap",
        "device": "",
        "wifi0Disabled_tmp": "1",
        "wifi1Disabled_tmp": "0",
        "cbid.wireless.wifi0_ssid_3.disabled": "1",
        "cbid.wireless.wifi1_ssid_3.disabled": "0",
        "cbid.wireless.wifi0_ssid_3.hidden": "1",
    }
    wpa3 = hide_form(slots, 1, True)  # HomeNet-1: 5 GHz only
    assert (wpa3["wifi0Disabled_tmp"], wpa3["wifi1Disabled_tmp"], wpa3["fromEncr"]) == (
        "1",
        "0",
        "wifi0.network1",
    )
    home = hide_form(slots, 2, False)  # HomeNet-2: 2.4 GHz only
    assert (
        home["wifi0Disabled_tmp"],
        home["wifi1Disabled_tmp"],
        home["cbid.wireless.wifi0_ssid_2.hidden"],
    ) == ("0", "1", "0")
    with pytest.raises(ValueError):
        hide_form(slots, 9, True)


def test_a_hide_is_accepted_only_when_it_is_exactly_the_hidden_flag_on_both_bands():
    from custom_components.netgear_wax.wax_ssid import hidden_delta_ok

    both = parse_changes(
        page(
            ("wireless.wifi0_ssid_3.hidden", "1"), ("wireless.wifi1_ssid_3.hidden", "1")
        )
    )
    assert hidden_delta_ok([], both, 3, True)
    assert not hidden_delta_ok([], both, 3, False)
    assert not hidden_delta_ok(
        [], parse_changes(page(("wireless.wifi1_ssid_3.hidden", "1"))), 3, True
    )
    extra = parse_changes(
        page(
            ("wireless.wifi0_ssid_3.hidden", "1"),
            ("wireless.wifi1_ssid_3.hidden", "1"),
            ("wireless.wifi1_ssid_1.disabled", "1"),
        )
    )
    assert not hidden_delta_ok([], extra, 3, True)
    earlier = parse_changes(page(("wireless.wifi1_ssid_2.hidden", "1")))
    kept = parse_changes(
        page(
            ("wireless.wifi1_ssid_2.hidden", "1"),
            ("wireless.wifi0_ssid_3.hidden", "1"),
            ("wireless.wifi1_ssid_3.hidden", "1"),
        )
    )
    assert hidden_delta_ok(earlier, kept, 3, True)
    assert not hidden_delta_ok(
        earlier,
        parse_changes(
            page(
                ("wireless.wifi0_ssid_3.hidden", "1"),
                ("wireless.wifi1_ssid_3.hidden", "1"),
            )
        ),
        3,
        True,
    )


@pytest.mark.parametrize(
    "password",
    [
        "abcdefgh",
        "a" * 63,
        "pass word 123!",
        "0123456789abcdef" * 4,
        "a" * 64,
        "Passw0rd!x",
    ],
)  # 64 hex digits are a valid raw key
def test_valid_wifi_passwords_are_accepted(password):
    from custom_components.netgear_wax.wax_ssid import validate_wifi_password

    assert validate_wifi_password(password) == password


@pytest.mark.parametrize(
    "password",
    [
        "",
        "short",
        "g" * 64,
        "a" * 65,
        "tab\tpass1",
        "naïve-pass1",
        "x" * 70,
        None,
        12345678,
    ],
)
def test_invalid_wifi_passwords_are_refused_without_echoing_them(password):
    from custom_components.netgear_wax.wax_ssid import validate_wifi_password

    with pytest.raises(ValueError) as caught:
        validate_wifi_password(password)
    assert str(password) not in str(caught.value) or password in ("", None)


def test_the_password_body_uses_the_normalised_wpa2_encryption_that_was_verified():
    from custom_components.netgear_wax.wax_ssid import password_form

    form = password_form(parse_ssid_config(AP), 3, "psk2", "Passw0rd!x")
    assert form == {
        "fromEncr": "wifi0.network3",
        "opmode": "ap",
        "device": "",
        "wifi0Disabled_tmp": "1",
        "wifi1Disabled_tmp": "0",
        "cbid.wireless.wifi0_ssid_3.disabled": "1",
        "cbid.wireless.wifi1_ssid_3.disabled": "0",
        "cbid.wireless.wifi0_ssid_3.encryption": "psk2+ccmp",
        "cbid.wireless.wifi0_ssid_3.key": "Passw0rd!x",
    }


@pytest.mark.parametrize("mode", ["sae-mixed", "psk-mixed", "none", "wep", None, ""])
def test_any_security_mode_other_than_wpa2_is_refused_not_guessed(mode):
    from custom_components.netgear_wax.wax_ssid import password_form

    with pytest.raises(ValueError, match="WPA2"):
        password_form(parse_ssid_config(AP), 3, mode, "Passw0rd!x")


def test_a_password_change_is_accepted_only_when_it_is_the_key_options_on_both_bands():
    from custom_components.netgear_wax.wax_ssid import password_delta_ok

    both = parse_changes(
        page(
            *[
                (f"wireless.wifi{b}_ssid_3.{o}", "hunter2-secret")
                for b in "01"
                for o in ("key", "sae_password")
            ]
        )
    )
    assert password_delta_ok([], both, 3)
    only_keys = parse_changes(
        page(
            ("wireless.wifi0_ssid_3.key", "x" * 9),
            ("wireless.wifi1_ssid_3.key", "x" * 9),
        )
    )
    assert password_delta_ok([], only_keys, 3)
    one_band = parse_changes(page(("wireless.wifi1_ssid_3.key", "x" * 9)))
    assert not password_delta_ok([], one_band, 3)
    # the six collateral changes the AP made when the encryption was sent un-normalised must be refused
    collateral = parse_changes(
        page(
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
    )
    assert not password_delta_ok([], collateral, 3)
    mixed = parse_changes(
        page(
            *[(f"wireless.wifi{b}_ssid_3.key", "x" * 9) for b in "01"],
            ("wireless.wifi1_ssid_3.hidden", "1"),
        )
    )
    assert not password_delta_ok([], mixed, 3)


# -- the access point's internal interfaces (management, TDMA, mesh, ...) are never profiles ---------

INTERNAL = (
    'var name = "cbid.wireless.wifix_ssid_management_1.ssid"; var ssid = repSpecHTML("mgmt-net",1); '
    'var name = "wireless.wifi0_ssid_management_1.disabled"; var is_check = \'1\'=="0"?"checked":""; '
    'var name = "cbid.wireless.wifix_ssid_tdma_1.ssid"; var ssid = repSpecHTML("tdma-net",1); '
    'var name = "wireless.wifi1_ssid_tdma_1.disabled"; var is_check = \'0\'=="0"?"checked":""; '
)


def test_internal_interfaces_on_the_wireless_page_are_not_profiles():
    plain = parse_ssid_config(AP)
    with_internal = parse_ssid_config(AP + INTERNAL)
    assert with_internal == plain and set(with_internal) == {1, 2, 3, 4}
    assert all(
        "mgmt" not in slot.name and "tdma" not in slot.name
        for slot in with_internal.values()
    )
