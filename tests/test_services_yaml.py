"""services.yaml follows what hassfest checks: no device filter on `target`, the device is a `device_id` field."""

import json
import pathlib

import yaml

BASE = pathlib.Path(__file__).parents[1] / "custom_components" / "netgear_wax"
SERVICES = yaml.safe_load((BASE / "services.yaml").read_text())
TRANSLATIONS = json.loads((BASE / "translations" / "en.json").read_text())


def test_no_service_filters_devices_on_its_target():
    for name, service in SERVICES.items():
        assert "device" not in (service.get("target") or {}), name


def test_every_service_takes_its_device_as_a_device_selector_field_with_a_translation():
    for name, service in SERVICES.items():
        field = service["fields"]["device_id"]
        assert field["required"] is True
        assert field["selector"]["device"]["filter"] == {"integration": "netgear_wax"}
        assert "name" in TRANSLATIONS["services"][name]["fields"]["device_id"], name
