#!/usr/bin/env python3
"""Write the Unbound "Overwrites" (host override) block for OPNsense config.xml.

The pfSense source (<unbound><hosts>) is read from the old config and converted to
OPNsense's unboundplus layout, which is the structure of the entry you created once
in the GUI (unbound-config-snippet.xml).  The snippet is printed to a file so that
you can paste it into <unboundplus> in place of the empty <hosts/> element - the
script never touches a config file itself.

  python3 migrate_unbound.py                       # write unbound-hosts-snippet.xml
  python3 migrate_unbound.py --skip=opnsense       # leave one out
  python3 migrate_unbound.py --target=config.xml   # check the paste point

Existing entries are matched by hostname+domain and keep their UUID, so the one you
made by hand is re-used and not duplicated.  A CNAME ("Alias Override") in pfSense
would go to <aliases/>, which your pfSense config never had.
"""
import sys
import uuid
import xml.etree.ElementTree as ET

INDENT = "  "
# the <hosts/> element sits inside <unboundplus>, which is indented by 6 spaces in
# the config, so the pasted block lines up with the rest of the file
BASE = 6
HOST_FIELDS = ["enabled", "hostname", "domain", "rr", "mxprio", "mx", "ttl",
               "server", "txtdata", "addptr", "description"]


def text(el, tag):
    child = el.find(tag)
    return (child.text or "").strip() if child is not None and child.text else ""


def esc(v):
    return (v.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def pf_entries(source):
    """pfSense <unbound><hosts> entries -> (hostname, domain, ip, description)."""
    root = ET.parse(source).getroot()
    unbound = root.find("unbound")
    if unbound is None:
        sys.exit(f"{source}: no <unbound> section")
    out = []
    for h in unbound.findall("hosts"):
        host, domain, ip = text(h, "host"), text(h, "domain"), text(h, "ip")
        if not host or not ip:
            continue
        out.append((host, domain, ip, text(h, "descr")))
    for a in unbound.findall("acls"):                    # access lists are not records
        for r in a.findall("row"):
            net, mask = text(r, "acl_network"), text(r, "mask")
            if net:
                print(f"  note: pfSense Unbound access list entry {net}/{mask} "
                      f"({text(r, 'description') or 'no description'}) is not a DNS "
                      "record, nothing to migrate")
    return out


def existing_entries(path):
    """UUIDs of entries you created already, keyed by hostname+domain."""
    keep = {}
    try:
        root = ET.fromstring(open(path).read())
    except FileNotFoundError:
        return keep
    for h in root.iter("host"):
        if h.get("uuid"):
            keep[(text(h, "hostname"), text(h, "domain"))] = h.get("uuid")
    return keep


def main():
    args = sys.argv[1:]

    def opt(name, default=None):
        for a in args:
            if a.startswith(f"--{name}="):
                return a.split("=", 1)[1]
        return default

    bad = [a for a in args
           if not a.startswith(("--source=", "--existing=", "--out=", "--target=",
                                "--skip="))]
    if bad:
        sys.exit(f"unknown option(s): {', '.join(bad)}")

    source = opt("source", "pfsense-redacted.xml")
    existing = existing_entries(opt("existing", "unbound-config-snippet.xml"))
    skip = {s.strip() for s in (opt("skip", "") or "").split(",") if s.strip()}

    entries = pf_entries(source)
    lines, seen = [], []
    for host, domain, ip, descr in entries:
        if host in skip:
            print(f"  skipping {host}.{domain}")
            continue
        key = (host, domain)
        name = f"{host}.{domain}" if domain else host
        if name in seen:
            print(f"  note: {name} is listed twice in pfSense, importing once")
            continue
        seen.append(name)
        uid = existing.get(key) or str(uuid.uuid4())
        if key in existing:
            print(f"  keeping the entry you made in the GUI: {name} (uuid {uid})")
        lines.append(f"{'':>{BASE + 2}}<host uuid=\"{uid}\">")
        values = {"enabled": "1", "hostname": host, "domain": domain, "rr": "A",
                  "mxprio": "", "mx": "", "ttl": "", "server": ip, "txtdata": "",
                  "addptr": "1", "description": descr}
        for f in HOST_FIELDS:
            v = values[f]
            pad = " " * (BASE + 4)
            lines.append(f"{pad}<{f}>{esc(v)}</{f}>" if v else f"{pad}<{f}/>")
        lines.append(f"{'':>{BASE + 2}}</host>")

    out = opt("out", "unbound-hosts-snippet.xml")
    body = "\n".join([" " * BASE + "<hosts>"] + lines + [" " * BASE + "</hosts>"])
    open(out, "w").write(body + "\n")

    print(f"source:  {source}: {len(entries)} host override(s)")
    print(f"router:  {len(existing)} entry/entries already created in the GUI")
    print(f"snippet: {out}: {len(lines)} line(s), {len(seen)} record(s)")
    for ip in {i for _, _, i, _ in entries}:
        names = [h for h, _, j, _ in entries if j == ip]
        if len(names) > 1:
            print(f"  note: {ip} has {len(names)} names: {', '.join(names)}"
                  " - each gets its own A record, as in pfSense")
    if any(h == "opnsense" for h, _, _, _ in entries) and "opnsense" not in skip:
        for h, d, i, _ in entries:
            if h == "opnsense":
                print(f"  note: {h}.{d} -> {i} is the temporary entry for the old "
                      "management address, drop it with --skip=opnsense if unwanted")

    target = opt("target")
    if target:
        xml = open(target).read()
        if "<hosts/>" not in xml and "<hosts>" not in xml:
            print(f"  note: {target} has no empty <hosts/> element to replace")
        else:
            start = xml.index("<unboundplus")
            end = xml.index("</unboundplus>")
            where = xml[start:end]
            print(f"  paste point in {target}: "
                  f"{'<hosts/> is there, replace it' if '<hosts/>' in where else 'see above'}")
        merged = xml.replace("<hosts/>", body, 1)
        ET.fromstring(merged)
        print(f"  check: {target} + snippet parses as XML")


if __name__ == "__main__":
    main()
