#!/usr/bin/env python3
"""
Migrate pfSense aliases (pfsense-aliases.xml) into an OPNsense alias export
(opnsense-aliases.json).

- Aliases that are not in the OPNsense JSON yet are appended (in pfSense order)
  right before the built-in OPNsense tables (__wan_network, bogons, ...).
- Aliases that already exist are NOT given new content. Their description is
  synced instead (see below), and known pfSense source typos are fixed.

Description handling (OPNsense has no per-item comments, pfSense does):
  pfSense <descr> + <detail> items are merged into the alias-level
  "description", joined with " | ". <detail> items that are only pfSense's
  auto-generated "Entry added <timestamp>" notes are dropped.
  If the JSON already holds a description that was written by hand (i.e. it is
  neither the pfSense <descr> nor the merged value), it is kept and the pfSense
  notes are appended to it.

Usage: python3 migrate_aliases.py [--dry-run] [src] [dst]
"""

import html
import json
import re
import sys
import uuid
import xml.etree.ElementTree as ET
from collections import OrderedDict

SRC_DEFAULT = "pfsense-aliases.xml"
DST_DEFAULT = "opnsense-aliases.json"

# pfSense -> OPNsense alias type (OPNsense uses the same keywords)
TYPE_MAP = {"host": "host", "network": "network", "port": "port", "geoip": "geoip"}

# Entries that start the built-in block of the OPNsense export.
BUILTIN_MARKERS = ("__wan_network", "__lan_network", "__lo0_network",
                   "bogons", "bogonsv6", "virusprot", "sshlockout")

# Typos that were in the pfSense source (wrong items are corrected verbatim).
TYPO_FIXES = {
    "1.debian.pool.ntp.or": "1.debian.pool.ntp.org",
    "2.debian.pool.ntp.or": "2.debian.pool.ntp.org",
    "3.debian.pool.ntp.or": "3.debian.pool.ntp.org",
}

# OPNsense field order / defaults for a host|network|port alias.
TEMPLATE = OrderedDict([
    ("enabled", "1"), ("name", ""), ("type", ""), ("path_expression", ""),
    ("proto", ""), ("interface", ""), ("counters", "0"), ("updatefreq", ""),
    ("content", ""), ("password", ""), ("username", ""), ("authtype", ""),
    ("expire", ""), ("categories", ""), ("current_items", ""),
    ("last_updated", ""), ("eval_nomatch", ""), ("eval_match", ""),
    ("in_block_p", ""), ("in_block_b", ""), ("in_pass_p", ""), ("in_pass_b", ""),
    ("out_block_p", ""), ("out_block_b", ""), ("out_pass_p", ""),
    ("out_pass_b", ""), ("description", ""),
])

# pfSense auto-generated per-item note: "Entry added Sat, 13 Jul 2024 16:45:55 +0200"
TIMESTAMP_NOTE = re.compile(
    r"^(?:entry added\s)?\s*"
    r"(?:[a-z]{3},\s*)?\d{1,2}\s+[a-z]{3}\s+\d{4}([ T].*)?$", re.I)


def clean(text):
    """Decode double-escaped entities (&#039;) and squeeze whitespace."""
    return re.sub(r"\s+", " ", html.unescape(text or "")).strip()


def meaningful_notes(detail_text):
    """Split a pfSense <detail> CDATA blob and keep the real comments."""
    notes = []
    for part in (detail_text or "").split("||"):
        note = clean(part)
        if note and not TIMESTAMP_NOTE.match(note):
            notes.append(note)
    return notes


def parse_pfsense(path):
    root = ET.parse(path).getroot()
    out = []
    for a in root.findall("alias"):
        def raw(tag):
            el = a.find(tag)
            return (el.text or "") if el is not None else ""

        items = []
        for item in (i for i in re.split(r"\s+", raw("address").strip()) if i):
            item = TYPO_FIXES.get(item, item)
            if item not in items:
                items.append(item)

        descr, notes = clean(raw("descr")), meaningful_notes(raw("detail"))
        pieces = ([descr] if descr else []) + [n for n in notes if n != descr]
        out.append({
            "name": clean(raw("name")),
            "type": raw("type").strip(),
            "items": items,
            "descr": descr,
            "notes": notes,
            "description": " | ".join(pieces),
        })
    return out


def sync_description(current, alias):
    """Return the description to use for an alias that already exists.

    Text that is already there is kept, pfSense notes are appended once and
    de-duplicated, so a second run of this script changes nothing.
    """
    cur, target = clean(current), alias["description"]
    if not cur or cur == target or cur == clean(alias["descr"]):
        return target
    merged, seen = [], set()
    for piece in cur.split(" | ") + target.split(" | ") + alias["notes"]:
        piece = piece.strip(" | ").strip()
        if piece and piece not in seen:
            seen.add(piece)
            merged.append(piece)
    return " | ".join(merged)


def main():
    dry = "--dry-run" in sys.argv
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    src = args[0] if args else SRC_DEFAULT
    dst = args[1] if len(args) > 1 else DST_DEFAULT

    with open(dst, encoding="utf-8") as fh:
        raw = fh.read()
    data = json.loads(raw, object_pairs_hook=OrderedDict)
    existing = data["aliases"]["alias"]
    by_name = {a["name"]: a for a in existing.values()}
    source = parse_pfsense(src)

    print(f"{src}: {len(source)} aliases | {dst}: {len(existing)} entries")

    added = OrderedDict()
    for alias in source:
        if alias["type"] not in TYPE_MAP:
            print(f"  ! unsupported type '{alias['type']}' "
                  f"for {alias['name']} - skipped")
            continue
        entry = by_name.get(alias["name"])
        if entry is None:                                  # migrate it as new
            new = OrderedDict(TEMPLATE)
            new["name"] = alias["name"]
            new["type"] = TYPE_MAP[alias["type"]]
            new["content"] = "\n".join(alias["items"])
            new["description"] = alias["description"]
            added[str(uuid.uuid4())] = new
            print(f"  + {alias['name']} ({alias['type']}, "
                  f"{len(alias['items'])} item(s))")
            continue
        items = [TYPO_FIXES.get(i, i)
                 for i in entry["content"].split("\n") if i]
        content = "\n".join(items)
        if content != entry["content"]:      # pfSense source typo fixup only
            entry["content"] = content
            print(f"  ~ items of {alias['name']}: {items}")
        description = sync_description(entry["description"], alias)
        if description != entry["description"]:     # description only
            entry["description"] = description
            print(f"  ~ description of {alias['name']}: {description!r}")

    if dry:
        print(f"would add {len(added)} aliases")
        return

    rebuilt, inserted = OrderedDict(), False
    for key, value in existing.items():
        if not inserted and value.get("name") in BUILTIN_MARKERS:
            rebuilt.update(added)
            inserted = True
        rebuilt[key] = value
    if not inserted:
        rebuilt.update(added)
    data["aliases"]["alias"] = rebuilt

    out = json.dumps(data, indent=2, ensure_ascii=False)
    with open(dst, "w", encoding="utf-8") as fh:
        fh.write(out + ("\n" if raw.endswith("\n") else ""))
    print(f"added {len(added)} aliases -> {dst}")


if __name__ == "__main__":
    main()
