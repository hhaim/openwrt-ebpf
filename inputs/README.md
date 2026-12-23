# Private router inputs

Run `python3 scripts/openwrt.py backup` to collect the current router's backup,
board and hardware identity, and installed packages without changing router
settings. The merge generates old defaults from the release reported by the
router and new defaults from the clean local build. The generated inputs,
preview, and configured image may contain credentials. Keep them private.
