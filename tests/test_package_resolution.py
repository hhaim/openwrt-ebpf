import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("resolve_packages", ROOT / "scripts/resolve-packages.py")
resolver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resolver)


class PackageResolutionTests(unittest.TestCase):
    def test_installed_abi_names_follow_the_new_build_metadata(self):
        metadata = ("Package: libuci\nABI-Version: 20250120\n\n"
                    "Package: libuci2\n\nPackage: libubox\nABI-Version: 20250802\n\n"
                    "Package: jansson\nABI-Version: 4\n\nPackage: luci\n")
        requested, mappings = resolver.resolve("libuci20250120\nlibubox20240329\njansson4\nluci\n", metadata)
        self.assertEqual(requested, ["jansson", "libubox", "libuci", "luci"])
        self.assertEqual(len(mappings), 3)
        self.assertEqual(mappings[0], {"installed": "libuci20250120", "requested": "libuci"})

    def test_unknown_packages_remain_requested_and_non_abi_names_are_not_guessed(self):
        metadata = "Package: libuci\nABI-Version: 20250120\n\nPackage: tool\n"
        requested, mappings = resolver.resolve("missing-app\ntool123\nlibuci\n", metadata)
        self.assertEqual(requested, ["libuci", "missing-app", "tool123"])
        self.assertEqual(mappings, [])

    def test_ambiguous_mapping_empty_or_invalid_inventory_stops(self):
        metadata = "Package: libfoo\nABI-Version: 12\n\nPackage: libfoo1\nABI-Version: 2\n"
        for inventory in ("libfoo12\n", "# empty\n", "package with spaces\n"):
            with self.subTest(inventory=inventory), self.assertRaises(ValueError):
                resolver.resolve(inventory, metadata)


if __name__ == "__main__":
    unittest.main()
