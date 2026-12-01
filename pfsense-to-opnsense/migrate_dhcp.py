#!/usr/bin/env python3
"""
Add Kea DHCPv4 subnets to an OPNsense config.xml - only for the networks that
actually hand out addresses (the list in --nets).

  usage: python3 migrate_dhcp.py [--dry-run]
         --target=FILE             OPNsense config to read   [opnsense1.import.xml]
         --out=FILE                OPNsense config to write  [same as --target]
         --nets=igb0,vlan02.2      interfaces to enable DHCP for (device name or
                                   OPNsense slot name)
         --pool=3,254              host part of the address range   [.3 - .254]

OPNsense/Kea has no per-interface switch: a subnet is only offered on the
network it belongs to.

Subnets that already exist are never touched. The <subnet4> block already in
the config is used as a template, so option_data / valid_lifetime / ddns / ...
keep the defaults the Web UI would create.
"""

import re
import sys
import uuid
import xml.etree.ElementTree as ET

TARGET = "opnsense1.import.xml"
NETS = ("igb0", "vlan02.2")
POOL = "3,254"


def find_span(text, tag, indent, start=0):
    """Return (inner_text, abs_start, abs_end) of <tag> ... at that indent."""
    m = re.search(
        r"(?ms)^(%s)<%s( [^>]*)?>.*?^\1</%s>" % (indent, tag, tag), text[start:]
    )
    if not m:
        return "", -1, -1
    s, e = start + m.start(), start + m.end()
    inner = text[text.index(">", s) + 1 : text.rindex("</%s>" % tag, s, e)]
    return inner, s, e


def blocks_of(inner, indent, tag):
    """All <tag> blocks at exactly this indent (list: the name may repeat)."""
    return [
        m.group(0)
        for m in re.finditer(
            r"(?m)^%s<%s( [^>]*)?>.*?^%s</%s>" % (indent, tag, indent, tag), inner, re.S
        )
    ]


def subnet_body(template, gw, prefix, pool, descr):
    """Copy of <template> with the per-network values filled in."""
    block = re.sub(r'uuid="[^"]+"', 'uuid="%s"' % uuid.uuid4(), template, count=1)

    def setval(tag, value):
        nonlocal block
        block = re.sub(
            r"(<%s>).*?(</%s>)" % (tag, tag),
            r"\g<1>%s\g<2>" % value,
            block,
            count=1,
            flags=re.S,
        )

    setval("subnet", f"{gw}/{prefix}")
    setval("pools", pool)
    setval("description", descr)
    # option_data caches the values that option_data_autocollect derives from
    # the interface itself; keep them consistent with the interface address.
    for tag in ("domain_name_servers", "routers", "ntp_servers"):
        setval(tag, gw)
    return block


def main():
    args = sys.argv[1:]
    known = ("--dry-run", "--target=", "--out=", "--nets=", "--pool=")
    for a in args:
        if not a.startswith(known):
            sys.exit(
                f"unknown option: {a}\n"
                "usage: migrate_dhcp.py [--dry-run] "
                "[--target=F] [--out=F] [--nets=a,b] [--pool=3,254]"
            )

    def opt(name, default=None):
        for a in args:
            if a.startswith(f"--{name}="):
                return a.split("=", 1)[1]
        return default

    dry = "--dry-run" in args
    target = opt("target", TARGET)
    out = opt("out", target)
    nets = [n.strip() for n in opt("nets", ",".join(NETS)).split(",") if n.strip()]
    lo, hi = (int(v) for v in opt("pool", POOL).split(","))

    text = open(target, encoding="utf-8").read()
    root = ET.fromstring(text)

    # interfaces in this config: device name and slot name -> (ip, mask, descr, slot)
    ifs = {}
    for iface in root.find("interfaces"):
        body = {e.tag: (e.text or "").strip() for e in iface}
        if not body.get("if"):
            continue
        val = (
            body.get("ipaddr", ""),
            body.get("subnet", ""),
            body.get("descr", ""),
            iface.tag,
        )
        ifs[body["if"]] = ifs[iface.tag] = val

    d_inner, d_start, d_end = find_span(text, "dhcp4", "      ")
    s_inner, s_start, s_end = find_span(text, "subnets", "        ", d_start)
    if s_start < 0:
        sys.exit("kea: no <subnets> section inside <dhcp4>")
    existing = blocks_of(s_inner, " " * 10, "subnet4")
    if not existing:
        sys.exit("kea: <subnets> is empty - cannot derive a template")
    configured = {re.search(r"<subnet>(.*?)</subnet>", b).group(1) for b in existing}

    kea_enabled = next(
        (
            d.findtext("general/enabled", "?")
            for d in root.iter("dhcp4")
            if d.find("general") is not None
        ),
        "?",
    )
    print(f"kea: enabled={kea_enabled}, {len(configured)} subnet(s) already defined")

    new, added = [], 0
    for net in nets:
        if net not in ifs:
            print(f"  ! {net:<14} not assigned in <interfaces> - skipped")
            continue
        ip, mask, descr, slot = ifs[net]
        mask = mask.split("/")[-1]
        if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip) or not mask.isdigit():
            print(f"  - {net:<14} no static IPv4 ({ip or '?'}) - skipped")
            continue
        want = f"{ip}/{mask}"
        if want in configured:
            print(f"  = {net:<14} {slot:<5} {want:<15} subnet already defined")
            continue
        pool = (
            f"{'.'.join(ip.split('.')[:3])}.{lo} - {'.'.join(ip.split('.')[:3])}.{hi}"
        )
        if not dry:
            new.append(subnet_body(existing[0], ip, mask, pool, descr or net))
        print(f"  + {net:<14} {slot:<5} {want:<15} pool {pool:<22} {descr}")
        added += 1

    if dry:
        print(f"nothing to add" if not added else f"would add {added} subnet(s)")
        return
    if not added:
        print("nothing to add")
        return

    close = text.rindex("</subnets>", s_start, s_end)
    # the new blocks are copies of one that is already in the file, so their
    # indentation fits; strip the indent that precedes </subnets> first
    head = text[:close].rstrip()
    text = head + "\n" + "\n".join(new) + "\n" + " " * 8 + text[close:]
    open(out, "w", encoding="utf-8").write(text)
    print(f"wrote {out}: {added} new kea subnet(s)")


if __name__ == "__main__":
    main()
