#!/usr/bin/env python3
"""
Transfer pfSense VLANs + interface assignments into an OPNsense config.xml.

  source : pfsense-redacted.xml                    (pfSense config)
  target : opnsense1-redacted.xml                  (OPNsense config, not modified)
  output : opnsense1.import.xml                    (new file, ready to import)
           interface-mapping.md                    (pfSense optN -> OPNsense optN)

Transfer rules:
  * every pfSense VLAN of the trunk is created in <vlans>; existing ones are kept
  * every enabled pfSense OPT interface is assigned in <interfaces> using the
    same OPT number as on pfSense (opt1 -> opt1, ...), so that the
    pfSense firewall rules can be rewritten one-to-one in a later step
  * OPNsense assignments that point at the same device are reused: their fields
    are inherited, missing IP/subnet/descr are taken from pfSense
  * wan, lan and lo0 are copied verbatim - the two boxes have different physical
    port layouts, so they need a manual decision (see the notes it prints)

Options (defaults in []):
  --dry-run                  print the plan, write nothing
  --opt-numbering=pfsense    "append": fill the free OPT slots instead
  --trunk=igb2=igb2          map a pfSense device onto an OPNsense device
  --include-wireguard        assign the pfSense tun_wg0 interface as well
  --descr=opnsense           interface labels "igb2_SOMETHING"
  --descr=plain              plain names
  --descr=keep               keep the label that is already in the OPNsense config
  --vlan-naming=auto         "parent" -> device name "igb2.2" (pfSense style);
                             auto = the naming already used in the target config
                             (igb2 + tag 2 -> "vlan02.2")
  --vlan-prefix=NAME         force the VLAN device prefix instead of the one
                             detected in the target config
  --out=FILE --map=FILE      output file names
  --target=FILE            read that OPNsense config instead of the default one
"""

import re
import sys
import uuid
from collections import OrderedDict

PFSENSE = "pfsense-redacted.xml"
TARGET = "opnsense1-redacted.xml"
OUT, MAP = "opnsense1.import.xml", "interface-mapping.md"


def field(body, tag, default=""):
    m = re.search(rf"<{tag}>(.*?)</{tag}>", body, re.S)
    if not m:
        return default
    value = m.group(1).strip()
    cdata = re.fullmatch(r"<!\[CDATA\[(.*)\]\]>", value, re.S)
    if cdata:
        value = cdata.group(1).strip()
    for entity, char in (
        ("&#039;", "'"),
        ("&amp;", "&"),
        ("&lt;", "<"),
        ("&gt;", ">"),
        ("&quot;", '"'),
    ):
        value = value.replace(entity, char)
    return value


def section(text, tag, indent_re):
    """(inner, start, end) of <tag ...> ... </tag> anchored at the file level."""
    m = re.search(
        rf"^{indent_re}<{tag}[^>]*>\n(.*?)\n{indent_re}</{tag}>", text, re.S | re.M
    )
    return m.group(1), m.start(), m.end()


def element_list(inner, indent):
    """[(name, element text)] of child elements at the given indent."""
    out = []
    pat = re.compile(
        rf"^{indent}<(?P<name>\w+)(?P<attrs>[^>/]*)>.*?^{indent}"
        rf"</(?P=name)>",
        re.S | re.M,
    )
    for m in pat.finditer(inner):
        out.append((m.group("name"), m.group(0)))
    return out


def elements(inner, indent):
    return OrderedDict(element_list(inner, indent))


def pfsense_tables(path):
    text = open(path, encoding="utf-8").read()
    inner, _, _ = section(text, "interfaces", r"\t+")
    ifs = OrderedDict()
    for name, body in elements(inner, r"\t\t").items():
        ifs[name] = {
            "if": field(body, "if"),
            "descr": field(body, "descr"),
            "ipaddr": field(body, "ipaddr"),
            "subnet": field(body, "subnet"),
            "mtu": field(body, "mtu"),
            "mss": field(body, "mss"),
            "enabled": bool(re.search(r"<enable[ />]", body))
            and not re.search(r"<enable>0</enable>", body),
        }
    vlans = []
    vinner, _, _ = section(text, "vlans", r"\t+")
    for body in re.findall(r"<vlan>.*?</vlan>", vinner, re.S):
        vlans.append(
            {
                "if": field(body, "if"),
                "tag": field(body, "tag"),
                "descr": field(body, "descr"),
                "vlanif": field(body, "vlanif"),
            }
        )
    return ifs, vlans


def vlan_prefix(existing, trunk, override=None):
    """OPNsense VLAN device prefix learned from the target config (igb2 -> vlan02)."""
    if override:
        return override
    for body in existing.values():
        if f"<if>{trunk}</if>" in body:
            m = re.search(r"<vlanif>(\S+?)\.\d+</vlanif>", body)
            if m:
                return m.group(1)
    m = re.search(r"\d+$", trunk)
    return "vlan" + (m.group(1).zfill(2) if m else "00")


def vlan_name_of(trunk, tag, prefix, style):
    if style == "parent":
        return f"{trunk}.{tag}"
    return f"{prefix}.{tag}"


def iface_name(device, name):
    """OPNsense UI label: physical ports 'igb2_NAME', VLANs 'vlan02.2-NAME'."""
    return f"{device}{'-' if device.startswith('vlan') else '_'}{name}"


def opt_element(slot, template, device, descr, ip, subnet):
    """Build <optN>, inheriting field order and values from an existing entry."""
    order = []
    values = {
        "if": device,
        "descr": descr,
        "enable": "1",
        "lock": "1",
        "spoofmac": None,
        "blockbogons": "1",
        "ipaddr": ip or "",
        "subnet": subnet or "",
    }
    if template:
        for m in re.finditer(rf"^      <(\w+)( [ \t]*)?(/>|>)", template, re.M):
            tag = m.group(1)
            if tag not in order:
                order.append(tag)
            if m.group(3) == ">":
                values[tag] = field(template, tag)
            else:
                values[tag] = None
    for tag in (
        "if",
        "descr",
        "enable",
        "lock",
        "spoofmac",
        "blockbogons",
        "ipaddr",
        "subnet",
    ):
        if tag not in order:
            order.append(tag)
    if ip:
        values["ipaddr"] = ip
    if subnet:
        values["subnet"] = subnet
    values["if"], values["descr"] = device, descr
    values["enable"] = "1"
    lines = (
        [f"    <{slot}>"]
        + [
            f"      <{tag}>{values[tag]}</{tag}>"
            if values[tag] is not None
            else f"      <{tag} />"
            for tag in order
        ]
        + [f"    </{slot}>"]
    )
    return "\n".join(lines)


def main():
    args = sys.argv[1:]
    known = (
        "--dry-run",
        "--include-wireguard",
        "--opt-numbering=",
        "--trunk=",
        "--descr=",
        "--vlan-naming=",
        "--vlan-prefix=",
        "--out=",
        "--map=",
        "--target=",
    )
    for a in args:
        if not a.startswith(known):
            sys.exit(f"unknown option: {a}\nsee the docstring for the options")

    def opt(name, default=None):
        for a in args:
            if a.startswith(f"--{name}="):
                return a.split("=", 1)[1]
            if a == f"--{name}":
                return ""
        return default

    dry = "--dry-run" in args
    numbering = opt("opt-numbering", "pfsense")
    include_wg = "--include-wireguard" in args
    descr_style = opt("descr", "opnsense")
    out, mapfile = opt("out", OUT), opt("map", MAP)
    target = opt("target", TARGET)
    vlan_style = opt("vlan-naming", "auto")
    prefix_override = opt("vlan-prefix")
    trunk_map = dict(
        a.split("=", 1)[1].split("=") for a in args if a.startswith("--trunk=")
    )

    src_if, src_vlan = pfsense_tables(PFSENSE)
    text = open(target, encoding="utf-8").read()
    i_inner, i_start, i_end = section(text, "interfaces", "  ")
    v_inner, v_start, v_end = section(text, "vlans", "  ")
    t_if, vlan_bodies = elements(i_inner, "    "), element_list(v_inner, "    ")
    t_opt = {n: b for n, b in t_if.items() if re.fullmatch(r"opt\d+", n)}
    t_vlan_by_dev = OrderedDict(
        (f"{field(b, 'if')}.{field(b, 'tag')}", b) for _, b in vlan_bodies
    )
    t_vlan = t_vlan_by_dev

    print(f"pfSense:  {len(src_if)} interfaces, {len(src_vlan)} vlans")
    print(f"target:   {len(t_if)} interfaces, {len(t_vlan)} vlans [{target}]")
    print(
        "OPNsense devices in use:",
        sorted({field(b, "if") for b in t_if.values() if field(b, "if")}),
        "",
    )
    print("\n-- vlans " + "-" * 58)
    vlan_name, new_vlan = {}, []
    for v in src_vlan:
        trunk = trunk_map.get(v["if"], v["if"])
        name = vlan_name_of(
            trunk,
            v["tag"],
            vlan_prefix(t_vlan_by_dev, trunk, prefix_override),
            vlan_style,
        )
        vlan_name[v["vlanif"]] = name
        key = f"{trunk}.{v['tag']}"
        if key in t_vlan_by_dev:
            print(
                f"  = tag {v['tag']:>3} on {trunk:<5} {v['descr']:<20}"
                f"already defined as {field(t_vlan_by_dev[key], 'vlanif')}"
            )
            continue
        new_vlan.append(
            f'    <vlan uuid="{uuid.uuid4()}">\n'
            f"      <if>{trunk}</if>\n      <tag>{v['tag']}</tag>\n"
            f"      <pcp>0</pcp>\n      <proto />\n"
            f"      <descr>{v['descr']}</descr>\n"
            f"      <vlanif>{name}</vlanif>\n    </vlan>"
        )
        print(f"  + tag {v['tag']:>3} on {trunk:<5} {v['descr']:<20}-> {name}")

    def device_of(sname):
        return vlan_name.get(src_if[sname]["if"], src_if[sname]["if"])

    src_opt = [n for n in src_if if re.fullmatch(r"opt\d+", n)]
    inherit = {}  # pfSense optN -> OPNsense entry whose fields to reuse
    for sname in src_opt:
        for tname, body in t_opt.items():
            if field(body, "if") in (device_of(sname), src_if[sname]["if"]):
                inherit[sname] = tname

    print("\n-- interfaces " + "-" * 54)

    # OPNsense entries whose device matches a pfSense interface are rewritten at
    # the pfSense slot number; the remaining ones keep their own slot number
    rewritten = {inherit[s] for s in src_opt if s in inherit}
    planned, reserved = [], {t for t in t_opt if t not in rewritten}
    for sname in src_opt:
        d = src_if[sname]
        if not d["enabled"]:
            print(f"  - {sname:<5} {d['descr']:<20}disabled on pfSense, skipped")
            continue
        if d["if"] == "tun_wg0" and not include_wg:
            print(
                f"  - {sname:<5} {d['descr']:<20}tun_wg0 skipped (create the "
                f"WireGuard tunnel first, then assign it to {sname})"
            )
            continue
        slot = sname if numbering == "pfsense" else None
        if slot in reserved:
            free = next(f"opt{n}" for n in range(1, 999) if f"opt{n}" not in reserved)
            print(
                f"  ! {slot} is taken by an OPNsense entry that pfSense does not "
                f"cover -> {sname} gets {free}"
            )
            slot = free
        elif not slot:
            slot = next(f"opt{n}" for n in range(1, 999) if f"opt{n}" not in reserved)
        reserved.add(slot)
        planned.append((sname, slot))

    # OPNsense entries that no pfSense interface rewrites are kept as they are
    slots = OrderedDict((t, t_opt[t]) for t in t_opt if t not in rewritten)
    for t, body in slots.items():
        print(
            f"  ! {t} ({field(body, 'if')}) has no pfSense counterpart on this "
            f"device -> stays {t}"
        )

    mapping = []
    for sname, slot in planned:
        d, tname = src_if[sname], inherit.get(sname)
        template = t_opt[tname] if tname else None
        dev = device_of(sname)
        descr = d["descr"] if descr_style == "plain" else iface_name(dev, d["descr"])
        if descr_style == "keep" and template:
            descr = field(template, "descr") or descr
        slots[slot] = opt_element(slot, template, dev, descr, d["ipaddr"], d["subnet"])
        tag = (
            f" (keeping OPNsense {tname} settings)"
            if tname and slot == tname
            else (f" (reusing fields of {tname})" if tname else "")
        )
        mark = "=" if tname and slot == tname else "+"
        print(
            f"  {mark} {sname:<5} {d['descr']:<20}-> {slot:<5} {dev:<16}"
            f"{d['ipaddr']}/{d['subnet']}{tag}"
        )
        mapping.append((sname, slot, dev, d, descr))

    order = sorted(slots, key=lambda n: int(re.sub(r"\D", "", n)))
    print("\nresulting OPNsense interface assignments")
    for slot in order:
        b = slots[slot]
        print(f"  {slot:<6} {field(b, 'if'):<16} {field(b, 'descr')}")
    print(
        f"  wan/lan kept as-is: wan={field(t_if['wan'], 'if')} "
        f"({field(t_if['wan'], 'descr')}), "
        f"lan={field(t_if['lan'], 'if')} ({field(t_if['lan'], 'descr')}) "
        f"-> pfSense wan={src_if['wan']['if']} ({src_if['wan']['descr']}), "
        f"lan={src_if['lan']['if']} ({src_if['lan']['descr']})"
    )

    if dry:
        print("\n(dry run, nothing written)")
        return

    head = "\n".join(t_if[n] for n in ("wan", "lan", "lo0") if n in t_if)
    body = "\n".join(slots[s] for s in order)
    new_if = f"  <interfaces>\n{head}\n{body}\n  </interfaces>"
    new_text = text[:i_start] + new_if + text[i_end:]
    if new_vlan:
        m = re.search(r"^  <vlans[^>]*>\n.*?\n  </vlans>", new_text, re.S | re.M)
        blk = m.group(0).replace(
            "\n  </vlans>", "\n" + "\n".join(new_vlan) + "\n  </vlans>"
        )
        new_text = new_text[: m.start()] + blk + new_text[m.end() :]
    open(out, "w", encoding="utf-8").write(new_text)

    with open(mapfile, "w", encoding="utf-8") as fh:
        fh.write(
            "# pfSense -> OPNsense interface mapping\n\n"
            f"source: `{PFSENSE}`  ->  target: `{out}`\n\n"
            "| pfSense | OPNsense | OPNsense device | address | description "
            "| pfSense device |\n|---|---|---|---|---|---|\n"
        )
        for sname, slot, dev, d, descr in sorted(
            mapping, key=lambda r: int(re.sub(r"\D", "", r[0]))
        ):
            fh.write(
                f"| {sname} | {slot} | {dev} | {d['ipaddr']}/{d['subnet']} "
                f"| {descr} | {d['if']} |\n"
            )
        fh.write(
            "\n## not migrated\n\n* wan/lan/lo0 of the OPNsense config are "
            "unchanged (physical ports differ)\n"
            "* tun_wg0 (WireGuard) - create the tunnel first, then use the "
            "reserved OPT slot of pfSense opt8\n"
        )
    print(f"\nwrote {out}\nwrote {mapfile}")


if __name__ == "__main__":
    main()
