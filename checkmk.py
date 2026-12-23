import asyncio
import httpx2
import json
import logging
import os
import re

logger = logging.getLogger(__name__)

CMK_URL    = os.getenv("CMK_URL")       # e.g. https://checkmk.example.com/sitename
CMK_USER   = os.getenv("CMK_USER")
CMK_SECRET = os.getenv("CMK_SECRET")    # automation secret
CMK_SITE   = os.getenv("CMK_SITE")      # filter on this site (optional)

TICKET_PATTERN = os.getenv("TICKET_PATTERN", "INC")  # prefix of ticket numbers in acknowledge comments

# Prefix as a whole token followed by digits, with or without a dash:
# INC-1234, INC0012345, .../browse/INC-1234 — but not "since" or "INCIDENT".
_TICKET_RE = re.compile(
    rf"(?<![A-Za-z0-9]){re.escape(TICKET_PATTERN)}-?\d+(?![A-Za-z0-9])",
    re.IGNORECASE,
)


# --- Host tag / label filtering ---------------------------------------------
#
# Each variable is a comma-separated list of terms. A term is one or more
# alternatives separated by "|" (OR). An alternative is:
#   key:value   exact match (tag group:tag id, or label key:value)
#   key:*       tag group / label key present, any value
#   value       tags: this tag id in any group (also aux tags like "snmp")
#               labels: this label key present, any value
# "*" in a value stands for any characters, e.g. key:vmware* or vmware*.
# INCLUDE: every term must match (AND). EXCLUDE: any matching term drops the service.
# Labels are matched against host labels and service labels together.

def _parse_filter(raw: str | None, name: str) -> list[list[tuple[str, str | None]]]:
    """Parse a filter env var into terms → alternatives → (key, value|None)."""
    terms = []
    for term in (raw or "").split(","):
        if not term.strip():
            continue
        alts = []
        for alt in term.split("|"):
            alt = alt.strip()
            key, sep, value = alt.partition(":")
            key, value = key.strip(), value.strip()
            if not key or (sep and not value):
                raise RuntimeError(f"Invalid entry {alt!r} in {name}.")
            alts.append((key, value if sep else None))
        terms.append(alts)
    return terms


TAGS_INCLUDE   = _parse_filter(os.getenv("CMK_TAGS_INCLUDE"),   "CMK_TAGS_INCLUDE")
TAGS_EXCLUDE   = _parse_filter(os.getenv("CMK_TAGS_EXCLUDE"),   "CMK_TAGS_EXCLUDE")
LABELS_INCLUDE = _parse_filter(os.getenv("CMK_LABELS_INCLUDE"), "CMK_LABELS_INCLUDE")
LABELS_EXCLUDE = _parse_filter(os.getenv("CMK_LABELS_EXCLUDE"), "CMK_LABELS_EXCLUDE")


def _as_dict(value) -> dict[str, str]:
    """Checkmk returns dict columns as JSON objects; tolerate [[k, v], ...] too."""
    if isinstance(value, dict):
        return {str(k): str(v) for k, v in value.items()}
    if isinstance(value, list):
        return {str(p[0]): str(p[1]) for p in value if isinstance(p, (list, tuple)) and len(p) == 2}
    return {}


def _glob(pattern: str, text: str) -> bool:
    """Exact match, except that "*" in the pattern stands for any characters."""
    return re.fullmatch(".*".join(map(re.escape, pattern.split("*"))), text, re.DOTALL) is not None


def _alt_matches(key: str, value: str | None, mapping: dict[str, str], bare_is_value: bool) -> bool:
    if value is None:
        return any(_glob(key, s) for s in (mapping.values() if bare_is_value else mapping))
    return key in mapping and _glob(value, mapping[key])


def _term_matches(term, mappings: list[dict[str, str]], bare_is_value: bool) -> bool:
    return any(
        _alt_matches(key, value, m, bare_is_value)
        for key, value in term
        for m in mappings
    )


def _passes_filters(ext: dict, tags_exclude=TAGS_EXCLUDE, labels_exclude=LABELS_EXCLUDE) -> bool:
    tags   = [_as_dict(ext.get("host_tags"))]
    labels = [_as_dict(ext.get("host_labels")), _as_dict(ext.get("labels"))]
    for mappings, include, exclude, bare_is_value in (
        (tags,   TAGS_INCLUDE,   tags_exclude,   True),
        (labels, LABELS_INCLUDE, labels_exclude, False),
    ):
        if not all(_term_matches(t, mappings, bare_is_value) for t in include):
            return False
        if any(_term_matches(t, mappings, bare_is_value) for t in exclude):
            return False
    return True


# --- Custom summary tiles ---------------------------------------------------
#
# TILE_<n>_NAME plus at least one selector define a tile; if several selectors
# are set, all must match. Tiles are ordered by <n>; gaps are fine.
#   HOSTS, SERVICES               names (any of them, "*" allowed, case-insensitive)
#   TAGS, LABELS, SERVICE_LABELS  filter syntax above; LABELS means host labels
# The global CMK_* filters apply to tiles too. TILE_<n>_IGNORE_EXCLUDE lists the
# CMK_*_EXCLUDE entries that do not apply to this tile.

_TILE_VAR_RE = re.compile(r"TILE_(\d+)_(NAME|HOSTS|SERVICES|TAGS|LABELS|SERVICE_LABELS|IGNORE_EXCLUDE)")


def _parse_names(raw: str | None) -> list[str]:
    return [n.strip().lower() for n in re.split(r"[,|]", raw or "") if n.strip()]


def _without(terms, ignored):
    """Drop the ignored alternatives from exclude terms."""
    remaining = ([alt for alt in term if alt not in ignored] for term in terms)
    return [term for term in remaining if term]


def _parse_tiles(env) -> list[dict]:
    numbers = {int(m.group(1)): m.group(1) for m in map(_TILE_VAR_RE.fullmatch, env) if m}
    tiles = []
    for _, n in sorted(numbers.items()):
        def filter_var(suffix):
            return _parse_filter(env.get(f"TILE_{n}_{suffix}"), f"TILE_{n}_{suffix}")

        name = env.get(f"TILE_{n}_NAME", "").strip()
        selectors = {
            "hosts":          _parse_names(env.get(f"TILE_{n}_HOSTS")),
            "services":       _parse_names(env.get(f"TILE_{n}_SERVICES")),
            "tags":           filter_var("TAGS"),
            "labels":         filter_var("LABELS"),
            "service_labels": filter_var("SERVICE_LABELS"),
        }
        ignored = [alt for term in filter_var("IGNORE_EXCLUDE") for alt in term]
        if not (name or ignored or any(selectors.values())):
            continue
        if not name:
            raise RuntimeError(f"TILE_{n}_NAME is missing.")
        if not any(selectors.values()):
            raise RuntimeError(
                f"Tile {name!r} needs TILE_{n}_HOSTS, TILE_{n}_SERVICES, TILE_{n}_TAGS, "
                f"TILE_{n}_LABELS or TILE_{n}_SERVICE_LABELS."
            )
        known = [alt for term in TAGS_EXCLUDE + LABELS_EXCLUDE for alt in term]
        for key, value in ignored:
            if (key, value) not in known:
                entry = key if value is None else f"{key}:{value}"
                raise RuntimeError(
                    f"TILE_{n}_IGNORE_EXCLUDE: {entry!r} is not an entry of "
                    "CMK_TAGS_EXCLUDE or CMK_LABELS_EXCLUDE."
                )
        tiles.append({
            "name": name,
            **selectors,
            "tags_exclude":   _without(TAGS_EXCLUDE, ignored),
            "labels_exclude": _without(LABELS_EXCLUDE, ignored),
        })
    return tiles


TILES = _parse_tiles(os.environ)


def _selects_services(tile: dict) -> bool:
    return bool(tile["services"] or tile["service_labels"])


def _name_matches(patterns: list[str], name) -> bool:
    return not patterns or any(_glob(p, str(name or "").lower()) for p in patterns)


def _tile_matches(tile: dict, ext: dict) -> bool:
    """Whether a service (or a host, for tiles without service selectors) counts for the tile."""
    return (
        _passes_filters(ext, tile["tags_exclude"], tile["labels_exclude"])
        and _name_matches(tile["hosts"], ext.get("host_name"))
        and _name_matches(tile["services"], ext.get("description"))
        and all(_term_matches(t, [_as_dict(ext.get("host_tags"))], True) for t in tile["tags"])
        and all(_term_matches(t, [_as_dict(ext.get("host_labels"))], False) for t in tile["labels"])
        and all(_term_matches(t, [_as_dict(ext.get("labels"))], False) for t in tile["service_labels"])
    )


def _glob_regex(pattern: str) -> str:
    return "^" + ".*".join(map(re.escape, pattern.split("*"))) + "$"


def _tile_query(tile: dict) -> dict:
    """Checkmk query expression for the services of a tile with service selectors.

    It only narrows the response down; _tile_matches still decides. Conditions
    that cannot be expressed are therefore left out.
    """
    conditions = []
    for column, names in (("host_name", tile["hosts"]), ("description", tile["services"])):
        if names:
            conditions.append({"op": "or", "expr": [
                {"op": "~~", "left": column, "right": _glob_regex(n)} for n in names
            ]})
    for term in tile["service_labels"]:
        if any("'" in key + (value or "") or (value is None and "*" in key) for key, value in term):
            continue
        conditions.append({"op": "or", "expr": [
            {"op": "=", "left": "labels", "right": f"'{key}' '{value}'"}
            if value is not None and "*" not in value else
            {"op": "~", "left": "labels", "right": f"'{key}' '{_glob_regex(value) if value else '.'}'"}
            for key, value in term
        ]})
    # Without any condition: match every service.
    return {"op": "and", "expr": conditions or [{"op": ">=", "left": "state", "right": "0"}]}


# comments_with_extra_info entries are [id, author, comment, entry_type, entry_time];
# entry_type 4 is an acknowledgement (1 user, 2 downtime, 3 flapping).
_ACK_COMMENT_TYPE = 4


def validate_config() -> None:
    """Raise RuntimeError if required Checkmk env vars are missing."""
    missing = [name for name, val in [
        ("CMK_URL", CMK_URL),
        ("CMK_USER", CMK_USER),
        ("CMK_SECRET", CMK_SECRET),
    ] if not val]
    if missing:
        raise RuntimeError(
            f"Missing required environment variable(s): {', '.join(missing)}. "
            "Check your .env file."
        )


def _find_ticket(comment: str) -> str | None:
    """Return the first ticket number in the comment, uppercased, or None."""
    match = _TICKET_RE.search(comment)
    return match.group(0).upper() if match else None

async def _fetch(client: httpx2.AsyncClient, kind: str, columns: list[str], query: str | None = None) -> list[dict]:
    """List hosts or services with the given columns."""
    resp = await client.get(
        f"{CMK_URL}/check_mk/api/1.0/domain-types/{kind}/collections/all",
        headers={
            "Authorization": f"Bearer {CMK_USER} {CMK_SECRET}",
            "Accept": "application/json",
        },
        params={
            **({"query": query} if query else {}),
            **({"sites": [CMK_SITE]} if CMK_SITE else {}),
            "columns": columns,
        },
    )
    if not resp.is_success:
        logger.error("Checkmk API error %s: %s", resp.status_code, resp.text)
    resp.raise_for_status()
    return [obj.get("extensions", {}) for obj in resp.json().get("value", [])]


async def _count_ok_by_host(client: httpx2.AsyncClient, tiles: list[dict]) -> list[int]:
    """For tiles that select whole hosts: add up Checkmk's per-host counters.

    One small request for all of them; listing every OK service would be large.
    """
    counts = [0] * len(tiles)
    for host in await _fetch(client, "host", ["name", "tags", "labels", "num_services_ok"]):
        ext = {
            "host_name": host.get("name"),
            "host_tags": host.get("tags"),
            "host_labels": host.get("labels"),
        }
        for i, tile in enumerate(tiles):
            if _tile_matches(tile, ext):
                counts[i] += int(host.get("num_services_ok") or 0)
    return counts


async def _count_ok_services(client: httpx2.AsyncClient, tiles: list[dict]) -> list[int]:
    """For tiles that select services: list their OK services, in one request for all."""
    services = await _fetch(
        client, "service",
        ["host_name", "description", "host_tags", "host_labels", "labels"],
        json.dumps({"op": "and", "expr": [
            {"op": "=", "left": "state", "right": "0"},
            {"op": "or", "expr": [_tile_query(tile) for tile in tiles]},
        ]}),
    )
    return [sum(_tile_matches(tile, ext) for ext in services) for tile in tiles]


async def _get_ok_counts(client: httpx2.AsyncClient) -> list[int | None]:
    """OK count per tile. A failure only blanks these counts, the problem lists stay usable."""
    by_service = [i for i, t in enumerate(TILES) if _selects_services(t)]
    by_host = [i for i in range(len(TILES)) if i not in by_service]
    jobs = [
        (indexes, count(client, [TILES[i] for i in indexes]))
        for indexes, count in ((by_service, _count_ok_services), (by_host, _count_ok_by_host))
        if indexes
    ]

    counts: list[int | None] = [None] * len(TILES)
    results = await asyncio.gather(*(job for _, job in jobs), return_exceptions=True)
    for (indexes, _), result in zip(jobs, results):
        if isinstance(result, BaseException):
            logger.error("Failed to fetch OK counts for the tiles", exc_info=result)
            continue
        for i, count in zip(indexes, result):
            counts[i] = count
    return counts


async def get_problems(client: httpx2.AsyncClient) -> dict:
    # A failed host query is not hidden: a missing "host down" must not look like all clear.
    ok_counts, hosts, services = await asyncio.gather(
        _get_ok_counts(client), _get_problem_hosts(client), _get_problem_services(client),
    )
    result = _categorise(hosts + services)
    for tile, ok in zip(result["tiles"], ok_counts):
        tile["ok"] = ok
    return result


# Host state → (service state it is shown as, text for the service column).
# Unreachable hosts are usually the consequence of another host being down.
_HOST_STATES = {1: (2, "Host DOWN"), 2: (1, "Host UNREACHABLE")}


async def _get_problem_hosts(client: httpx2.AsyncClient) -> list[dict]:
    """Hosts that are not UP, in the same shape as services."""
    hosts = await _fetch(
        client, "host",
        [
            "name",
            "state",
            "plugin_output",
            "acknowledged",
            "comments_with_extra_info",
            "last_state_change",
            "tags",
            "labels",
        ],
        '{"op": ">=", "left": "state", "right": "1"}',
    )
    result = []
    for host in hosts:
        state, text = _HOST_STATES.get(host.get("state"), (1, "Host state unknown"))
        result.append({
            **host,
            "is_host":     True,
            "host_name":   host.get("name", ""),
            "description": text,
            "state":       state,
            "host_tags":   host.get("tags"),
            "host_labels": host.get("labels"),
            "labels":      {},
        })
    return result


async def _get_problem_services(client: httpx2.AsyncClient) -> list[dict]:
    return await _fetch(
        client, "service",
        [
            "host_name",
            "description",
            "state",
            "plugin_output",
            "acknowledged",
            "comments_with_extra_info",
            "last_state_change",
            "host_tags",
            "host_labels",
            "labels",
        ],
        '{"op": ">=", "left": "state", "right": "1"}',
    )


def _categorise(problems: list[dict]) -> dict:
    """Sort problem hosts and services into the three lists and count them per tile."""
    critical, warning, acknowledged = [], [], []
    tiles = [{"name": t["name"], "critical": 0, "warning": 0, "ok": None} for t in TILES]

    for ext in problems:
        # The acknowledgement text stays server-side: it can hold internal notes,
        # and this page is meant to be shown to clients. Only the ticket number goes out.
        ack_comment = " ".join(
            c[2] for c in ext.get("comments_with_extra_info", [])
            if len(c) > 3 and c[3] == _ACK_COMMENT_TYPE
        )
        item = {
            "host":        ext.get("host_name", ""),
            "service":     ext.get("description", ""),
            "output":      ext.get("plugin_output", ""),
            "state":       ext.get("state", -1),          # 1=WARN, 2=CRIT, 3=UNKNOWN
            "last_change": ext.get("last_state_change", ""),
            "ticket":      _find_ticket(ack_comment),
            "is_host":     bool(ext.get("is_host")),
        }

        if ext.get("acknowledged") and item["ticket"]:
            severity, bucket = None, acknowledged
        elif item["state"] == 2:
            severity, bucket = "critical", critical
        else:
            severity, bucket = "warning", warning

        if _passes_filters(ext):
            bucket.append(item)
        # Checked separately: a tile may count services the lists exclude.
        if severity:
            for counts, tile in zip(tiles, TILES):
                if ext.get("is_host") and _selects_services(tile):
                    continue
                if _tile_matches(tile, ext):
                    counts[severity] += 1

    return {
        "critical":     critical,
        "warning":      warning,
        "acknowledged": acknowledged,
        "tiles":        tiles,
    }
