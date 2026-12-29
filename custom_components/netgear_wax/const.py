"""Constants for Netgear."""

# Base component constants
NAME = "Netgear WAX"
DOMAIN = "netgear_wax"
EVENT_CLIENT_ACTIVITY = f"{DOMAIN}_client_activity"
EVENT_LOGBOOK_READY = f"{DOMAIN}_logbook_ready"
DATA_LOGBOOK_READY = "logbook_ready"
DATA_PENDING_SETUP = "pending_setup"
DATA_PRESENCE = "client_presence"
ATTRIBUTION = "Data provided by local device"
ISSUE_URL = "https://github.com/rroller/netgear/issues"

# Icons - https://materialdesignicons.com/
WIFI_ICON = "mdi:wifi"
DEVICES_ICON = "mdi:devices"
UPDATE_ICON = "mdi:update"
CHART_DONUT_ICON = "mdi:chart-donut"
ROUTER_NETWORK_ICON = "mdi:router-network"
LAN_ICON = "mdi:lan"

# Device classes - https://www.home-assistant.io/integrations/binary_sensor/#device-class
CONNECTIVITY_DEVICE_CLASS = "connectivity"

# Platforms
BINARY_SENSOR = "binary_sensor"
SENSOR = "sensor"
SWITCH = "switch"
UPDATE = "update"
BUTTON = "button"
DEVICE_TRACKER = "device_tracker"
PLATFORMS = [BINARY_SENSOR, SENSOR, SWITCH, UPDATE, BUTTON, DEVICE_TRACKER]

# Configuration and options
CONF_TRACKED_CLIENTS = "tracked_clients"
CONF_DISCONNECT_GRACE = "disconnect_grace_period"
DEFAULT_DISCONNECT_GRACE = 180

CONF_ENABLED = "enabled"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_ADDRESS = "address"
CONF_PORT = "port"
CONF_MAC = "mac"
CONF_DEVICE_TYPE = "device_type"
CONF_FIRMWARE_NOTIFICATIONS = "firmware_notifications"
CONF_STATUS_INTERVAL = "status_interval"
CONF_CLIENTS_INTERVAL = "clients_interval"
CONF_FIRMWARE_INTERVAL = "firmware_interval"
DEFAULT_STATUS_INTERVAL = 60
DEFAULT_CLIENTS_INTERVAL = 60
DEFAULT_FIRMWARE_INTERVAL = 21600

STARTUP_MESSAGE = f"""
-------------------------------------------------------------------
{NAME}
This is a custom integration for Netgear WAX access points!
If you have any issues with this you need to open an issue here:
{ISSUE_URL}
-------------------------------------------------------------------
"""

STATE_REQUEST_DATA = {
    "system": {
        "monitor": {
            "productId": "",
            "totalNumberOfDevices": "",
            "sysSerialNumber": "",
            "DeviceInfo": {"UpTime": ""},
            "ethernetMacAddress": "",
            "sysVersion": "",
            "FiveGhzSupport": {},
            "stats": {
                "lan": {
                    "traffic": "",
                },
                "wlan0": {
                    "traffic": "",
                    "channelUtil": "",
                },
                "wlan1": {
                    "traffic": "",
                    "channelUtil": "",
                },
                "wlan2": {
                    "traffic": "",
                    "channelUtil": "",
                },
            },
        },
        "basicSettings": {
            "apName": "",
        },
    }
}
