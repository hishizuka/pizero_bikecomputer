[Back to software_installation.md](software_installation.md)

# ThingsBoard Live Track setup

## Table of Contents

- [About Live Track](#about-live-track)
- [Dashboard template](#dashboard-template)
- [Create an account and device](#create-an-account-and-device)
- [Find your Cloud server](#find-your-cloud-server)
- [Configure Pizero Bikecomputer](#configure-pizero-bikecomputer)
- [Import and connect the dashboard](#import-and-connect-the-dashboard)
- [View the dashboard on your phone](#view-the-dashboard-on-your-phone)
- [Configure dashboard messages](#configure-dashboard-messages)
- [Allow messages without signing in](#allow-messages-without-signing-in)
- [Test dashboard messages](#test-dashboard-messages)
- [Enable and verify Live Track](#enable-and-verify-live-track)
- [Data and transport](#data-and-transport)
- [Map behavior and customization](#map-behavior-and-customization)
- [Public sharing](#public-sharing)

## About Live Track

[ThingsBoard](https://thingsboard.io) is an open-source IoT platform. Pizero
Bikecomputer uses it to publish the current ride values, recorded track, and
loaded course to a web dashboard.

This guide uses the [ThingsBoard Cloud Free plan](https://thingsboard.io/pricing/).
You can view the dashboard in a browser or in the
[ThingsBoard Cloud mobile app](#view-the-dashboard-on-your-phone).

## Dashboard template

Use the JSON files from the same checkout as the bikecomputer software.
If downloading from GitHub, use **Download raw file** for each file.

| Import order | File | Set up in your ThingsBoard tenant |
|---|---|---|
| 1 | [Widget bundle][widgets-json] | Import once to provide the message composer. |
| 2 | [Dashboard][dashboard-json] | Point the device alias at your bikecomputer. The dashboard includes desktop and mobile layouts. |
| 3A (public messages) | [Public rule chain][public-json] and [uplink decoder][decoder] | Import the chain, then paste the decoder into your own HTTP integration. |
| 3B (signed-in only) | [REST rule chain][rule-chain-json] | Connect this chain to the root chain if you want to use the signed-in route. |

For ride tracking, complete steps 1 and 2. The **Send a message** form appears
with the dashboard, but sending requires [notification setup](#configure-dashboard-messages).
If you already see ride data, you can skip directly to that section.

### Current dashboard

<img width="640" alt="ThingsBoard desktop dashboard" src="https://qiita-image-store.s3.ap-northeast-1.amazonaws.com/0/100741/8c7d1b9b-9b58-4910-89f4-c3bb89fd3e82.png">
<img width="480" alt="ThingsBoard mobile dashboard" src="https://qiita-image-store.s3.ap-northeast-1.amazonaws.com/0/100741/9475bfe5-23b5-4c0c-8609-661946767a58.png">

### Desktop layout

| Section | Layout |
|---|---|
| Map | Recorded track and loaded course, full width |
| History | Heart rate and Power time-series chart, full width |
| Message | Name, message body, and send button, full width |
| Main values | Speed / Heart rate / Power |
| Additional values | Distance / Temperature / Work |

### Mobile layout

The value widgets use a fixed two-column grid:

| Left | Right |
|---|---|
| Speed | Distance |
| Heart rate | Temperature |
| Power | Work |

The map remains taller than a value row, and the heart-rate/power chart is
shown above the message composer. The message composer is shown full width
above the two-column value grid.

### Device Entity Alias

The exported JSON intentionally contains the zero UUID
`00000000-0000-0000-0000-000000000000` instead of a real ThingsBoard device
Entity UUID. This prevents a repository export from identifying the source
device.

After importing the dashboard, connect its `Pizero Bikecomputer` Entity Alias
to your own device. The widgets will not receive data before this is done.

## Create an account and device

1. Sign up for **Free** in [North America](https://thingsboard.cloud/signup)
   or [Europe](https://eu.thingsboard.cloud/signup), verify your email and sign in.
2. Open **Entities > Devices**.
3. Add a device. `Pizero Bikecomputer` is the recommended device name.
4. Open the new device and select **Copy access token**.

The access token authenticates data uploads. Treat it as a secret.

## Find your Cloud server

Open **Entities > Devices** and select your bikecomputer. Read the hostname
in the browser address bar. For example, if the URL starts with
`https://eu.thingsboard.cloud/`, enter `SERVER = eu.thingsboard.cloud`.
Use only the hostname, without the scheme, port, path or trailing slash.

| Cloud region | `SERVER` in `setting.conf` (HTTPS) | MQTT broker (TLS, port 8883, selected automatically) |
|---|---|---|
| North America | `thingsboard.cloud` | `mqtt.thingsboard.cloud` |
| Europe | `eu.thingsboard.cloud` | `mqtt.eu.thingsboard.cloud` |

Use the region where the device is registered. You can also check the HTTP
and MQTT examples under **Check connectivity** on the device page. Only the
HTTPS hostname goes in `SERVER`. Keep the example commands private because
they may contain the device token.

## Configure Pizero Bikecomputer

Stop the application before editing `setting.conf`. Set the server and device
token together. If you used the retired Live Demo, replace its token with the
new Cloud device token. The example below uses North America. For Europe,
use `SERVER = eu.thingsboard.cloud`.

```ini
[THINGSBOARD_API]
SERVER = thingsboard.cloud
TOKEN = YOUR_DEVICE_ACCESS_TOKEN
STATUS = False
```

The server is blank by default to prevent sending an existing token to a new
host. Restart the application after editing. Leave `STATUS` off until you
are ready to share ride and location data with your Cloud account.

Install dependencies with `install.sh`. Live Track requires the
`tb-mqtt-client` package installed by that script.

Do not put the access token in dashboard JSON, documentation, command output,
or a Git commit. `setting.conf` is intentionally excluded from Git.

## Import and connect the dashboard

1. Open **Resources > Widgets > Widgets bundles** in ThingsBoard.
2. Select **Add widgets bundle > Import widgets bundle** and upload
   [`dashboards/pizero_bikecomputer_widgets.json`][widgets-json].
3. Open **Dashboards > Add dashboard**.
4. Select **Import dashboard** and upload
   [`dashboards/pizero_bikecomputer.json`][dashboard-json].
5. Open the imported **Pizero Bikecomputer** dashboard and enter edit mode.
6. Open **Entity aliases** and edit the `Pizero Bikecomputer` alias.
7. Set **Filter type** to **Single entity**, **Type** to **Device**, and
   **Device** to the device created above.
8. Save the alias, save the alias list, then apply the dashboard changes.
   Reload and check that the **Device** field still shows the selected device.

ThingsBoard menu placement and icon shapes can differ by release, but the
required operation is always to replace the zero-UUID single-device alias with
your device.

## View the dashboard on your phone

1. Install **ThingsBoard Cloud** from [Google Play](https://play.google.com/store/apps/details?id=org.thingsboard.cloud)
   for Android or the [App Store](https://apps.apple.com/us/app/thingsboard-cloud/id6499209395)
   for iPhone or iPad.
2. Choose the [region where you registered your device](#find-your-cloud-server)
   (**North America** or **Europe**) and sign in with the same Cloud account
   you use in the browser. The device access token belongs in `setting.conf`.
3. Open **Dashboards** and select **Pizero Bikecomputer**. You can keep the
   dashboard private.

The app is optional for Live Track uploads. To receive messages from the
dashboard, allow notifications for ThingsBoard Cloud on your phone and
complete the notification setup below. You can skip it for viewing rides.

## Configure dashboard messages

Use a tenant administrator account. Set up the rider below, then choose
one route per dashboard. Both routes work while the bikecomputer is offline.
Changing the bikecomputer alias affects the displayed ride, not the recipient.

| Who can send | Instructions | Message composer setting |
|---|---|---|
| Anyone with the public link, including signed-in users | [Set up HTTP Integration](#allow-messages-without-signing-in) | Enter your HTTP integration URL |
| Signed-in administrator only | [Set up REST](#2-connect-the-notification-template-to-the-supplied-chain) | Leave HTTP integration URL empty |

Each rider following this guide uses their own tenant, notification group
and integration. The supplied public route sends to one rider per tenant.
You can leave an existing REST route in place when adding HTTP.

### 1. Choose the recipient and delivery methods

1. Open **Notifications > Recipients > Add recipients**. Name the group
   `Pizero Bikecomputer owner`.
2. Select **Platform users**, set **User filter** to **User list**, select
   only the rider's account and click **Add**. Check the selected account
   before saving. The initial **All users** filter includes everyone.
3. Open **Notifications > Templates > Add template**. Name the template
   `Pizero Bikecomputer message` and select **Rule node** as its type.
4. Enable **Web** and **Mobile app**, then click **Next**. In **both**
   sections enter `${notify_title}` for **Subject** and `${notify_body}` for
   **Message**, including the dollar signs and braces. Save the template.

For public messages, **skip the two REST steps below** and go to
[Allow messages without signing in](#allow-messages-without-signing-in).

### 2. Connect the notification template to the supplied chain

1. Open **Rule chains > Add rule chain > Import rule chain** and import
   [`dashboards/pizero_bikecomputer_rule_chain.json`][rule-chain-json].
   Save **Pizero Bikecomputer Notifications** as a separate chain. Keep the
   existing root chain in place. If the notification chain already exists,
   open it instead of importing a second copy.
2. Reopen the saved chain and double-click **Send to ThingsBoard Live**.
   This is the node label in the JSON. The phone app is **ThingsBoard Cloud**.
3. Select **Pizero Bikecomputer message** under **Template** and
   **Pizero Bikecomputer owner** under **Recipients**. The file uses placeholder
   IDs ending in `0001` and `0002`. They may appear as empty fields after import.
4. **Apply the node changes** using the check mark in the node panel. Close
   the panel, then **save the chain** using the check mark on the canvas.
   Reload and reopen the node to confirm that both selections persisted.

### 3. Route dashboard requests from the root chain

1. Open the existing **Root Rule Chain**. Add a **Rule chain** node from
   **Flow**. Set its name and target to **Pizero Bikecomputer Notifications**.
2. Drag from the output of **Message Type Switch** to the input of the new
   node. Select only **REST API request** as the link label and click **Add**.
   Preserve the existing telemetry, attribute and RPC connections. If you
   already have a custom REST route, integrate the notification filter into
   that route so only one handler replies to each request.
3. Save the root chain. Reload it and check that the new connection is present
   exactly once. Reuse this connection when updating the dashboard.

## Allow messages without signing in

The [Cloud Free plan](https://thingsboard.io/docs/paas/reference/subscriptions/)
allows one integration, three rule chains and five devices. This setup uses
one HTTP integration, one uplink converter, one additional chain, and one
virtual device with its own profile. If the integration slot is already in
use, check what depends on it before making changes. Keep the bikecomputer
and its existing profile unchanged.

### Update an existing composer

Skip this section if **Edit widget > Appearance** already shows
**HTTP integration URL**. Keep your existing dashboard and alias.

1. Export your existing **Message composer** widget as a backup. Under
   **Resources > Widgets**, open **Message composer > Edit widget**.
2. In **Settings form > Add property**, choose **Text**, set **Id** to
   `inboxUrl` and **Name** to `HTTP integration URL`. Leave it optional and
   the default value blank.
3. From the repository root, run the following command to print the updated
   JavaScript. Copy the output into the widget's **Javascript** editor,
   replacing the old script. Click **Run**, check the preview and **Save**.
   This updates all references to this widget in your tenant. Existing
   dashboards with an empty URL continue to use REST.

```sh
python3 -c 'import json; print(json.load(open("dashboards/pizero_bikecomputer_widgets.json"))["widgetTypes"][0]["descriptor"]["controllerScript"])'
```

### Create the private inbox

1. [Create the rider group and template](#1-choose-the-recipient-and-delivery-methods)
   if needed. Reuse them if signed-in messages already work.
2. In **Rule chains > Add rule chain > Import rule chain**, import
   [pizero_bikecomputer_public_rule_chain.json][public-json] as
   **Pizero Public Messages**. Leave the root chain unchanged.
3. On **Send to ThingsBoard Live**, select the template and recipient group,
   then save and verify them as in [REST steps 3–4](#2-connect-the-notification-template-to-the-supplied-chain).
   Check that **True** leads to **Limit inbox bursts**, then **Success** to
   **Send to ThingsBoard Live**.
4. In **Device profiles**, create `Pizero Inbox` with **Default rule chain**
   set to **Pizero Public Messages**. Under **Devices**, create a device named
   `Pizero Message Inbox` using that profile. Keep this device private.
   Use these exact names because the decoder and filter check them.

### Connect the form

1. Open **Integrations > Add integration**. Choose **HTTP**, name it
   `Pizero Public Inbox`, enable the integration and turn off
   **Allow create devices or assets**. The inbox device already exists.
2. Under **Uplink data converter**, choose **Create new** and **TBEL**.
   Replace the entire sample decoder body with the contents of
   [pizero_bikecomputer_uplink.tbel][decoder]. Skip the downlink converter.
3. On **Connection**, keep the HTTPS base URL for your region, leave
   **Execute remotely** and **Headers filter** off, and keep the default
   HTTP 204 response. Click **Add**. Open the saved integration and copy
   **HTTP endpoint URL**. It ends in `/api/v1/integrations/http/<UUID>`.
4. Open your dashboard in **Edit mode**. Hover over **Send a message**,
   select its pencil icon, and paste the full URL in **Appearance > HTTP
   integration URL**. Select **Apply**, close the widget panel, and click
   **Save** on the dashboard. Reload and check the setting. Visitors only
   fill in **Name** and **Message**.
5. [Test the form](#test-dashboard-messages) before sharing. Configure
   [public access](#public-sharing) separately when you are ready.

**Treat the endpoint as public.** Anyone who can read the widget settings
or inspect a submission can reuse the URL outside the dashboard. Never put a
device token, account credential or private header in this field. Keep your
configured dashboard export private. Share the blank template in this repo.

The [HTTP integration](https://thingsboard.io/docs/paas/user-guide/integrations/http/)
accepts requests before it checks the decoder and notification rules. The
decoder chooses the inbox and accepts only the message fields. The sender
cannot choose a device or recipient. The
[deduplication node](https://thingsboard.io/docs/paas/reference/rule-engine/nodes/transformation/deduplication/)
waits three seconds and forwards only the first valid message in that window
across **all visitors**, even if their messages differ. This reduces repeated
notifications. Direct requests still count against Cloud quotas.

To stop submissions, disable **Pizero Public Inbox** in **Integrations**.
Making a dashboard private alone leaves a previously copied endpoint usable.
To restore signed-in sending, clear the widget URL and configure the REST route
above. Replacing a disclosed endpoint requires updating all widgets using it.

## Test dashboard messages

Sign in and send a unique short message once. Allow a few seconds, then check
**Notifications > Inbox** for the exact text. For a public dashboard, open its
**Public link** in a private browser window with no Cloud login and repeat
with a different message. Wait more than three seconds between submissions.

| Result | Meaning or next check |
|---|---|
| **Accepted** | HTTP 204 or 200. The integration accepted the request. Check the rider's Inbox for actual delivery. |
| **Accepted** but missing notification | Check the three-second window, converter events, exact device and profile names, default chain, filter and notification recipients. |
| **Check inbox URL** or **Send failed** | Verify the full North America or Europe Cloud endpoint, integration status and header settings. A public viewer using the blank REST configuration may see HTTP 404. |
| **Delivery unknown** | Network failure or timeout. Check the Inbox before retrying to avoid duplicates. |
| **Sent** | The signed-in REST chain replied. If it times out, check the root REST link and **Return send result**. |
| Inbox works but no phone alert | Check the template's **Mobile app** channel, the app's account and region, and phone notification permissions. |

For Android forwarding, also allow ThingsBoard Cloud notifications in Gadgetbridge.

### Message fields

The dashboard composer contains two input fields:

- **Name** is optional and limited to 64 characters. The public route uses
  `Ride - <name>` or `Ride - Guest`. Names are unverified. The signed-in
  route uses the name or `ThingsBoard`. The form retains the name.
- **Message** is required and limited to 500 characters. It is cleared after a
  successful send.

On both desktop and mobile layouts, the composer is placed between the
heart-rate/power history chart and the current-value widgets. On mobile, the
**Send** button is shown beside **Name** so that it remains visible while
editing the message. On desktop, **Name** and **Message** are single-line
fields with the same height. On mobile, **Message** remains taller for
multi-line input.

## Enable and verify Live Track

For a local functional check, start the application in demo mode:

```bash
python3 pizero_bikecomputer.py --demo
```

Then:

1. Make sure Speed, Heart rate, or Power has a usable value.
2. Start recording.
3. Open **Menu > Connectivity > Live Track** and enable **ThingsBoard**.
4. Wait for the next upload. The normal network interval is 180 seconds.
5. In ThingsBoard, open the device's **Latest telemetry** view and confirm the
   keys listed below.
6. Open the dashboard and confirm the values and recorded track.

If the ThingsBoard Live Track toggle is disabled, check that the device token,
server, and `tb-mqtt-client` package are available, then restart the
application.

## Data and transport

### Time-series telemetry

The following values are sampled at equal subdivisions of each interval and at
the interval end. `LIVETRACK_SAMPLE_COUNT` in `modules/helper/livetrack.py`
controls the number of samples shared by ThingsBoard and Garmin LiveTrack. Its
default value is `4`, so samples are taken every 45 seconds and uploaded
together every 180 seconds:

| Key | Meaning | Unit or format |
|---|---|---|
| `timestamp` | Display timestamp | `MM/DD HH:MM` |
| `speed` | Current speed | km/h, integer |
| `distance` | Accumulated distance | km, one decimal place |
| `heartrate` | 60-second average heart rate | bpm |
| `power` | 60-second average power | W |
| `work` | Accumulated work | kJ |
| `temperature` | Current temperature | °C |
| `latitude` | Current latitude | decimal degrees |
| `longitude` | Current longitude | decimal degrees |

The map's recorded track uses the time-series `latitude` and `longitude`
values. With the default settings, the visible track therefore has points about
45 seconds apart, uploaded in 180-second batches. It is not the application's
one-second ride log. A failed batch is not carried into the next interval.

### Course attribute

The loaded course is stored as the client attribute `course_path`. It is one
ordered polyline containing `[latitude, longitude]` pairs:

```json
{
  "course_path": [
    [35.0, 139.0],
    [35.1, 139.1]
  ]
}
```

Loading or replacing a course overwrites this attribute. Clearing the course
sends an empty array:

```json
{
  "course_path": []
}
```

Only the current course is retained. Loading or clearing a course queues the
update without performing network I/O. After START, the update is attempted
after a successful telemetry upload and remains pending for the next LiveTrack
interval if it fails. Coordinates are rounded to five decimal places. Routes
whose compact JSON approaches ThingsBoard's default 65,536-byte MQTT message
limit are reduced to the largest evenly sampled point set that fits, with 128
bytes reserved for the MQTT topic and packet metadata. Smaller routes retain
every point produced by the course loader. The same bounded payload is used
for Gadgetbridge HTTP so MQTT fallback remains possible.

### Connection order

1. If Gadgetbridge is connected, the program sends telemetry and
   `course_path` through the Gadgetbridge HTTP bridge.
2. If the HTTP request is unavailable or fails, it falls back to ThingsBoard
   MQTT through Bluetooth tethering.

Both Cloud connections use the same device access token and the
[endpoints for your region](#find-your-cloud-server). Keep the token out of logs.

### Dashboard messages

With a URL configured, the composer uses HTTP Integration for every sender
and omits browser credentials. With an empty URL it uses the signed-in Cloud
session. Neither route uses the bikecomputer token.

```text
HTTP Integration -> Pizero Message Inbox -> Pizero Public Messages
Signed-in POST /api/rule-engine/ -> Root Rule Chain -> Pizero Bikecomputer Notifications

Both routes -> rider's Web Inbox and ThingsBoard Cloud mobile notification
            -> optional Gadgetbridge forwarding on Android
```

## Map behavior and customization

The Route Map widget automatically fits its bounds to the available track and
course data. It provides OpenStreetMap, satellite, and hybrid base layers.

The current overlay styles are:

| Overlay | Style |
|---|---|
| Recorded track | Blue `#307FE5`, width 4 |
| Course outline | Dark gray-blue `#435B63`, width 7 |
| Course inner line | Bright cyan `#00D4FF`, width 3 |

The recorded track is drawn over the course so the traveled portion remains
visible when both lines overlap.

To change these settings, edit the **Route Map** widget:

- change the recorded track under **Trips**;
- change the two course layers under **Polylines**;
- change base maps, automatic bounds, or controls under the common map
  settings.

## Public sharing

A public ride dashboard can expose your location, track, course and health
metrics. Review the entire dashboard and group before making them public.
For messages alone, create a separate dashboard with just **Message composer**,
set the same HTTP integration URL, and omit ride widgets and device aliases.

1. In **Dashboards > Groups**, create a group containing only the intended
   dashboard. Check its membership, then choose **Make public** for that group.
2. Open the dashboard details and copy **Public link**. Test it while signed out.
   Ride widgets may need their own device sharing permissions. The message form
   works without sharing either device.
3. Choose **Make private** on the group to withdraw access. Disable the
   integration as well if you want to stop incoming messages.

[Back to software_installation.md](software_installation.md)

[dashboard-json]: ../dashboards/pizero_bikecomputer.json
[widgets-json]: ../dashboards/pizero_bikecomputer_widgets.json
[rule-chain-json]: ../dashboards/pizero_bikecomputer_rule_chain.json
[public-json]: ../dashboards/pizero_bikecomputer_public_rule_chain.json
[decoder]: ../dashboards/pizero_bikecomputer_uplink.tbel
