import asyncio
import httpx2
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


def _passes_filters(ext: dict) -> bool:
    tags   = [_as_dict(ext.get("host_tags"))]
    labels = [_as_dict(ext.get("host_labels")), _as_dict(ext.get("labels"))]
    for mappings, include, exclude, bare_is_value in (
        (tags,   TAGS_INCLUDE,   TAGS_EXCLUDE,   True),
        (labels, LABELS_INCLUDE, LABELS_EXCLUDE, False),
    ):
        if not all(_term_matches(t, mappings, bare_is_value) for t in include):
            return False
        if any(_term_matches(t, mappings, bare_is_value) for t in exclude):
            return False
    return True


# --- Custom summary tiles ---------------------------------------------------
#
# TILE_<n>_NAME plus at least one of TILE_<n>_HOSTS, TILE_<n>_TAGS and
# TILE_<n>_LABELS define one tile each; if several are set, all must match.
# HOSTS is a list of host names (any of them, "*" allowed, case-insensitive);
# TAGS and LABELS use the filter syntax above. Tiles are ordered by <n>; gaps are fine.

_TILE_VAR_RE = re.compile(r"TILE_(\d+)_(NAME|HOSTS|TAGS|LABELS)")


def _parse_tiles(env) -> list[dict]:
    numbers = {int(m.group(1)): m.group(1) for m in map(_TILE_VAR_RE.fullmatch, env) if m}
    tiles = []
    for _, n in sorted(numbers.items()):
        name = env.get(f"TILE_{n}_NAME", "").strip()
        tags = _parse_filter(env.get(f"TILE_{n}_TAGS"), f"TILE_{n}_TAGS")
        labels = _parse_filter(env.get(f"TILE_{n}_LABELS"), f"TILE_{n}_LABELS")
        hosts = [h.strip().lower() for h in re.split(r"[,|]", env.get(f"TILE_{n}_HOSTS", "")) if h.strip()]
        if not (name or hosts or tags or labels):
            continue
        if not name:
            raise RuntimeError(f"TILE_{n}_NAME is missing.")
        if not (hosts or tags or labels):
            raise RuntimeError(f"Tile {name!r} needs TILE_{n}_HOSTS, TILE_{n}_TAGS or TILE_{n}_LABELS.")
        tiles.append({"name": name, "hosts": hosts, "tags": tags, "labels": labels})
    return tiles


TILES = _parse_tiles(os.environ)


def _tile_matches(tile: dict, ext: dict) -> bool:
    """Match on host name, host tags and host labels only, so problem and OK counts agree."""
    tags, labels = [_as_dict(ext.get("host_tags"))], [_as_dict(ext.get("host_labels"))]
    host = str(ext.get("host_name", "")).lower()
    return (
        (not tile["hosts"] or any(_glob(h, host) for h in tile["hosts"]))
        and all(_term_matches(t, tags, True) for t in tile["tags"])
        and all(_term_matches(t, labels, False) for t in tile["labels"])
    )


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

async def _get_ok_counts(client: httpx2.AsyncClient) -> list[int | None]:
    """Number of OK services per tile, from Checkmk's own per-host counters.

    Asking for hosts keeps the response small; listing every OK service would not.
    A failure only blanks the OK counts, the problem lists stay usable.
    """
    if not TILES:
        return []
    try:
        resp = await client.get(
            f"{CMK_URL}/check_mk/api/1.0/domain-types/host/collections/all",
            headers={
                "Authorization": f"Bearer {CMK_USER} {CMK_SECRET}",
                "Accept": "application/json",
            },
            params={
                **({"sites": [CMK_SITE]} if CMK_SITE else {}),
                "columns": ["name", "tags", "labels", "num_services_ok"],
            },
        )
        resp.raise_for_status()
        counts = [0] * len(TILES)
        for host in resp.json().get("value", []):
            raw = host.get("extensions", {})
            ext = {
                "host_name": raw.get("name", ""),
                "host_tags": raw.get("tags"),
                "host_labels": raw.get("labels"),
            }
            if not _passes_filters(ext):
                continue
            for i, tile in enumerate(TILES):
                if _tile_matches(tile, ext):
                    counts[i] += int(raw.get("num_services_ok") or 0)
        return counts
    except Exception:
        logger.exception("Failed to fetch OK counts for the tiles")
        return [None] * len(TILES)


async def get_problems(client: httpx2.AsyncClient) -> dict:
    ok_counts, result = await asyncio.gather(_get_ok_counts(client), _get_problem_services(client))
    for tile, ok in zip(result["tiles"], ok_counts):
        tile["ok"] = ok
    return result


async def _get_problem_services(client: httpx2.AsyncClient) -> dict:
    resp = await client.get(
        f"{CMK_URL}/check_mk/api/1.0/domain-types/service/collections/all",
        headers={
            "Authorization": f"Bearer {CMK_USER} {CMK_SECRET}",
            "Accept": "application/json",
        },
        params={
            "query": '{"op": ">=", "left": "state", "right": "1"}',
            **({"sites": [CMK_SITE]} if CMK_SITE else {}),
            "columns": [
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
        },
    )
    if not resp.is_success:
        logger.error("Checkmk API error %s: %s", resp.status_code, resp.text)
    resp.raise_for_status()

    services = resp.json().get("value", [])

    critical, warning, acknowledged = [], [], []
    tiles = [{"name": t["name"], "critical": 0, "warning": 0, "ok": None} for t in TILES]

    for svc in services:
        ext = svc.get("extensions", {})
        if not _passes_filters(ext):
            continue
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
        }

        if ext.get("acknowledged") and item["ticket"]:
            acknowledged.append(item)
            continue
        severity, bucket = ("critical", critical) if item["state"] == 2 else ("warning", warning)
        bucket.append(item)
        for counts, tile in zip(tiles, TILES):
            if _tile_matches(tile, ext):
                counts[severity] += 1

    return {
        "critical":     critical,
        "warning":      warning,
        "acknowledged": acknowledged,
        "tiles":        tiles,
    }
