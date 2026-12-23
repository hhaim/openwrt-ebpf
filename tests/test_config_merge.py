import base64
import json
import os
import subprocess
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import contextlib
import io

import test_pipeline as pipeline
BOARD, archive, prepare, rpc = pipeline.BOARD, pipeline.archive, pipeline.prepare, pipeline.rpc
from defaults_snapshot import snapshot
from uci_merge import Conflict, merge_accounts, merge_uci, parse_uci


def network(address="192.0.2.1", extra=""):
    return ("config interface lan\n option ipaddr '" + address + "'\n" + extra).encode()


class ConfigMergeTests(unittest.TestCase):
    setUp = pipeline.PipelineTests.setUp
    def migrate(self, old, live, new, source="image-offline", old_board=BOARD, new_board=None, preview=False):
        new_board = new_board or {**BOARD, "release": {**BOARD["release"], "version": "25.12.5", "revision": "r-new"}}
        for name, files, board in (("old", old, old_board), ("new", new, new_board)):
            document = snapshot(board, archive(files), source)
            (self.root / (name + ".json")).write_text(json.dumps(document))
        metadata = {"supported_devices": [BOARD["board_name"]], "version": {
            "dist": "OpenWrt", **{k: "25.12.5" if k == "version" else "r-new" if k == "revision" else "rockchip/armv8"
                                  for k in ("version", "revision", "target")}}}
        (self.root / "image.json").write_text(json.dumps(metadata))
        (self.root / "backup.tar.gz").write_bytes(archive(live))
        return prepare.prepare(self.root / "backup.tar.gz", self.board, self.root / "overlay",
                               self.root / "old.json", self.root / "new.json", self.root / "image.json",
                               self.root / "report.json", preview=preview,
                               diff_file=self.root / "preview.diff" if preview else None)

    def test_changed_address_preserves_new_fields_and_unchanged_default_changes(self):
        old = {"etc/config/network": network(extra=" option metric '0'\n")}
        live = {"etc/config/network": network("198.51.100.1", " option metric '0'\n")}
        new = {"etc/config/network": network(extra=" option metric '10'\n option device 'br-lan'\n")}
        report = self.migrate(old, live, new)
        options = parse_uci((self.root / "overlay/etc/config/network").read_bytes())[0].options
        self.assertEqual(options, {"ipaddr": "198.51.100.1", "metric": "10", "device": "br-lan"})
        self.assertEqual(report["status"], "ready")

    def test_legacy_ipv4_address_and_mask_merge_into_new_cidr_list(self):
        old = b"config interface lan\n option proto static\n option ipaddr 192.0.2.1\n option netmask 255.255.255.0\n"
        live = old.replace(b"192.0.2.1", b"198.51.100.138")
        new = b"config interface lan\n option proto static\n list ipaddr 192.0.2.1/24\n option metric 10\n"
        self.migrate({"etc/config/network": old}, {"etc/config/network": live}, {"etc/config/network": new})
        options = parse_uci((self.root / "overlay/etc/config/network").read_bytes())[0].options
        self.assertEqual(options["ipaddr"], ["198.51.100.138/24"])
        self.assertNotIn("netmask", options)
        self.assertEqual(options["metric"], "10")

    def test_legacy_user_netmask_change_is_preserved_in_cidr(self):
        old = b"config interface lan\n option ipaddr 192.0.2.1\n option netmask 255.255.255.0\n"
        live = old.replace(b"255.255.255.0", b"255.255.0.0")
        new = b"config interface lan\n list ipaddr 192.0.2.1/24\n"
        merged, _ = merge_uci(old, live, new, config_name="etc/config/network")
        self.assertEqual(parse_uci(merged)[0].options["ipaddr"], ["192.0.2.1/16"])

    def test_real_default_ip_or_subnet_change_still_conflicts_without_adding_addresses(self):
        old = b"config interface lan\n option ipaddr 192.0.2.1\n option netmask 255.255.255.0\n"
        live = old.replace(b"192.0.2.1", b"198.51.100.138")
        for address in ("203.0.113.1/24", "192.0.2.1/16"):
            new = ("config interface lan\n list ipaddr " + address + "\n").encode()
            with self.subTest(address=address), self.assertRaisesRegex(Conflict, "ipaddr"):
                merge_uci(old, live, new, config_name="etc/config/network")

    def test_invalid_legacy_netmask_conflicts_without_leaking_its_value(self):
        old = b"config interface lan\n option ipaddr 192.0.2.1\n option netmask private-invalid-mask\n"
        new = b"config interface lan\n list ipaddr 192.0.2.1/24\n"
        with self.assertRaisesRegex(Conflict, "invalid-IPv4") as raised:
            merge_uci(old, old + b" option metric 1\n", new, config_name="etc/config/network")
        self.assertNotIn("private-invalid-mask", str(raised.exception))

    def test_local_timezone_survives_equivalent_utc_default_change(self):
        old = b"config system\n option timezone UTC\n option hostname OpenWrt\n"
        live = b"config system\n option timezone IST-2IDT,M3.4.4/26,M10.5.0\n option zonename Asia/Jerusalem\n option hostname OpenWrt\n"
        new = b"config system\n option timezone GMT0\n option zonename UTC\n option hostname OpenWrt\n option log_size 128\n"
        configs = {"etc/config/network": network()}
        self.migrate({**configs, "etc/config/system": old}, {**configs, "etc/config/system": live},
                     {**configs, "etc/config/system": new})
        options = parse_uci((self.root / "overlay/etc/config/system").read_bytes())[0].options
        self.assertEqual(options["timezone"], "IST-2IDT,M3.4.4/26,M10.5.0")
        self.assertEqual(options["zonename"], "Asia/Jerusalem")
        self.assertEqual(options["log_size"], "128")

    def test_real_default_timezone_change_is_not_silently_overridden(self):
        old = b"config system\n option timezone UTC\n"
        live = b"config system\n option timezone IST-2\n option zonename Asia/Jerusalem\n"
        new = b"config system\n option timezone CET-1\n option zonename Europe/Berlin\n"
        with self.assertRaisesRegex(Conflict, "timezone"):
            merge_uci(old, live, new, config_name="etc/config/system")

    def test_schema_normalization_does_not_apply_to_other_config_files(self):
        old = b"config interface lan\n option ipaddr 192.0.2.1\n option netmask 255.255.255.0\n"
        live = old.replace(b"192.0.2.1", b"198.51.100.138")
        new = b"config interface lan\n list ipaddr 192.0.2.1/24\n"
        with self.assertRaises(Conflict):
            merge_uci(old, live, new, config_name="etc/config/custom")

    def test_unchanged_file_is_not_copied(self):
        self.migrate({"etc/config/network": network()}, {"etc/config/network": network()},
                     {"etc/config/network": network("203.0.113.1")})
        self.assertFalse((self.root / "overlay/etc/config/network").exists())

    def test_same_setting_changed_on_both_sides_stops_without_overlay_or_values_in_report(self):
        with self.assertRaisesRegex(ValueError, "Migration conflicts"):
            self.migrate({"etc/config/network": network()}, {"etc/config/network": network("private-user-value")},
                         {"etc/config/network": network("private-new-value")})
        self.assertFalse((self.root / "overlay").exists())
        report = (self.root / "report.json").read_text()
        self.assertIn("ipaddr", report)
        self.assertNotIn("private-user-value", report)
        self.assertNotIn("private-new-value", report)
        self.assertEqual(os.stat(self.root / "report.json").st_mode & 0o777, 0o600)

    def test_partial_rom_missing_first_boot_defaults_stops(self):
        with self.assertRaisesRegex(ValueError, "Migration conflicts"):
            self.migrate({}, {"etc/config/network": network()}, {"etc/config/network": network()}, source="rom")
        self.assertIn("missing-default", (self.root / "report.json").read_text())
        self.assertFalse((self.root / "overlay").exists())

    def test_wrong_original_and_new_firmware_identity_rejected(self):
        data = {"etc/config/network": network()}
        wrong = {**BOARD, "release": {**BOARD["release"], "revision": "wrong"}}
        with self.assertRaisesRegex(ValueError, "Original defaults do not match"):
            self.migrate(data, data, data, old_board=wrong)
        with self.assertRaisesRegex(ValueError, "New defaults do not match"):
            self.migrate(data, data, data, new_board=BOARD)

    def test_overlay_directory_modes_do_not_restrict_etc_in_the_image(self):
        old = {"etc/config/network": network()}
        live = {"etc/config/network": network("198.51.100.138"), "etc/shadow": b"private-hash\n", "root/custom": b"private\n"}
        self.migrate(old, live, old)
        overlay = self.root / "overlay"
        self.assertEqual((overlay / "etc").stat().st_mode & 0o777, 0o755)
        self.assertEqual((overlay / "etc/config").stat().st_mode & 0o777, 0o755)
        self.assertEqual((overlay / "etc/shadow").stat().st_mode & 0o777, 0o600)
        self.assertEqual((overlay / "root").stat().st_mode & 0o777, 0o700)
        self.assertEqual(overlay.stat().st_mode & 0o777, 0o755)

    def test_opaque_files_conflict_when_both_changed(self):
        a = {"etc/config/network": network(), "root/custom": b"old"}
        b = {**a, "root/custom": b"live"}
        c = {**a, "root/custom": b"new"}
        with self.assertRaisesRegex(ValueError, "Migration conflicts"):
            self.migrate(a, b, c)

    def test_user_added_files_and_generated_host_keys(self):
        a = {"etc/config/network": network()}
        b = {**a, "root/custom": b"live", "etc/dropbear/dropbear_ed25519_host_key": b"secret"}
        self.migrate(a, b, a)
        self.assertEqual((self.root / "overlay/root/custom").read_bytes(), b"live")
        self.assertFalse((self.root / "overlay/etc/dropbear").exists())

    def test_cli_contract_writes_delta_and_private_report(self):
        self.migrate({"etc/config/network": network()}, {"etc/config/network": network("198.51.100.1")},
                     {"etc/config/network": network()})
        destination = self.root / "cli-overlay"
        result = subprocess.run([sys.executable, str(pipeline.ROOT / "scripts/prepare-config.py"),
                                 str(self.root / "backup.tar.gz"), str(self.board), str(destination),
                                 "--old-defaults", str(self.root / "old.json"),
                                 "--new-defaults", str(self.root / "new.json"),
                                 "--new-image-metadata", str(self.root / "image.json"),
                                 "--report", str(self.root / "cli-report.json")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"198.51.100.1", (destination / "etc/config/network").read_bytes())
        self.assertEqual(os.stat(self.root / "cli-report.json").st_mode & 0o777, 0o600)

    def test_preview_shows_user_and_proposed_changes_without_overlay(self):
        old = {"etc/config/network": network(extra=" option metric '0'\n")}
        live = {"etc/config/network": network("198.51.100.1", " option metric '0'\n")}
        new = {"etc/config/network": network(extra=" option metric '10'\n")}
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            report = self.migrate(old, live, new, preview=True)
        diff = (self.root / "preview.diff").read_text()
        self.assertEqual(diff, stdout.getvalue())
        self.assertIn("--- original-defaults/etc/config/network", diff)
        self.assertIn("+++ router-current/etc/config/network", diff)
        self.assertIn("--- new-defaults/etc/config/network", diff)
        self.assertIn("+++ proposed-image/etc/config/network", diff)
        self.assertIn("-\toption ipaddr 192.0.2.1", diff)
        self.assertIn("+\toption ipaddr 198.51.100.1", diff)
        self.assertNotIn("+\toption metric", diff)
        self.assertNotIn("-\toption metric", diff)
        self.assertFalse((self.root / "overlay").exists())
        self.assertEqual(report["status"], "ready")
        self.assertEqual(os.stat(self.root / "preview.diff").st_mode & 0o777, 0o600)

    def test_simple_ip_ipv6_and_one_firewall_rule_diff(self):
        firewall = b"config defaults\n option input 'REJECT'\n"
        rule = b"config rule\n option name 'Allow-Ping'\n option proto 'icmp'\n option target 'ACCEPT'\n"
        old = {"etc/config/network": network(extra=" option ip6assign '60'\n"), "etc/config/firewall": firewall}
        live = {"etc/config/network": network("198.51.100.1", " option ip6assign '0'\n"), "etc/config/firewall": firewall + rule}
        new = {"etc/config/network": network(extra=" option ip6assign '60'\n option metric '10'\n"),
               "etc/config/firewall": firewall + b" option flow_offloading '1'\n"}
        with contextlib.redirect_stdout(io.StringIO()):
            self.migrate(old, live, new, preview=True)
        diff = (self.root / "preview.diff").read_text()
        self.assertIn("+\toption ipaddr 198.51.100.1", diff)
        self.assertIn("+\toption ip6assign 0", diff)
        self.assertEqual(diff.count("+config rule"), 2)  # One rule, in each comparison.
        self.assertNotIn("+\toption metric", diff)
        self.assertNotIn("-\toption flow_offloading", diff)
        self.assertFalse((self.root / "overlay").exists())

    def test_conflict_preview_is_saved_and_nonzero_without_overlay(self):
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "Migration conflicts"):
                self.migrate({"etc/config/network": network()}, {"etc/config/network": network("198.51.100.1")},
                             {"etc/config/network": network("203.0.113.1")}, preview=True)
        diff = (self.root / "preview.diff").read_text()
        self.assertIn("CONFLICT etc/config/network", diff)
        self.assertIn("192.0.2.1", diff)
        self.assertIn("198.51.100.1", diff)
        self.assertIn("203.0.113.1", diff)
        self.assertNotIn("+++ proposed-image/", diff)
        self.assertFalse((self.root / "overlay").exists())
        self.assertEqual(json.loads((self.root / "report.json").read_text())["status"], "conflicts")

    def test_preview_skips_generated_keys_and_summarizes_binary_files(self):
        base = {"etc/config/network": network(), "root/binary": b"old\0data"}
        live = {**base, "root/binary": b"new\0data", "etc/dropbear/dropbear_ed25519_host_key": b"exclude-this-key"}
        with contextlib.redirect_stdout(io.StringIO()):
            self.migrate(base, live, base, preview=True)
        diff = (self.root / "preview.diff").read_text()
        self.assertIn("Binary content changed: root/binary", diff)
        self.assertNotIn("exclude-this-key", diff)
        self.assertNotIn("old\0data", diff)
        self.assertFalse((self.root / "overlay").exists())

    def test_preview_cli_does_not_touch_an_existing_overlay(self):
        self.migrate({"etc/config/network": network()}, {"etc/config/network": network("198.51.100.1")},
                     {"etc/config/network": network()})
        existing = (self.root / "overlay/etc/config/network").read_bytes()
        result = subprocess.run([sys.executable, str(pipeline.ROOT / "scripts/prepare-config.py"),
                                 str(self.root / "backup.tar.gz"), str(self.board), str(self.root / "overlay"),
                                 "--old-defaults", str(self.root / "old.json"),
                                 "--new-defaults", str(self.root / "new.json"),
                                 "--new-image-metadata", str(self.root / "image.json"),
                                 "--report", str(self.root / "cli-report.json"), "--preview",
                                 "--diff-file", str(self.root / "cli.diff")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("+++ proposed-image", result.stdout)
        self.assertEqual((self.root / "cli.diff").read_text(), result.stdout)
        self.assertEqual((self.root / "overlay/etc/config/network").read_bytes(), existing)

    def test_defaults_parent_file_cannot_be_used_as_directory(self):
        old = {"etc/config/network": network(), "root/parent": b"file"}
        live = {"etc/config/network": network(), "root/parent/child": b"custom"}
        with self.assertRaisesRegex(ValueError, "Migration conflicts"):
            self.migrate(old, live, old)
        self.assertFalse((self.root / "overlay").exists())

    def test_option_and_section_deletions_preserve_new_additions(self):
        old = b"config interface lan\n option a '1'\n option b '2'\nconfig interface gone\n option x '1'\n"
        live = b"config interface lan\n option a '1'\n"
        new = old + b"config interface fresh\n option z '3'\n"
        result, _ = merge_uci(old, live, new)
        sections = parse_uci(result)
        self.assertEqual([s.name for s in sections], ["lan", "fresh"])
        self.assertEqual(sections[0].options, {"a": "1"})

    def test_list_add_remove_preserves_new_default_additions(self):
        def config(values):
            return ("config interface lan\n" + "".join(" list dns '" + v + "'\n" for v in values)).encode()
        result, _ = merge_uci(config(["a", "b"]), config(["b", "c"]), config(["a", "b", "d"]))
        self.assertEqual(parse_uci(result)[0].options["dns"], ["b", "d", "c"])
        with self.assertRaises(Conflict):
            merge_uci(config(["a", "b"]), config(["b", "a"]), config(["a", "b", "d"]))

    def test_ambiguous_anonymous_sections_are_not_matched_by_position(self):
        old = b"config rule\n option port '1'\nconfig rule\n option port '2'\n"
        with self.assertRaisesRegex(Conflict, "ambiguous"):
            merge_uci(old, old.replace(b"'1'", b"'3'"), old)
        new = old.replace(b"'1'", b"'10'")
        self.assertEqual(merge_uci(old, old, new)[0], new)

    def test_password_field_preserves_new_accounts_and_other_fields(self):
        old = b"root:*:0:0:99999:7:::\n"
        live = b"root:secret-hash:0:0:99999:7:::\n"
        new = b"root:*:1:0:99999:7:::\nnewdaemon:!:0:0:99999:7:::\n"
        result, changes = merge_accounts(old, live, new, 9)
        self.assertIn(b"root:secret-hash:1:", result)
        self.assertIn(b"newdaemon:!:", result)
        self.assertNotIn("secret-hash", json.dumps(changes))

    def test_account_uid_collision_is_rejected(self):
        old = b"root:x:0:0:root:/root:/bin/ash\n"
        with self.assertRaisesRegex(Conflict, "UID-collision"):
            merge_accounts(old, old + b"custom:x:100:100::/:/bin/false\n",
                           old + b"daemon:x:100:100::/:/bin/false\n", 7)

    def test_snapshot_rejects_unsafe_paths_and_truncated_gzip(self):
        with self.assertRaises(ValueError):
            snapshot(BOARD, archive({"../etc/config/network": network()}), "rom")
        with self.assertRaises(EOFError):
            snapshot(BOARD, archive({"etc/config/network": network()})[:-2], "rom")


if __name__ == "__main__":
    unittest.main()
