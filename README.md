# Home Assistant Netgear Integration

The `Netgear` [Home Assistant](https://www.home-assistant.io) integration is a completely local (no cloud) integration that allows you to integrate your Netgear WAX access points into Home Assistant. Today this integration supports the WAX device models, and is coded to make it easy to add other devices. Some other models have their own adapters, described below: the WAC104, the WAX214 and WAX220, and the EAX15 range extender. The EAX15 is not a WAX access point: it has a different web interface, allows one administrator session at a time and offers a different set of controls (see [Experimental EAX15 extender support](#experimental-eax15-extender-support)).

Supports turning on WI-FI SSIDs. This is particular useful if you want to automate turning on your guest WI-FI network.

### WBE710 disabled networks

On firmware 15.0.0.18 and 15.1.0.6, the access point can omit disabled networks from its list. Use the Home Assistant switch to turn a network off. The integration remembers the network name and radio identifiers locally so you can turn it back on after a restart. It does not save wireless passwords. It verifies the change against the access point and discards saved mappings when it sees a conflicting profile.

If an access point schedule hides a network during Home Assistant startup, its switch returns automatically on a successful poll after the network becomes visible. For a network disabled outside Home Assistant, enable it on the access point or wait for its schedule. A deleted profile and a hidden disabled profile can look identical. After manually deleting a network, remove any automations that could turn its old switch back on.

## Installation

### HACS install

To install with [HACS](https://hacs.xyz/):
1. Click on HACS in the Home Assistant menu
1. Click on Integrations
1. Click the EXPLORE & ADD REPOSITORIES button
1. Search for `Netgear`
1. Click the INSTALL THIS REPOSITORY IN HACS button
1. Restart Home Assistant
Configure the access point by going to Configurations -> Integrations -> ADD INTERATIONS button, search for Netgear and configure the device.

### Manual install

To manually install:

```bash
# Download a copy of this repository
$ wget https://github.com/rroller/netgear/archive/netgear-main.zip

# Unzip the archive
$ unzip netgear_wax-main.zip

# Move the netgear_wax directory into your custom_components directory in your Home Assistant install
$ mv netgear_wax-main/custom_components/netgear_wax <home-assistant-install-directory>/config/custom_components/
```

> :warning: **After executing one of the above installation methods, restart Home Assistant. Also clear your browser cache before proceeding to the next step, as the integration may not be visible otherwise.**

### Setup

1. Now the integration is added to HACS and available in the normal HA integration installation, so...
2. In the HA left menu, click `Configuration`
3. Click `Integrations`
4. Click `ADD INTEGRATION`
5. Type `Netgear` and select it
6. Enter the details:
    1. **Username**: Your device username, typically `admin`
    2. **Password**: Your device password
    3. **Address**: Your device IP address
    4. **Port**: Your device port, typical `443`

## Automatic discovery

With Home Assistant's DHCP discovery enabled, new IPv4 devices with NETGEAR,
WAX6xx, WAC5xx or WBE7xx hostnames can appear under Settings → Devices & services →
Discovered. The integration checks the HTTPS login page for a supported AP
before offering setup, prefills its address, and asks for the local admin
credentials. No password is guessed or copied from another AP.

Existing entries are matched by MAC address, including manually configured
entries from older versions, so rediscovery can update their IP without adding
duplicates. Their credentials and custom HTTPS port are preserved.

DHCP discovery depends on HA receiving DHCP observations or compatible network/device
tracker data. It may miss devices across VLANs, with static IPs, renamed hostnames
that do not match, a custom HTTPS port, or firmware with a different login page.
You can always use manual setup. Generic NETGEAR routers/switches and unverified
WAX2xx models are not offered by automatic discovery. WAX220 has an experimental manual setup option described below.

### Find access points with static IPs

Choose Add integration → Netgear WAX → **Find access points**. Enter the
private IPv4 subnet containing the APs (for example `192.168.1.0/24`) and their
HTTPS port. Select a found AP, then enter its administrator credentials. Add
additional APs by running setup again. You can also choose **Enter address
manually**.

The scan does not depend on DHCP or matching hostnames. It probes only the
subnet you submit, with at most 256 addresses and 16 concurrent requests. It
verifies supported WAX6xx/WAC5xx/WBE7xx login pages without attempting a login,
skips configured addresses, and stops when the flow is closed. Each probe has a
three-second deadline and does not follow redirects. Your HA host must be able
to reach the APs' HTTPS interfaces; routing or firewall rules can prevent
discovery across VLANs. Other firmware login-page formats may require manual setup.

# Known supported devices

* WAX-610
* WAX-620
* WAX-630
* WAC-510
* Probably the other WA* devices but I haven't tested them

Please let me know if you've tested with additional devices

# Known issues
* Toggling wifi on/off taks about 25 seconds. During that time the switch in the UI may toggle to the original setting until the underlying call completes on the API. There's no harm but just a jaring user experience that needs to be worked out.

# Preview

![netgear](https://user-images.githubusercontent.com/445655/124390453-935a9f80-dca0-11eb-9c75-fe989dd97b44.png)

# Entities

## Switches

Switch |  Description |
:------------ | :------------ |
SSID | Enables or disables a WI-FI ssid

## Sensors

Sensor |  Description |
:------------ | :------------ |
Update Sensor | Shows when the device reports a firmware update. Checks every six hours; failed checks retry on the next poll. The device's cached result is read every minute.
WLAN Channel Util | Shows how saturated the channel is
Traffic Sensor | Shows a count of bytes sent over the wlan or lan interface
Connected Clients Sensor | Shows a count of the total number of connected clients. Its `connected_clients` attribute lists the wireless clients currently associated with this access point, including MAC/IP address, hostname, SSID, radio, OS, mode, VLAN, and username when available. Client connections and disconnections are also shown in the access point's Activity feed.
IP Address Sensor | Shows the device IP address
MAC Sensor | Shows the device MAC

The Firmware update entity appears in Home Assistant's Updates view when the AP
reports a newer firmware version. It displays installed and available versions
and supports the **Install** action in Home Assistant. Reload the integration or
restart Home Assistant after upgrading to add this entity to existing devices.
Its visibility also follows Home Assistant's entity and update display settings.

Available firmware also creates a notification in Home Assistant's notification
bell, with the device name, installed and available versions, and a link to the
AP. Configure each AP to enable or disable firmware bell notifications (enabled
by default). Dismissed versions stay dismissed across integration reloads and
Home Assistant restarts; a different advertised version can notify again. This
does not hide the Firmware update entity or prevent installation. The
notification clears when the AP reports no update is available.

The existing Update sensor reports `1` when firmware is available and `0` when the device
reports no update. It is unknown until a valid result is received, and retains
the last valid result if a later response omits firmware information. Firmware
installation can be started from the native Firmware update entity or the AP's
web interface. The AP downloads the latest version it advertises from NETGEAR;
selecting arbitrary firmware files or versions and making backups are not
supported. Installation restarts the AP and temporarily disconnects its clients.
HA keeps the install action in progress while monitoring download, flashing and
the AP's return with the target version (up to 15 minutes). A timeout or lost
connection does not resend the install command; check the AP before retrying an
unconfirmed installation. Unloading the integration cancels local monitoring,
but cannot stop an upgrade already running on the AP. The access point needs
Internet access to check NETGEAR's firmware server and download the firmware.

# Local development

Client Activity entries use the access point's reported hostname when available.
If it is missing or is just the client's MAC address, the integration looks for
a Home Assistant device registered with that MAC and uses its name (preferring
a user-assigned name). Without a matching name, it falls back to a meaningful
username or the MAC address. This affects new Activity entries; existing entries
are not renamed.

If you wish to work on this component, the easiest way is to
follow [HACS Dev Container README](https://github.com/custom-components/integration_blueprint/blob/master/.devcontainer/README.md)
. In short:

* Install Docker
* Install Visual Studio Code
* Install the devcontainer Visual Code plugin
* Clone this repo and open it in Visual Studio Code
* View -> Command Palette. Type `Tasks: Run Task` and select it, then click `Run Home Assistant on port 9123`
* Open Home Assistant at http://localhost:9123

# Debugging

Add to your configuration.yaml:

```yaml
logger:
  default: info
  logs:
    custom_components.netgear_wax: debug
```


### Polling and connection settings

Use **Configure** on an integration entry to change polling intervals (seconds):

| Setting | Default | Allowed range |
| --- | --- | --- |
| AP status | 60 | 10–3,600 |
| Connected clients | 60 | 30–86,400 |
| Firmware checks | 21,600 (6 hours) | 300–604,800 |

Client and firmware intervals must be at least the status interval. They run on
status refreshes, so intervals are rounded up to the next status refresh. For
slow APs or several APs, try a connected-client interval of 300 seconds. Requests
within each AP refresh are serialized. A failed client-list refresh retains the
previous list and does not make AP status unavailable or report false client
disconnections. The client sensor exposes `clients_last_updated` and
`clients_update_failed` so automations can check whether the list is stale.
Firmware checks that fail are retried on the next status refresh.

Use the entry menu's **Reconfigure** action to change its address, HTTPS port or
administrator credentials. Leave the password blank to keep the saved password.
The integration verifies the AP's MAC address before saving changes, preserving
existing devices, entities and options. Explicitly rejected credentials also
start Home Assistant's reauthentication flow; network outages and malformed
responses remain connection errors rather than password prompts.


### Reboot button

Each AP has a **Reboot** button under its device controls. Pressing it restarts
the AP and temporarily disconnects its clients. The integration sends the same
command as the AP web interface and resumes polling normally after the AP
returns. It does not wait for or confirm completion of the restart. An uncertain
response is reported as an error; check the AP before trying again. Reboot is
blocked while the integration is installing firmware. The button platform can
be disabled in Configure independently of firmware bell notifications.

### AP uptime

Each access point has an **Uptime** diagnostic sensor, enabled by default when
the Sensor platform is enabled, showing the elapsed time
since its last reboot. It uses device-reported system uptime, updates with the
AP status polling interval, and resets when the AP restarts. No SNMP or SSH is
required. The native unit is seconds; Home Assistant can display another duration
unit. The default display is hours with one decimal place (for example, **46.7 h**).
Existing entities may retain their saved unit; change it in the entity settings
if needed. WAX firmware that reports only days/hours/minutes retains that resolution.

Supported sources are the WAX/WAC5xx/WBE JSON API, WAC104 system status, the
WAX220/WAX214v2 device-info read action, and original WAX214 LuCI system status.
The CGI/LuCI families make one additional read per status refresh when their
uptime action is available. Missing, unsupported or malformed uptime is shown as
unknown without making basic monitoring unavailable. Uptime is not estimated
from Home Assistant's runtime or carried forward after a failed read.

### WAC104 support and additional controls

Basic WAC104 monitoring has been confirmed by an owner. Select **WAC104 (HTTP)**
in manual setup and use the HTTP port (normally **80**). Credentials use HTTP
Basic authentication without transport encryption; use a trusted local network.
Existing WAC104 entries keep their identity and settings after upgrading.

Additional controls are based on inspection of **V1.0.4.21 firmware** and still
need device-owner validation:

- **Reboot** uses the CGI reboot command and a fresh session SID. An uncertain
  response is reported as an error and is not automatically resent.
- **2.4 GHz radio** and **5 GHz radio** switches turn the entire band on or off,
  affecting all SSIDs/clients on that band. They do not edit individual SSID
  profiles. Changes preserve the current advanced form settings, use fresh SID
  fields, and are verified by reading back radio state. Failed advanced-page
  reads leave basic monitoring working and radio state unknown.
- **Firmware availability and installation** use the AP's online check and its
  advertised firmware offer. Installation is offered only for the version the
  AP advertises, and success requires the same MAC returning with that version.
  No arbitrary file upload or version selection is supported. Internet access
  from the AP is required for its firmware checks/downloads. The existing HA
  update entity and bell-notification preferences apply.
- **TX/RX packet counters and byte-rate sensors** expose the statistics page's
  actual values for LAN and both radios. Byte rates use B/s and packet counters
  use packets. WAC104 does not expose verified cumulative byte totals or channel
  utilization through this page; those metrics are not fabricated. Missing
  statistics become unknown without making basic device monitoring unavailable.
- **Discovery** recognizes `wac104*` DHCP hostnames after verifying its public
  model endpoint. For static IPs or renamed devices, Find access points supports
  an explicit **HTTP (WAC104)** scan with port 80 (or a configured HTTP port).
  Probes never send credentials, follow redirects or downgrade existing HTTPS
  entries. Manual setup remains available if the model endpoint requires login.

Reboot and radio writes are blocked during firmware installation. If an upgrade
cannot be confirmed, that guard remains until the expected version is observed;
check the AP before reloading the integration to clear an uncertain operation.
An integration reload stops local monitoring, not an upgrade already running
on the AP. Firmware monitoring is bounded to 15 minutes; radio readback to two
minutes. Changing radios temporarily disconnects clients.

Client details, activity and optional cross-AP presence tracking continue to work.
Wireless client IP addresses remain empty when the firmware omits them. Please
report new-control results on issue #25 with firmware version and sanitized
errors, omitting credentials, SID values and private network identifiers.


### Experimental WAX220 support

Select **Enter manually → WAX220 (experimental, HTTPS, read-only)** and enter
its local administrator credentials and HTTPS port (normally **443**). Its stock
management protocol differs from the WAX6xx family. Existing entries continue
using their saved device family; WAX220 does not reuse the WAX6xx JSON API.

This adapter is based on static inspection of NETGEAR's **WAX220 V1.0.3.6**
firmware. It has **not been validated on physical hardware**. It reads the AP
name, Ethernet MAC, serial number, installed firmware and wireless clients
(including hostname, IP, SSID and radio where provided). Its connected-client
count covers wireless clients only. Missing client data retains the previous
list rather than reporting false disconnects.

Reboot, SSID changes, firmware checks/installation and traffic sensors are not
exposed. DHCP discovery and Find access points recognize WAX220 login pages
and select the appropriate device family. Reconfigure and reauthentication preserve the selected family. Expired
sessions are renewed once. If another administrator session is reported, the
integration does not force a takeover: log out of the web UI and retry setup.

For issue #31 validation, report installed firmware, manual setup results and
whether device information/client lists match the web UI. Older firmware may
use different login or response formats. Omit passwords, anti-CSRF tokens,
cookies and complete network captures containing credentials.

### Experimental WAX214 and WAX214v2 support

The two hardware revisions use different management protocols. Choose the
matching **Device family** during manual setup:

| Device | Selection | Inspected firmware | Protocol |
| --- | --- | --- | --- |
| Original WAX214 | WAX214 original (experimental, HTTPS) | V2.1.1.3 | LuCI login at `/cgi-bin/luci`, `sysauth` cookie and `stok` URL token |
| WAX214v2 | WAX214v2 (experimental, HTTPS, read-only) | V1.0.2.5 | Token-based CGI login, matching the inspected WAX220 protocol |

Use the local administrator credentials and HTTPS port (normally **443**).
Neither revision requires enabling SNMP or SSH. Existing entries retain their
saved device family. The integration does not automatically try multiple login
protocols. DHCP discovery and Find access points recognize both WAX214 revisions
and preselect their device family, including APs that serve a login-page redirect
at the root address.

Both adapters expose device identity, installed firmware and wireless clients.
The original WAX214 also attempts to enrich associations with hostname, IP and
OS information; if that optional endpoint fails, those fields remain empty.
Unspecified client addresses such as `0.0.0.0` are left empty. Monitor-only
scanning radios do not contribute clients or prevent a successful refresh.
The connected-client count covers wireless associations only. The original
login reproduces the firmware's MD5 transformation of the password plus a
newline over HTTPS; it does not retry using plaintext authentication.

Firmware availability and installation remain hidden for both revisions, and
WAX214v2 stays read-only (Wi-Fi changes for the original WAX214 are described
[below](#changing-wi-fi-settings-original-wax214-optional)). Original WAX214
provides additional read-only memory, CPU, radio, client signal, LAN traffic
and per-SSID diagnostic sensors. Traffic processing accounts for
32-bit counter wraps using the retained samples; gaps outside the AP's history
cannot be recovered and show unknown for that poll.

The original WAX214 also has two optional controls, both **disabled by
default**; enable the entities you want. The **status LED switches** (power,
LAN, 2.4 GHz WLAN, 5 GHz WLAN) read the AP's state at most every few minutes
while enabled, change one LED at a time (the AP applies it immediately) and
fail unless a read-back confirms the change. The **Reboot** button restarts
the AP and disconnects every client for about two minutes. The AP's restart
page also holds a factory-reset button; the integration only ever sends the
reboot field. Authentication can be renewed before submission, but the reboot
command is never retried automatically. Success requires the AP's reboot
countdown acknowledgement; a lost or unrecognized reply is reported as
uncertain, so check the AP before trying again. The button does not wait for
the AP to finish restarting.

Not exposed on the original WAX214: blocking a client. The page's "Kick" adds
the client's MAC address to that SSID's deny list and enables deny mode, a
persistent block that only takes effect through Save & Apply.

#### Changing Wi-Fi settings (original WAX214, optional)

The original WAX214 can change a few Wi-Fi settings from Home Assistant with the
`netgear_wax.set_wifi` service: switch a network on or off per band, hide its
name, rename it, set a new WPA2 password and set the transmit power. One call
stages everything and applies it with a single Wi-Fi restart (about a minute,
every client is disconnected). Two more services discard pending changes and
start saved ones. The fields, the safety rules, the limits and what was tested
are described in [README_WAX214.md](https://github.com/rroller/netgear/blob/main/README_WAX214.md).

**Both revisions have owner-reported hardware validation:**

- **WAX214v2 V1.0.2.5:** identity, 34 wireless clients, clean installation,
  reload, and recovery after restarting the AP.
- **Original WAX214 hardware 1.0 / V2.1.1.3:** two APs, matching device identity
  and per-band client counts, reload with stable entity IDs, coexistence with
  browser sessions, and automatic recovery after an AP reboot. This uses the
  monitor-radio fix above. Standalone idle-session expiry remains untested.

These results are from [issue #14](https://github.com/rroller/netgear/issues/14).
Older firmware can differ. WAX218 is not claimed as supported by these adapters.

Browser session behavior differs between revisions and firmware. WAX214v2 has
reported rejecting HA login while a browser administrator session is active;
original WAX214 testing allowed both sessions. If setup reports a busy session,
log out of the browser UI to let HA recover. The integration does not
terminate another administrator session automatically.
Read-only families hide unsupported control and firmware options. Device info
now includes the serial number when the AP supplies it. Enter a bare hostname or
IP address in setup, with the port in its separate field.

For issue #14 validation, include hardware revision, firmware version, selected
device family, setup results and whether the displayed information matches the
web UI. Omit passwords, password hashes, cookies, `stok` URL tokens, anti-CSRF
tokens and unredacted browser captures.

### Experimental EAX15 extender support

Select **Enter manually → EAX15 extender (experimental, HTTP port 80 or HTTPS
port 443)** and enter the extender's administrator password and port: **80** for
plain HTTP, or **443** for HTTPS (the extender's certificate is self-signed and
is not verified). Prefer 443: over plain HTTP the sign-in password is only
base64-encoded on the network. The adapter
follows the extender's own web pages, as inspected on an EAX15 running
**V1.0.3.36**, and has been tried on that one unit only. Other firmware may
differ. Firmware checks and installation are not offered.

The extender allows **one administrator session at a time** and signs it out
after about four minutes of inactivity. While you are logged in to its web page
or phone app, the integration cannot log in. If that blocks setup or a later
refresh, the integration raises a **Repairs** message asking whether to take
over the session; nothing is signed out unless you confirm it. Log out of the
other session first if you want to keep it.

Read-only entities (new ones are **disabled by default**; enable what you want):

- Per band (2.4 GHz and 5 GHz): uplink rate and channel, uplink connected,
  network name, guest network name, security, broadcasting, guest network on,
  and client count.
- Client signal: the average signal of the connected clients in dBm, with each
  client's own reading in the `clients` attribute (not recorded in history).
- Connected clients, with the usual presence tracking.
- Whether access control is on, for the main and the guest network.

Controls, all **disabled by default**:

- **Status LED** switch. The extender does not report the LED state, so the
  switch shows an assumed state until you use it. The power light is not
  affected.
- **Guest Wi-Fi** switch per band. It re-saves the guest settings exactly as the
  extender's page does and takes up to about 30 seconds. It refuses to switch on
  a guest network that is open or has no passphrase.
- **Access control** switches (main and guest). They only switch the extender's
  access control on or off; the block list is re-sent unchanged and the new state
  is confirmed from the extender.
- **Reboot** button. The extender restarts and disconnects its clients for a
  couple of minutes. The command is never retried automatically. The page's
  neighbouring factory-reset and backup actions are never used.

Change a guest network's name and/or passphrase with the
`netgear_wax.set_guest_wifi` service (target the extender device, then give
`band` and `name`, `password` or both). `band` is `2.4GHz`, `5GHz` or `both`;
`both` gives the two guest networks the same name and passphrase in a single
change (the extender does not itself move devices between bands). The whole guest form is re-saved with
only those values replaced, and the result is confirmed by re-reading the
extender's guest page. Names must be 1 to 32 and passphrases 8 to 63 printable
ASCII characters, without backslash, quote, backtick or angle brackets, and a
guest name must differ from the main network names. The passphrase is never
stored in an entity or written to the log; the extender applies the change for
up to about 30 seconds and guests on that band have to rejoin.

Block or allow one client with the `netgear_wax.set_client_access` service
(target the extender device, then give `mac_address`, `blocked` and optionally
`network`: `main` or `guest`). The extender keeps a **deny list**: switching
access control on blocks nobody by itself. The service needs access control to be
on for that network, re-sends every other entry unchanged, and confirms the
result. A client must be connected to be added to the list, and the list is
limited by the extender (about 64 entries). On one unit, blocking a connected
laptop made the extender drop it within a couple of minutes, after which it
connected to another access point. Blocked clients that are no longer connected
stay in the extender's list but are not reported as connected clients.

Like the WAX214 services, both services require an administrator account.

Not exposed: changing the main Wi-Fi (name, passphrase, security), firmware
updates, and the extender's other pages. The firmware reports no uptime and no
traffic counters, so none are shown. Setups with Smart Connect (one name on both
bands) were not tested with the guest switches.

### Optional client presence tracking

Open **Configure** on an integration entry, enable **Client presence tracking**,
select the clients to track (or enter their MAC addresses), and set the
**Disconnect grace period**. Tracking is off by default; only selected clients
get `device_tracker` entities. Each client should be selected on **one entry**.
That entry owns its tracker, while **every enabled AP entry** contributes its
wireless-client sightings, even when tracking is disabled on those other entries.
Disabling/removing the owning entry also unloads its trackers.

A tracker reports `home` as soon as any AP freshly reports its MAC. When all
enabled APs have fresh, successful client reads and none reports that MAC, the
tracker waits the grace period before reporting `not_home`. A sighting during
that period cancels departure, allowing a client to roam without a false away
transition. The default grace period is **180 seconds**, configurable from
0–3,600 seconds. Choose a value longer than the **slowest AP's connected-client
polling interval** plus scheduling allowance; increase it if you use slower client
polling. Detection latency includes both client polling and the grace period.

Failed reads and cached/stale lists do not confirm absence. If there is no fresh
positive sighting and any enabled AP has missing, failed or expired data, the
tracker becomes **unavailable**, preserving its last known connection state,
rather than reporting away. APs still setting up or awaiting authentication also
prevent a confirmed departure. Disable unused AP entries if they should no longer
participate. Snapshot freshness expires after two configured client intervals,
one status interval and 30 seconds of allowance. Successful reads renew it;
ordinary status polls do not. Polling failures invalidate it immediately.

The same MAC keeps one tracker identity across APs. Attributes include the
current/last access point and its MAC, SSID, radio, `last_seen`,
`last_known_connected`, and `pending_disconnect`. During grace or an outage,
connection details describe the last sighting. Restored last-known-home state
receives a fresh grace period after confirmed absence, including after a reload
or HA restart; restored state never overrides missing-data availability.
Trackers use Home Assistant's router source type and can be assigned to a Person.
They do not create per-AP copies of client devices. Trackers reuse normal AP
coordinator polls, including when AP sensor entities are disabled, rather than
sending per-tracker requests. Disabling automatic polling in HA also prevents
routine presence updates for that AP.

MAC randomization can change the identity a client presents to the network; select
its stable per-network MAC. This is network association presence, not a guarantee
that a sleeping device or its owner is physically home. Existing AP sensors,
client activity events and polling settings remain available independently.
