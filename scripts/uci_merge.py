"""Conservative three-way merging for UCI and account files."""
from copy import deepcopy
from dataclasses import dataclass, field
from ipaddress import IPv4Interface
import re
import shlex

MISSING = object()


class Conflict(ValueError):
    pass


def merge_value(old, live, new, merge_lists=True):
    if live == old or live == new:
        return new
    if new == old:
        return live
    if merge_lists and all(isinstance(value, list) for value in (old, live, new)):
        if any(len(value) != len(set(value)) for value in (old, live, new)):
            raise Conflict("duplicate-list-values")
        kept = [item for item in old if item in live]
        added = [item for item in live if item not in old]
        if live != kept + added:
            raise Conflict("list-order-changed")
        removed = set(old) - set(live)
        result = [item for item in new if item not in removed]
        return result + [item for item in added if item not in result]
    raise Conflict("both-user-and-new-default-changed")


@dataclass(eq=True)
class Section:
    type: str
    name: str = None
    options: dict = field(default_factory=dict)


def parse_uci(data):
    sections = []
    for line in data.decode("utf-8").splitlines():
        tokens = shlex.split(line, comments=True, posix=True)
        if not tokens:
            continue
        command, *args = tokens
        if command == "config" and len(args) in (1, 2):
            if any(not re.fullmatch(r"[A-Za-z0-9_-]+", value) for value in args):
                raise Conflict("unsupported-section-name")
            sections.append(Section(args[0], args[1] if len(args) == 2 else None))
        elif command in ("option", "list") and len(args) == 2 and sections:
            key, value = args
            if not re.fullmatch(r"[A-Za-z0-9_]+", key):
                raise Conflict("unsupported-option-name")
            options = sections[-1].options
            if command == "list":
                if key in options and not isinstance(options[key], list):
                    raise Conflict("mixed-option-and-list")
                options.setdefault(key, []).append(value)
            else:
                if key in options:
                    raise Conflict("duplicate-option")
                options[key] = value
        else:
            raise Conflict("unsupported-UCI-syntax")
    return sections


def render_uci(sections):
    lines = []
    for section in sections:
        name = " " + shlex.quote(section.name) if section.name is not None else ""
        lines.append("config " + shlex.quote(section.type) + name)
        for key, value in section.options.items():
            values = value if isinstance(value, list) else [value]
            for item in values:
                lines.append("\t" + ("list" if isinstance(value, list) else "option") +
                             " " + shlex.quote(key) + " " + shlex.quote(item))
        lines.append("")
    return ("\n".join(lines) + "\n").encode()


IDENTITIES = {"forwarding": ("src", "dest"), "host": ("mac",),
              "switch_vlan": ("device", "vlan"), "route": ("interface", "target"),
              "route6": ("interface", "target")}


def index_sections(groups):
    # Anonymous indices are unstable across releases. Use names/natural keys or
    # an anonymous type only when all three files contain at most one of it.
    counts = [{kind: sum(s.name is None and s.type == kind for s in group)
               for kind in {s.type for s in group}} for group in groups]
    maps, unkeyed = [], []
    for group in groups:
        indexed, unresolved = {}, []
        for section in group:
            if section.name is not None:
                key = ("named", section.name)
            elif isinstance(section.options.get("name"), str):
                key = ("anonymous", section.type, "name", section.options["name"])
            elif section.type in IDENTITIES and all(isinstance(section.options.get(k), str)
                                                    for k in IDENTITIES[section.type]):
                key = ("anonymous", section.type, *(section.options[k] for k in IDENTITIES[section.type]))
            elif all(count.get(section.type, 0) <= 1 for count in counts):
                key = ("singleton", section.type)
            else:
                unresolved.append(section)
                continue
            if key in indexed:
                raise Conflict("duplicate-section-identity")
            indexed[key] = section
        maps.append(indexed)
        unkeyed.append(unresolved)
    if unkeyed[0] != unkeyed[1]:
        raise Conflict("ambiguous-anonymous-sections")
    return maps


def normalize_release_syntax(groups, config_name):
    if config_name == "etc/config/network":
        # 25.12 emits IPv4 CIDR lists instead of scalar address + netmask.
        targets = {section.name: section for section in groups[2]
                   if section.type == "interface" and section.name is not None}
        for group in groups[:2]:
            for section in group:
                target = targets.get(section.name)
                if section.type != "interface" or target is None:
                    continue
                addresses = target.options.get("ipaddr")
                if (not isinstance(addresses, list) or len(addresses) != 1
                        or "/" not in addresses[0] or "netmask" in target.options):
                    continue
                address, mask = (section.options.get(key) for key in ("ipaddr", "netmask"))
                if not isinstance(address, str) or not isinstance(mask, str) or "/" in address:
                    continue
                try:
                    IPv4Interface(addresses[0])
                    cidr = str(IPv4Interface(address + "/" + mask))
                except ValueError:
                    raise Conflict("invalid-IPv4-address-or-netmask") from None
                section.options["ipaddr"] = [cidr]
                del section.options["netmask"]
    elif config_name == "etc/config/system":
        systems = [[section for section in group if section.type == "system"] for group in groups]
        if not all(len(sections) == 1 for sections in systems):
            return
        old, live, new = (sections[0].options for sections in systems)
        if (old.get("timezone") == "UTC" and "zonename" not in old
                and new.get("timezone") == "GMT0" and new.get("zonename") == "UTC"):
            # These represent the same default; a configured local zone is a user delta.
            old.update(timezone="GMT0", zonename="UTC")
            if live.get("timezone") == "UTC":
                live["timezone"] = "GMT0"
                live.setdefault("zonename", "UTC")


def merge_uci(old_data, live_data, new_data, config_name=None):
    old, live, new = (parse_uci(data) for data in (old_data, live_data, new_data))
    if old == live:
        return new_data, []
    normalize_release_syntax((old, live, new), config_name)
    old_map, live_map, new_map = index_sections((old, live, new))
    result = deepcopy(new)
    copies = {id(section): copied for section, copied in zip(new, result)}
    result_map = {key: copies[id(section)] for key, section in new_map.items()}
    changes = []
    for key in dict.fromkeys((*old_map, *live_map)):
        before, current, target = (mapping.get(key, MISSING) for mapping in (old_map, live_map, new_map))
        if before == current:
            continue
        label = "/".join(key[:2])  # Keep natural-key option values out of the report.
        if before is MISSING or current is MISSING:
            chosen = merge_value(before, current, target)
            if chosen == target:
                continue
            if target is not MISSING:
                result.remove(result_map[key])
            if chosen is not MISSING:
                result.append(deepcopy(chosen))
            changes.append({"section": label, "action": "delete" if chosen is MISSING else "add"})
            continue
        if target is MISSING or before.type != current.type or before.type != target.type:
            raise Conflict("section-removed-or-type-changed: " + label)
        merged = result_map[key]
        for option in dict.fromkeys((*before.options, *current.options)):
            a, b, c = (s.options.get(option, MISSING) for s in (before, current, target))
            if a == b:
                continue
            try:
                value = merge_value(a, b, c, merge_lists=not (
                    config_name == "etc/config/network" and option == "ipaddr"))
            except Conflict as error:
                raise Conflict(label + "/" + option + ": " + str(error)) from error
            if value is MISSING:
                merged.options.pop(option, None)
            else:
                merged.options[option] = value
            changes.append({"section": label, "option": option, "action": "delete" if value is MISSING else "set"})
    return render_uci(result), changes


def merge_accounts(old_data, live_data, new_data, columns):
    def records(data):
        result = {}
        for line in data.decode().splitlines():
            fields = line.split(":")
            if len(fields) != columns or not fields[0] or fields[0] in result:
                raise Conflict("unsupported-account-file")
            result[fields[0]] = fields
        return result

    old, live, new = (records(data) for data in (old_data, live_data, new_data))
    result = deepcopy(new)
    changes = []
    for name in dict.fromkeys((*old, *live)):
        a, b, c = (mapping.get(name, MISSING) for mapping in (old, live, new))
        if a == b:
            continue
        if a is MISSING or b is MISSING or c is MISSING:
            chosen = merge_value(a, b, c)
        else:
            chosen = [name] + [merge_value(x, y, z) for x, y, z in zip(a[1:], b[1:], c[1:])]
        if chosen is MISSING:
            result.pop(name, None)
        else:
            result[name] = chosen
        changes.append({"record": name, "action": "delete" if chosen is MISSING else "set"})
    if columns == 7:
        uids = [fields[2] for fields in result.values()]
        if len(uids) != len(set(uids)):
            raise Conflict("account-UID-collision")
    return ("\n".join(":".join(fields) for fields in result.values()) + "\n").encode(), changes
