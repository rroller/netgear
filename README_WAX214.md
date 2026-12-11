# Original WAX214: changing Wi-Fi settings

This page describes the optional Wi-Fi settings of the original WAX214 that Home
Assistant can change. The rest of the integration is described in the
[README](README.md).

Saving in the AP's web UI only *stages* a change. It goes live when the pending
changes are committed and the Wi-Fi services are restarted, which takes about a
minute and disconnects every client. The `netgear_wax.set_wifi` service follows
the same two steps for you: it stages everything you ask for in one call and
applies it with a single restart.

## Services

| Service | What it does |
| --- | --- |
| `netgear_wax.set_wifi` | Changes one SSID profile and/or the transmit power and applies it. Fields: `profile` (1 to 8), `name`, `password`, `hidden`, `enable_2_4ghz`, `enable_5ghz`, `power_2_4ghz`, `power_5ghz` (`full`, `half`, `quarter`). Give at least one change. `profile` is needed for the first five. |
| `netgear_wax.discard_pending_changes` | Throws away everything staged on the AP and not applied, including changes made in its own web page. |
| `netgear_wax.activate_saved_changes` | Restarts Wi-Fi to start changes that were saved but did not start because an apply did not finish. |

These services require an administrator account (or a system automation).

Select the access point as the target device. A name or password applies to
both bands of the profile. The current state is shown by the existing sensors;
the service does not add entities.

## Safety

- Every staging request posts the complete form, because the firmware treats a
  missing per-SSID flag as "disabled", and is accepted only if the AP's own
  pending list shows exactly the requested change. If anything is refused or
  unexpected, nothing is applied. Automatic cleanup only discards verified changes
  staged by this integration. Unknown pending changes require manual review.
- The service refuses to start when the AP already has pending changes that this
  integration did not stage (for example from the web UI). It never discards
  those by itself; use `discard_pending_changes` if you decide to.
- Apply never replays a command that may have been accepted. The restart is sent
  once and the result is confirmed from the running state (networks on or off,
  new names). Hidden flags and power scales are read back from the saved
  configuration. A password cannot be read back, so it is not checked.
- If the reply to the commit is lost, the integration asks the AP whether its
  pending list is empty and reports that the changes may be committed. A session
  that ends while waiting for the restart is renewed once; the restart is never
  sent twice. If the commit succeeded but the restart did not finish, the error
  says so and `activate_saved_changes` starts them; `set_wifi` refuses new
  changes until then. That record is kept in memory only: after a restart of Home
  Assistant, check the AP or restart its Wi-Fi.
- The password is never logged and never part of an error message. A password
  sent from an automation or script is stored in that automation or script and in
  its traces.

## Limits

Only WPA2 passwords can be changed. Security modes, channels and blocking clients
are not exposed. Several profiles can be changed with several calls; each call
restarts Wi-Fi once, so put everything for one apply into a single call.

## Tested

The staging, apply and read-back steps that the service uses were tested on
original WAX214 hardware 1.0 / V2.1.1.3, on one AP, before the service existed:
a rename, hiding and a new password on its guest network; the 2.4 GHz transmit
power set to Quarter and back to Full (this applies to the whole radio, not only
the guest network); and an apply that was interrupted and recovered. The
`set_wifi` service itself, which only combines those steps, is covered by
automated tests against a simulated AP and has not yet been run against
hardware. Other firmware can differ.
