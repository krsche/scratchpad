#!/usr/bin/env python3
"""
Write the pfSense firewall rules as an OPNsense rule CSV - the same format the
Web UI writes when you export rules, so you can import it back there.

  usage: python3 migrate_rules.py [--dry-run]
         --source=pfsense-redacted.xml      pfSense config to read the rules from
         --mapping=interface-mapping.md     pfSense optN -> OPNsense optN table
         --existing-csv=download_rules.csv  rules already on the router (header and
                                            sequence numbers are taken from here)
         --out=rules-migrated.csv           result file
         --stride=100                       step between the sequence numbers
         --aliases=opnsense-aliases.json     alias export used to check that every
                                            alias name a rule refers to exists
         --keep-icmp-types                  keep the ICMP subtype of a rule instead
                                            of clearing it (OPNsense names differ)
         --dedupe                           leave out rules that are equivalent to a
                                            rule that is already on the router
         --include-wireguard                also export the rules of the WireGuard
                                            interface (opt8 / tun_wg0) - needs the
                                            tunnel to be configured first
         --no-wan-guard                     do not add the anti-spoofing block rule
                                            on WAN
         --only-wireguard                   export only the WireGuard rules, the
                                            other rules are already on the router
         --wg-if=opt8                       which OPNsense interface the WireGuard
                                            tunnel is assigned to - OPT8 is the slot
                                            kept free for it, use this if the GUI
                                            handed you a different number
         --wan-guard-nets=NET[,NET]         which source networks that rule blocks,
                                            default 10.0.0.0/8

OPNsense does not do reverse path filtering, so a packet arriving on WAN may carry
any source address.  The anti-spoofing rule added on WAN drops packets that claim
to come from your own networks, which also protects rules that only restrict the
source: without it, a source-only rule would accept such faked packets from the
WAN side. That rule is logged, switch it off in the GUI if the log fills up.

The rules follow the pfSense order per interface and get sequence numbers that
continue after the rules that are already on the router.  Fields your pfSense
rules do not use stay empty: rule groups, divert-to, gateway, reply-to, state
policy, timeouts, tags, TCP flags, source ports and negation.  Traffic shaper
/ limiter (dnpipe, pdnpipe) cannot be migrated and is reported in the rule
description instead.  Alias names are kept exactly as they are, OPNsense
resolves them by name from the alias list that was imported before.
"""

import csv
import html
import re
import sys
import xml.etree.ElementTree as ET

SRC, MAP = "pfsense-redacted.xml", "interface-mapping.md"
EXISTING, OUT = "download_rules.csv", "rules-migrated.csv"
WG_IF = ("opt8", "WireGuard")  # not migrated until the tunnel exists


def mapping_table(path):
    """pfSense slot -> OPNsense slot, from the generated markdown table."""
    out = {}
    for line in open(path, encoding="utf-8"):
        m = re.match(r"\|\s*(opt\d+|wan|lan)\s*\|\s*(opt\d+|wan|lan)\s*\|", line)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def address_side(e, iface_map):
    """source/destination element of a pfSense rule -> CSV address value."""
    if e is None:
        return "any"
    if e.find("any") is not None:
        return "any"
    for tag in ("network", "address"):
        v = html.unescape((e.findtext(tag) or "")).strip()
        if not v:
            continue
        if v == "(self)":
            return "(self)"
        m = re.fullmatch(r"(WAN|LAN|opt\d+)(net|ip)", v)  # opt5net / opt8ip / WAN
        if m:
            if m.group(2) == "ip":
                # pfSense's own address alias for an interface: in OPNsense terms
                # that is the firewall itself
                return "(self)"
            return iface_map.get(m.group(1), m.group(1).lower())
        return iface_map.get(v, v)
    return "any"


def negate(e):
    return "1" if e is not None and e.find("not") is not None else "0"


def protocol_of(rule):
    p = (rule.findtext("protocol") or "").strip().lower()
    if not p:
        return "any"
    return {
        "tcp": "TCP",
        "udp": "UDP",
        "tcp/udp": "TCP/UDP",
        "icmp": "ICMP",
        "esp": "ESP",
        "ah": "AH",
        "gre": "GRE",
        "sctp": "SCTP",
        "pim": "PIM",
        "ipv6": "IPv6",
        "igp": "IGP",
    }.get(p, p.upper())


def statetype_of(rule):
    v = (rule.findtext("statetype") or "keep state").strip().lower()
    return {
        "keep state": "keep",
        "modulate state": "keep",
        "none": "none",
        "floating": "none",
    }.get(v, "keep")


def action_of(rule):
    v = (rule.findtext("type") or "pass").strip().lower()
    return {
        "pass": "pass",
        "block": "block",
        "blockdrop": "block",
        "reject": "reject",
    }.get(v, v)


def main():
    args = sys.argv[1:]
    known = (
        "--dry-run",
        "--source=",
        "--mapping=",
        "--existing-csv=",
        "--out=",
        "--stride=",
        "--dedupe",
        "--keep-icmp-types",
        "--include-wireguard",
        "--no-wan-guard",
        "--wan-guard-nets=",
        "--aliases=",
        "--only-wireguard",
        "--wg-if=",
    )
    for a in args:
        if not a.startswith(known):
            sys.exit(f"unknown option: {a}\nsee the docstring for the options")

    def opt(name, default=None):
        for a in args:
            if a.startswith(f"--{name}="):
                return a.split("=", 1)[1]
        return default

    dry = "--dry-run" in args
    stride = int(opt("stride", "100"))
    source, mapp = opt("source", SRC), opt("mapping", MAP)
    existing_csv, out = opt("existing-csv", EXISTING), opt("out", OUT)

    iface_map = mapping_table(mapp)
    # the WireGuard interface name is the pfSense name; the mapping table does not
    # cover it because the tunnel does not exist in OPNsense yet
    wg_if = opt("wg-if", "opt8")
    for name in WG_IF:
        iface_map.setdefault(name, wg_if)
    pf_rules = (
        ET.fromstring(open(source, encoding="utf-8").read())
        .find("filter")
        .findall("rule")
    )

    with open(existing_csv, newline="", encoding="utf-8") as fh:
        rows_in = list(csv.reader(fh, delimiter=";"))
    columns, existing = rows_in[0], rows_in[1:]
    if columns[0] != "@uuid":
        sys.exit(f"{existing_csv} does not look like an OPNsense rule export")
    existing_dicts = [dict(zip(columns, r)) for r in existing]
    existing_seq = {}
    for d in existing_dicts:
        existing_seq.setdefault(d["interface"], []).append(int(d["sequence"]))

    keep, skip, only_wg = [], [], "--only-wireguard" in args
    for i, r in enumerate(pf_rules):
        raw = (r.findtext("interface") or "").strip()
        iface = iface_map.get(raw, raw)
        wg = raw in WG_IF or iface in WG_IF
        if (wg and (only_wg or "--include-wireguard" in args)) or (
            not wg and not only_wg
        ):
            keep.append((i, iface, r))
        else:
            skip.append((i, iface, r))

    # sequence numbers: pfSense order per interface, continuing after the rules
    # that are already on the router
    seq_of, by_iface = {}, {}
    for i, iface, r in keep:
        by_iface.setdefault(iface, []).append(i)
    for iface, idx in by_iface.items():
        base = max(existing_seq.get(iface, [0]))
        for n, i in enumerate(idx, 1):
            seq_of[i] = base + stride * n

    if only_wg:
        print(
            f"wireguard: rules of the tunnel go to interface {wg_if!r} - the other "
            "rules were imported already"
        )
    print(
        f"source:    {len(pf_rules)} pfSense rules "
        f"({len(keep)} to export, {len(skip)} skipped)"
    )
    print(
        f"router:    {len(existing_dicts)} rule(s) already in place "
        f"(sequences kept as they are)"
    )

    rows, notes = [], []
    for i, iface, r in keep:
        so, de = r.find("source"), r.find("destination")
        icmptype = (r.findtext("icmptype") or "").strip()
        if icmptype in ("", "any"):
            icmptype = ""
        elif "--keep-icmp-types" in args:
            notes.append(
                f"  note rule #{i}: kept ICMP type {icmptype!r} - check the "
                "OPNsense name"
            )
        else:
            icmptype = ""
            notes.append(
                f"  note rule #{i}: ICMP type {(r.findtext('icmptype') or '')!r} "
                "cleared (any) - use --keep-icmp-types to keep it"
            )
        descr = html.unescape((r.findtext("descr") or "")).strip()
        pipes = [
            html.unescape((r.findtext(t) or "")).strip()
            for t in ("dnpipe", "pdnpipe")
            if (r.findtext(t) or "").strip()
        ]
        if pipes:  # worth knowing, but keep it out of the CSV
            notes.append(
                f"  note rule #{i}: pfSense limiter/shaper "
                f"{' / '.join(pipes)} does not exist in OPNsense"
            )
        row = {c: "" for c in columns}
        row.update(
            {
                "@uuid": "",
                "enabled": "0" if r.find("disabled") is not None else "1",
                "statetype": statetype_of(r),
                "sequence": str(seq_of[i]),
                "action": action_of(r),
                "quick": "1",
                "interfacenot": "0",
                "interface": iface,
                "direction": "in",
                "ipprotocol": (r.findtext("ipprotocol") or "inet").strip(),
                "protocol": protocol_of(r),
                "icmptype": icmptype,
                "source_net": address_side(so, iface_map),
                "source_not": negate(so),
                "destination_net": address_side(de, iface_map),
                "destination_not": negate(de),
                "destination_port": html.unescape((de.findtext("port") or "")).strip()
                if de is not None
                else "",
                "log": "1"
                if (r.findtext("log") or "").strip() not in ("", "0")
                else "0",
                "description": descr,
            }
        )
        rows.append(row)

    # your pfSense rules only see the interface they are configured on; OPNsense has
    # no reverse path filtering, so a packet arriving on WAN that claims to come from
    # your own networks is dropped here
    guard_nets = (
        []
        if ("--no-wan-guard" in args or "--only-wireguard" in args)
        else [
            n.strip()
            for n in opt("wan-guard-nets", "10.0.0.0/8").split(",")
            if n.strip()
        ]
    )
    wan_seq = [int(r["sequence"]) for r in rows if r["interface"] == "wan"]
    guard_seq = min(wan_seq) // 2 if wan_seq else stride // 2
    guard = []
    for net in guard_nets:
        row = {c: "" for c in columns}
        row.update(
            {
                "@uuid": "",
                "enabled": "1",
                "statetype": "keep",
                "sequence": str(guard_seq),
                "action": "block",
                "quick": "1",
                "interfacenot": "0",
                "interface": "wan",
                "direction": "in",
                "ipprotocol": "inet",
                "protocol": "any",
                "source_net": net,
                "source_not": "0",
                "destination_net": "any",
                "destination_not": "0",
                "log": "1",
                "description": f"anti-spoofing: {net} must not arrive on WAN",
            }
        )
        guard.append(row)
    if guard:
        notes.append(
            f"  added {len(guard)} anti-spoofing block rule(s) on WAN: "
            f"source {', '.join(guard_nets)}, sequence {guard_seq}, logged "
            "(switch that off in the GUI if the log fills up)"
        )
    rows = guard + rows

    # check the alias names the rules refer to
    alias_names = set()

    def collect(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k == "name" and isinstance(v, str) and v:
                    alias_names.add(v)
                else:
                    collect(v)
        elif isinstance(obj, list):
            for v in obj:
                collect(v)

    try:
        import json

        collect(
            json.load(open(opt("aliases", "opnsense-aliases.json"), encoding="utf-8"))
        )
    except (OSError, ValueError) as e:
        notes.append(f"  ! alias check skipped: {e}")
    iface_names = set(iface_map.values()) | set(iface_map) | {"lan", "wan"}
    inline = re.compile(r"[\d.:/]+$")
    for row in rows:
        for key in ("source_net", "destination_net"):
            v = row[key]
            if v in ("any", "(self)") or v in iface_names or v in alias_names:
                continue
            if inline.fullmatch(v):
                continue
            notes.append(
                f"  ! {key} {v!r} is neither an alias, an interface net "
                "nor an address - check the alias list"
            )
    for row in rows:
        p = row["destination_port"]
        if row["interface"] == "wan" and p == "51820":
            notes.append(
                "  note wan rule: UDP 51820 to this firewall is the "
                "WireGuard listen port, it does nothing until the tunnel "
                "exists"
            )
        if (
            p
            and p not in ("any",)
            and p not in alias_names
            and not re.fullmatch(r"[\d,:\-\s]+", p)
        ):
            notes.append(
                f"  ! destination port {p!r} is not a port alias and not "
                f"numeric - check the alias list"
            )

    def same_key(r):  # the same rule, ignoring description and sequence
        return tuple(
            r[c]
            for c in (
                "interface",
                "action",
                "protocol",
                "icmptype",
                "source_net",
                "source_not",
                "destination_net",
                "destination_not",
                "destination_port",
            )
        )

    have = {same_key(r) for r in existing_dicts}
    dupes = [r for r in rows if same_key(r) in have]
    if dupes:
        print(
            f"note: {len(dupes)} exported rule(s) equal a rule that is already on "
            "the router:"
        )
        for r in dupes:
            print(
                f"  - {r['interface']:<5} {r['action']:<5} {r['protocol']:<7} "
                f"{r['source_net']} -> {r['destination_net']} "
                f"{r['destination_port']:<12} {r['description'][:34]}"
            )
        if "--dedupe" in args:
            rows = [r for r in rows if same_key(r) not in have]
            print(f"  --dedupe: removed {len(dupes)} rule(s)")
        else:
            print(
                "  (your SAMPLE rules are among these; delete the old copy after "
                "importing, or use --dedupe)"
            )

    counts = {}
    for row in rows:
        counts[row["interface"]] = counts.get(row["interface"], 0) + 1
    print(
        "interfaces: "
        + ", ".join(
            f"{k}={counts[k]}" for k in sorted(counts, key=lambda x: (len(x), x))
        )
    )
    print(
        f"summary:    {sum(1 for r in rows if r['enabled'] == '0')} disabled, "
        f"{sum(1 for r in rows if r['action'] != 'pass')} block/reject, "
        f"{sum(1 for r in rows if r['destination_port'])} with destination port, "
        f"{sum(1 for r in rows if r['icmptype'])} with ICMP type"
    )
    for i, iface, r in skip:
        if iface not in WG_IF and only_wg:
            continue
        print(
            f"  - skipped {iface:<10} pfSense #{i:<3} "
            f"{(r.findtext('descr') or '(no description)')[:46]}"
        )
    if only_wg and skip:
        print(f"  (skipped {len(skip)} rules that are not WireGuard rules)")
    for n in notes:
        print(n)

    # OPNsense's importer rejects an empty value for its boolean switches; its own
    # export writes them as 0/1, so mirror that instead of leaving the field empty
    REQUIRED = {
        "disablereplyto": "0",
        "allowopts": "0",
        "nosync": "0",
        "nopfsync": "0",
        "tcpflags_any": "0",
    }
    for row in rows:
        for k, v in REQUIRED.items():
            if row.get(k, "") == "":
                row[k] = v

    if dry:
        print(f"would write {out}: {len(rows)} rules")
        return
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(
            fh, fieldnames=columns, delimiter=";", quoting=csv.QUOTE_MINIMAL
        )
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {out}: {len(rows)} rules, {len(columns)} columns")


if __name__ == "__main__":
    main()
