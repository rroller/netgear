"""Pending changes of the original WAX214: parsing the AP's page, secrets, descriptions."""

import pytest

from custom_components.netgear_wax.wax_pending import (
    Change,
    expected_runtime,
    parse_changes,
)

LEGEND = (
    '<div class="uci-change-legend"><div class="uci-change-legend-label"><ins>&#160;</ins> Section added</div>'
    '<div class="uci-change-legend-label"><del>&#160;</del> Section removed</div>'
    '<div class="uci-change-legend-label"><var><ins>&#160;</ins></var> Option changed</div>'
    '<div class="uci-change-legend-label"><var><del>&#160;</del></var> Option removed</div>'
    '<br style="clear:both" /></div><br />'
)


def page(*entries):
    """Build the page the AP serves: sections of changed options, as captured from a real AP."""
    sections = {}
    for path, value in entries:
        config, section, _ = path.split(".")
        sections.setdefault(f"{config}.{section}", []).append((path, value))
    body = "".join(
        f"<var>{name}<br />"
        + "".join(
            f"<ins>{path} = <strong>{value}</strong><br /></ins>"
            for path, value in items
        )
        + "</var><br />"
        for name, items in sections.items()
    )
    return (
        f'<html><body>{LEGEND}<div class="uci-change-list">{body}</div></body></html>'
    )


GUEST_OFF = (
    ("dhcp.guest.ignore", "1"),
    ("wireless.wifi1.ath_count", "1"),
    ("wireless.wifi1_ssid_3.disabled", "1"),
)


def test_a_real_looking_page_is_parsed_into_changes():
    changes = parse_changes(page(*GUEST_OFF))
    assert changes == [
        Change("dhcp", "guest", "ignore", "1"),
        Change("wireless", "wifi1", "ath_count", "1"),
        Change("wireless", "wifi1_ssid_3", "disabled", "1"),
    ]
    assert [change.path for change in changes] == [
        "dhcp.guest.ignore",
        "wireless.wifi1.ath_count",
        "wireless.wifi1_ssid_3.disabled",
    ]


def test_an_empty_list_is_an_empty_result_and_a_missing_list_is_not_understood():
    assert parse_changes('<div class="uci-change-list"></div>') == []
    assert parse_changes("<html>There are no pending changes!</html>") is None


@pytest.mark.parametrize("document", [None, 5, "", "<html></html>"])
def test_other_documents_are_never_mistaken_for_a_list(document):
    assert parse_changes(document) is None


@pytest.mark.parametrize(
    "markup",
    [
        # a removed option, a removed section or an added section is not understood
        "<var>wireless.wifi1_ssid_3<br /><del>wireless.wifi1_ssid_3.hidden</del></var>",
        "<var>wireless.wifi1_ssid_3<br /><ins>wireless.wifi1_ssid_3.hidden = <strong>1</strong><br /></ins></var><del>x</del>",
        # a path outside the supported configs
        "<var>system.main<br /><ins>system.main.hostname = <strong>x</strong><br /></ins></var>",
        # markup inside a value
        "<var>wireless.wifi1_ssid_3<br /><ins>wireless.wifi1_ssid_3.ssid = <strong><b>x</b></strong><br /></ins></var>",
        # stray text
        "<var>wireless.wifi1_ssid_3<br /><ins>wireless.wifi1_ssid_3.hidden = <strong>1</strong><br /></ins></var>surprise",
    ],
)
def test_anything_unexpected_makes_the_whole_page_unsupported(markup):
    assert parse_changes(f'<div class="uci-change-list">{markup}</div>') is None


@pytest.mark.parametrize(
    "option",
    ["key", "key1", "sae_password", "password", "auth_secret", "psk", "mgmtKey", "Key"],
)
def test_secret_values_are_dropped_at_parse_time(option):
    changes = parse_changes(page((f"wireless.wifi1_ssid_3.{option}", "hunter2-secret")))
    assert changes[0].secret and changes[0].value is None
    assert "hunter2" not in repr(changes)


def test_the_expected_runtime_follows_the_disabled_flags_only():
    changes = parse_changes(
        page(
            ("wireless.wifi1_ssid_3.disabled", "1"),
            ("wireless.wifi0_ssid_2.disabled", "0"),
            ("wireless.wifi1.ath_count", "1"),
            ("wireless.wifi1_ssid_3.hidden", "1"),
        )
    )
    assert expected_runtime(changes) == {"wifi1_ssid_3": False, "wifi0_ssid_2": True}
    assert expected_runtime([]) == {}
