"""The contract's extracted fields: reading, checking and versioning them.

An extracted field is one ``[[extracted]]`` entry of the annotation contract::

    [[extracted]]
    name = "picture_vector"
    tool = "siglip2"
    from = "stills"
    model = "google/siglip2-base-patch16-224"
    desc = "..."

``name`` names the field, ``tool`` the tool that makes it, ``from`` the
extracted field it is made from (only for tools that read another field's
output), and ``desc`` describes it for people. Every other key is a setting of
the tool.

Each field has its own **extraction version**, ``ex_`` plus 12 hex characters,
made from its tool, the tool's revision, its settings and the version of the
field it is made from. The description is not part of it. So a new question
for the model never remakes the vectors, a new picture tool never makes a new
annotation version, and changing how the stills are cut makes new versions of
the stills and of everything made from them.

Pure Python: no tool libraries are imported here.
"""

import hashlib
import json

SECTION = "extracted"

# Keys that describe a field for people; never part of its version.
DISPLAY_KEYS = frozenset({"desc", "description", "display_name"})
_STRUCTURE_KEYS = frozenset({"name", "tool", "from"})

# What each tool reads ("video" = the video file, or the kind of another
# extracted field), what it makes, and its settings: name -> (type, min, max).
# A tool's revision goes up whenever its code changes what it makes, which
# gives every field made with it a new version. Stills revision 2 (2026-12-08):
# each still cut at its own moment, one every so many seconds, one from each
# image of a slideshow (revision 1 took a fixed number in one pass and usually
# lost the last still to ffmpeg's rounding of the video's end).
TOOLS: dict[str, dict] = {
    "stills": {
        "reads": "video",
        "makes": "stills",
        "revision": 2,
        "settings": {
            "interval_seconds": (int, 1, 60),
            "min_count": (int, 1, 64),
            "max_count": (int, 1, 64),
            "slideshow_image_seconds": (int, 1, 10),
            "height": (int, 64, 2160),
            "jpeg_quality": (int, 2, 31),
        },
    },
    "soundtrack": {
        "reads": "video",
        "makes": "soundtrack",
        "revision": 1,
        "settings": {"bitrate_kbps": (int, 8, 256)},
    },
    "siglip2": {
        "reads": "stills",
        "makes": "picture_vector",
        "revision": 1,
        "settings": {"model": (str, None, None)},
    },
    "clap": {
        "reads": "video",
        "makes": "sound_vector",
        "revision": 1,
        "settings": {
            "model": (str, None, None),
            "sample_rate": (int, 8000, 96000),
            "window_seconds": (int, 1, 60),
            "max_seconds": (int, 1, 3600),
        },
    },
}


def _entries(contract: dict) -> list:
    entries = contract.get(SECTION, [])
    return entries if isinstance(entries, list) else []


def settings_of(entry: dict) -> dict:
    """The tool settings of one entry: every key but name, tool, from and descriptions."""
    return {
        key: value
        for key, value in entry.items()
        if key not in _STRUCTURE_KEYS and key not in DISPLAY_KEYS
    }


def validate(contract: dict) -> list[str]:
    """Check the contract's ``[[extracted]]`` entries.

    Args:
        contract: The parsed contract.

    Returns:
        Readable errors; empty when the entries are valid (or absent).
    """
    raw = contract.get(SECTION)
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(e, dict) for e in raw):
        return ["[[extracted]] must be a list of tables"]

    errors: list[str] = []
    coded = {f.get("name") for f in contract.get("fields", []) if isinstance(f, dict)}
    kinds: dict[str, str] = {}  # name -> what that field is, for 'from' checks
    for entry in raw:
        name = entry.get("name")
        where = f"extracted field '{name}'"
        if not name or not isinstance(name, str):
            errors.append("an extracted field is missing 'name'")
            continue
        if name in kinds:
            errors.append(f"duplicate extracted field name '{name}'")
        if name in coded:
            errors.append(f"{where}: the name is already used by a coded field")
        tool = entry.get("tool")
        if tool not in TOOLS:
            errors.append(f"{where}: unknown tool '{tool}' (known: {', '.join(sorted(TOOLS))})")
            kinds[name] = "?"
            continue
        spec = TOOLS[tool]
        kinds[name] = spec["makes"]

        source = entry.get("from")
        if spec["reads"] == "video":
            if source is not None:
                errors.append(f"{where}: tool '{tool}' reads the video file; remove 'from'")
        elif source is None:
            errors.append(
                f"{where}: tool '{tool}' needs 'from', an extracted {spec['reads']} field"
            )
        elif source not in kinds:
            errors.append(
                f"{where}: 'from' names '{source}', which is not an earlier extracted field"
            )
        elif kinds[source] != spec["reads"]:
            errors.append(
                f"{where}: tool '{tool}' reads {spec['reads']}, but '{source}' is not that"
            )

        settings = settings_of(entry)
        for key in sorted(set(settings) - set(spec["settings"])):
            errors.append(f"{where}: unknown setting '{key}' for tool '{tool}'")
        for key, (kind, low, high) in spec["settings"].items():
            if key not in settings:
                errors.append(f"{where}: missing setting '{key}'")
                continue
            value = settings[key]
            if kind is int and (isinstance(value, bool) or not isinstance(value, int)):
                errors.append(f"{where}: '{key}' must be a whole number")
            elif kind is str and (not isinstance(value, str) or not value.strip()):
                errors.append(f"{where}: '{key}' must be a non-empty string")
            elif kind is int and low is not None and not low <= value <= high:
                errors.append(f"{where}: '{key}' must be between {low} and {high}")
        low, high = settings.get("min_count"), settings.get("max_count")
        if (
            tool == "stills"
            and all(isinstance(v, int) and not isinstance(v, bool) for v in (low, high))
            and low > high
        ):
            errors.append(f"{where}: 'min_count' must not be above 'max_count'")
    return errors


def _version(entry: dict, versions: dict[str, str]) -> str:
    tool = entry["tool"]
    identity = {
        "tool": tool,
        "revision": TOOLS[tool]["revision"],
        "settings": settings_of(entry),
        "from": versions.get(entry["from"]) if entry.get("from") else None,
    }
    canonical = json.dumps(identity, sort_keys=True, ensure_ascii=False)
    return "ex_" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def extracted_fields(contract: dict | None = None) -> list[dict]:
    """The contract's extracted fields, in contract order, with their versions.

    Args:
        contract: The parsed contract; None = the active one.

    Returns:
        One dict per field: ``name``, ``tool``, ``from``, ``makes``,
        ``settings``, ``version`` and ``desc``. Empty when the contract has
        none.

    Raises:
        ValueError: When the entries are invalid (see :func:`validate`).
    """
    if contract is None:
        from fyp.annotation.annotation_contract import load_contract

        contract = load_contract()
    errors = validate(contract)
    if errors:
        raise ValueError("invalid [[extracted]]: " + "; ".join(errors))
    versions: dict[str, str] = {}
    fields = []
    for entry in _entries(contract):
        version = _version(entry, versions)
        versions[entry["name"]] = version
        fields.append(
            {
                "name": entry["name"],
                "tool": entry["tool"],
                "from": entry.get("from"),
                "makes": TOOLS[entry["tool"]]["makes"],
                "settings": settings_of(entry),
                "version": version,
                "desc": entry.get("desc", ""),
            }
        )
    return fields


def with_sources(fields: list[dict], names) -> list[dict]:
    """The named fields plus every field they are made from, in contract order."""
    by_name = {f["name"]: f for f in fields}
    wanted: set[str] = set()
    stack = [n for n in names if n in by_name]
    while stack:
        name = stack.pop()
        if name in wanted:
            continue
        wanted.add(name)
        source = by_name[name].get("from")
        if source:
            stack.append(source)
    return [f for f in fields if f["name"] in wanted]
