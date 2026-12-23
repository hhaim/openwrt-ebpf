"""Readable diffs for user changes and their effect on the new defaults."""
import difflib

from uci_merge import Conflict, MISSING, parse_uci, render_uci


def file_diff(name, before, after, old_label, new_label):
    if before == after:
        return ""
    old_data, old_mode = (b"", None) if before is MISSING else before
    new_data, new_mode = (b"", None) if after is MISSING else after
    try:
        if b"\0" in old_data or b"\0" in new_data:
            raise UnicodeError()
        old_text, new_text = old_data.decode("utf-8"), new_data.decode("utf-8")
        if name.startswith("etc/config/"):
            try:
                old_text, new_text = (render_uci(parse_uci(data)).decode() for data in (old_data, new_data))
            except (Conflict, ValueError):
                pass  # Raw text still helps review an unsupported/conflicting file.
        if not name.startswith("etc/config/") and name != "etc/sysctl.conf":
            result = f"Other file changed: {name} (contents omitted)\n" if old_data != new_data else ""
            if old_mode != new_mode:
                mode = lambda value: "absent" if value is None else f"{value:04o}"
                result += f"Mode: {name} {mode(old_mode)} -> {mode(new_mode)}\n"
            return result
        lines = difflib.unified_diff(old_text.splitlines(), new_text.splitlines(),
                                     fromfile=old_label + "/" + name, tofile=new_label + "/" + name,
                                     lineterm="", n=0)
        result = "\n".join(lines)
        result = result + "\n" if result else ""
        if not result and old_text != new_text:
            result = f"Text formatting changed: {name} (line endings or final newline)\n"
    except UnicodeError:
        result = f"Binary content changed: {name} ({len(old_data)} -> {len(new_data)} bytes)\n" if old_data != new_data else ""
    if old_mode != new_mode:
        mode = lambda value: "absent" if value is None else f"{value:04o}"
        result += f"Mode: {name} {mode(old_mode)} -> {mode(new_mode)}\n"
    return result


def render_preview(files, old, new, results, entries, baseline):
    user, proposed = [], []
    for entry in entries:
        name = entry["path"]
        if entry["action"] == "keep-new-generated-or-firmware-file":
            continue
        try:
            before = baseline(old, name)
            user.append(file_diff(name, before, files[name], "original-defaults", "router-current"))
        except Conflict as error:
            user.append(f"Cannot compare {name}: {error}\n")
        if entry["action"] == "conflict":
            proposed.append(f"CONFLICT {name}: {entry['reason']}\n")
            try:
                proposed.append(file_diff(name, baseline(new, name), files[name], "new-defaults",
                                           "router-current (conflict; not applied)"))
            except Conflict:
                pass
        elif name in results:
            proposed.append(file_diff(name, baseline(new, name), results[name], "new-defaults", "proposed-image"))
    return ("Configuration preview: contains private configuration values.\n\n"
            "=== User changes: original defaults -> current router ===\n" +
            ("".join(user) or "No user changes.\n") +
            "\n=== Proposed image changes: new defaults -> merged configuration ===\n" +
            ("".join(proposed) or "No image changes.\n") +
            "\nPreview only: no overlay or image written. Any conflict blocks the merge.\n")
