# Configuration reference

All configuration is done through environment variables, typically via a `.env` file.
Copy [`.env.example`](../.env.example) as a starting point — it lists every option with inline
explanations.

For where the `.env` file lives and how to secure it, see the
[deployment guide](deployment.md#step-4--configuration).

---

## Environment variables

| Variable | Required | Default | Description |
|---|---|---|---|
| `CMK_URL` | Yes | — | Base URL of your Checkmk site, no trailing slash (e.g. `https://checkmk.example.com/mysite`) |
| `CMK_USER` | Yes | — | Username of the Checkmk automation user |
| `CMK_SECRET` | Yes | — | Automation secret of that user |
| `CMK_SITE` | No | *(all sites)* | Site name to filter on; empty shows all sites (see [site filtering](#filtering-by-site-distributed-monitoring)) |
| `CMK_TAGS_INCLUDE` | No | *(no filter)* | Only show services whose host has all of these host tags (see [tag & label filtering](#filtering-by-host-tags-and-labels)) |
| `CMK_TAGS_EXCLUDE` | No | *(no filter)* | Hide services whose host has any of these host tags |
| `CMK_LABELS_INCLUDE` | No | *(no filter)* | Only show services that have all of these host or service labels |
| `CMK_LABELS_EXCLUDE` | No | *(no filter)* | Hide services that have any of these host or service labels |
| `TILE_<n>_NAME`, `TILE_<n>_HOSTS`, … | No | *(no tiles)* | Extra summary tiles (see [custom tiles](#custom-summary-tiles)) |
| `TICKET_PATTERN` | No | `INC` | Ticket prefix used to detect ticket numbers in acknowledgement comments (see [ticket filtering](#ticket-filtering)) |
| `DASHBOARD_TITLE` | No | `Monitoring Dashboard` | Title shown in the navbar and browser tab |
| `DASHBOARD_LOGO` | No | *(default icon)* | Filename of a logo in `static/` (e.g. `logo.svg`); empty uses the built-in icon (see [company logo](#adding-a-company-logo)) |
| `DASHBOARD_USER` | No | *(auth off)* | Username for HTTP basic auth; auth is disabled while this or `DASHBOARD_PASSWORD` is empty |
| `DASHBOARD_PASSWORD` | No | *(auth off)* | Password for HTTP basic auth |
| `SUPPORT_EMAIL` | No | *(hidden)* | Support email shown in the footer |
| `SUPPORT_PHONE` | No | *(hidden)* | Support phone number shown in the footer |
| `CMK_TLS_VERIFY` | No | `false` | Set to `true` to verify the Checkmk server's TLS certificate (off by default for internal self-signed setups) |
| `CMK_CA_BUNDLE` | No | — | Path to a CA bundle file to verify against; takes precedence over `CMK_TLS_VERIFY` |

> **TLS note:** certificate verification is disabled by default because this dashboard typically
> targets internal Checkmk instances with self-signed certificates. Set `CMK_TLS_VERIFY=true`, or
> point `CMK_CA_BUNDLE` at your CA bundle, to enable it.

---

## Ticket filtering

### Alert categorisation

Every non-OK service and every host that is not UP is placed in one of three categories:

| Category | Condition |
|---|---|
| **Critical** | Service CRIT (2) or host DOWN, not acknowledged with a ticket |
| **Warning** | Service WARN (1) or UNKNOWN (3), or host UNREACHABLE, not acknowledged with a ticket |
| **Acknowledged** | Acknowledged **and** the comment contains a ticket number (`TICKET_PATTERN` followed by digits) |

A service only appears under **Acknowledged** if it has both an acknowledgement *and* a comment
containing a ticket number matching the configured `TICKET_PATTERN`.

Hosts appear above the services, with `Host DOWN` or `Host UNREACHABLE` in the service column. The
tag and label filters apply to them too, but a host only has host labels: with a **service** label in
`CMK_LABELS_INCLUDE`, no hosts are shown.

The **Down** tile counts the hosts that are DOWN and not acknowledged with a ticket. They are included
in the Critical count as well. The whole tile blinks red while there is at least one.

### Pasting a full URL as a comment

When acknowledging a service in Checkmk you can paste a full ticket URL as the comment:

```
https://yourcompany.atlassian.net/browse/INC-1234
```

The dashboard automatically extracts only the ticket number and displays:

```
INC-1234
```

Supported input formats in the acknowledge comment:

```
INC-1234
INC0012345
https://helpdesk.yourcompany.com/browse/INC-1234
See ticket INC-1234 for more information
KT1-5542
https://proxymanagedservices.atlassian.net/browse/KT1-5542
```

### Changing TICKET_PATTERN

```env
TICKET_PATTERN=INC     # matches INC-1234
TICKET_PATTERN=KT1     # matches KT1-5542
TICKET_PATTERN=TICKET  # matches TICKET-42
```

The check is case-insensitive. The prefix must be followed by digits, with or without a dash,
and must stand on its own: `INC-1234` and `INC0012345` match, but words like "since",
"incorrect" or "INCIDENT" do not.

---

## Filtering by site (distributed monitoring)

If you run Checkmk in distributed monitoring mode, set `CMK_SITE` to show alerts from only that
site. Alerts from connected remote sites are filtered out.

Leave `CMK_SITE` empty to show alerts from all sites.

---

## Filtering by host tags and labels

Four optional variables narrow down which alerts the dashboard shows. They are evaluated
server-side; nothing from the browser influences them.

| Variable | Matches against | Logic |
|---|---|---|
| `CMK_TAGS_INCLUDE` | host tags (tag groups + aux tags) | every entry must match |
| `CMK_TAGS_EXCLUDE` | host tags | any matching entry hides the service |
| `CMK_LABELS_INCLUDE` | host labels **and** service labels | every entry must match |
| `CMK_LABELS_EXCLUDE` | host labels **and** service labels | any matching entry hides the service |

Entries are separated by commas. One entry may list alternatives with `|` (OR).

| Syntax | Tags | Labels |
|---|---|---|
| `key:value` | tag group `key` has tag id `value` | label `key` has value `value` |
| `key:*` | host has a tag in group `key` | label `key` exists |
| `value` | tag id `value` in any group (aux tags like `snmp`) | label `key` exists, any value |

`*` also works inside a value: `environment:vmware*` matches `vmware_esx` and `vmware_vcenter`.

Tag group and tag **IDs** are used (Setup → Hosts → Tags), not their display titles. Matching
is case-sensitive.

Examples:

```env
# Production hosts in Berlin or Hamburg, but no test systems and nothing owned by team "lab"
CMK_TAGS_INCLUDE=criticality:prod, location:berlin|location:hamburg
CMK_TAGS_EXCLUDE=criticality:test
CMK_LABELS_EXCLUDE=team:lab

# Everything for one customer label, except SNMP devices
CMK_LABELS_INCLUDE=customer:acme
CMK_TAGS_EXCLUDE=snmp
```

An invalid entry (e.g. `criticality:` or `:prod`) stops the app at startup with an error.

---

## Custom summary tiles

Next to Down / Critical / Warning / Acknowledged you can add any number of tiles, each showing the
crit / warn / OK service counts for a group of hosts. Number them; they appear in that order:

```env
TILE_1_NAME=VMware
TILE_1_TAGS=environment:vmware
TILE_2_NAME=Linux in Berlin
TILE_2_TAGS=location:berlin
TILE_2_LABELS=cmk/os_family:linux
TILE_3_NAME=Core network
TILE_3_HOSTS=firewall01, switch-core*
```

| Variable | Selects |
|---|---|
| `TILE_<n>_HOSTS` | host names (as in Checkmk, not the alias), comma-separated, any of them |
| `TILE_<n>_SERVICES` | service names, comma-separated, any of them |
| `TILE_<n>_TAGS` | host tags, [filter syntax](#filtering-by-host-tags-and-labels) above |
| `TILE_<n>_LABELS` | **host** labels, filter syntax above |
| `TILE_<n>_SERVICE_LABELS` | **service** labels, filter syntax above |
| `TILE_<n>_IGNORE_EXCLUDE` | not a selector: exclude entries that do not apply to this tile, see below |

- A tile needs at least one selector. If it sets several, all must match.
- In host and service names `*` stands for any characters, and case does not matter.
- The coloured edge shows the worst state: red, yellow or green. Grey means nothing was counted,
  usually because nothing matches, or the OK count could not be fetched (shown as `–`).
- A host that is DOWN counts as crit, UNREACHABLE as warn, except in tiles with `SERVICES` or
  `SERVICE_LABELS`.
- UNKNOWN counts as warning. Problems acknowledged with a ticket are not counted.
- The `CMK_TAGS_*` / `CMK_LABELS_*` filters apply to tiles too. If those filters use service labels,
  the OK count of tiles without `SERVICES` or `SERVICE_LABELS` ignores that, because it is taken per host.

### Counting excluded services in a tile

To keep something out of the main lists but still count it in a tile, name the exclude entry in
`TILE_<n>_IGNORE_EXCLUDE`. All other excludes keep applying to the tile:

```env
CMK_LABELS_EXCLUDE=type:updates, team:lab

TILE_4_NAME=Windows updates
TILE_4_SERVICE_LABELS=type:updates
TILE_4_IGNORE_EXCLUDE=type:updates
```

Write the entry exactly as in `CMK_TAGS_EXCLUDE` / `CMK_LABELS_EXCLUDE`; an entry that is not there
stops the app at startup, so typos do not go unnoticed. Separate several entries with commas.

A tile without a name or without a selector stops the app at startup with an error.

---

## Adding a company logo

Set `DASHBOARD_LOGO` in `.env` to the filename of your logo and place the file in the `static/`
directory. The logo replaces the default activity icon in the navbar.

### Logo requirements

| | |
|---|---|
| **Format** | SVG (preferred) or PNG with transparent background |
| **Height** | 40 px display size; export PNG at 80 px or higher for retina screens |
| **Width** | Keep under 200 px to avoid crowding the navbar title |
| **Background** | Transparent — the navbar background is dark (`#1a1d27`) |

### Native install

Copy the logo into `static/` and set the filename in `.env`:

```bash
cp /path/to/yourlogo.svg /opt/checkmk-client-dashboard/static/yourlogo.svg
```

```env
DASHBOARD_LOGO=yourlogo.svg
```

Then restart the service:

```bash
sudo systemctl restart checkmk-client-dashboard
```

### Container (Podman / Docker)

Mount the logo into the container's `static/` directory at runtime:

```bash
podman run -d \
  --name checkmk-dashboard \
  --env-file /opt/checkmk-client-dashboard/.env \
  --restart unless-stopped \
  -p 127.0.0.1:9000:9000 \
  -v /opt/checkmk-client-dashboard/yourlogo.svg:/app/static/yourlogo.svg:ro \
  checkmk-dashboard
```

```env
DASHBOARD_LOGO=yourlogo.svg
```

The `:ro` flag mounts the file read-only. Place the logo anywhere on the host and adjust the
source path accordingly.

---

## Security

### Basic auth

Set `DASHBOARD_USER` and `DASHBOARD_PASSWORD` to protect the dashboard with HTTP Basic
Authentication. While either variable is empty, the page is accessible without a password.

> Basic auth is all-or-nothing: anyone who authenticates sees every problem for the configured
> site. It is not a per-customer access boundary. Do not expose this dashboard to the public
> internet (just as you would not do with Checkmk itself).

### Checkmk — read-only access

The application cannot manipulate the Checkmk environment:

- Only **read-only GET requests** are made to the Checkmk REST API
- **No user input** is forwarded to Checkmk — all query parameters are hardcoded in the source
- Checkmk credentials are stored only in `.env` on the server and are **never** sent to the browser
- FastAPI docs and OpenAPI spec are **disabled** (`/docs`, `/redoc` and `/openapi.json` are unavailable)

The automation user in Checkmk has the **Guest** role (read-only), so no write permissions are
granted from the Checkmk side either.
