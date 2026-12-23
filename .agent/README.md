# Project context

Build OpenWrt on Linux for NanoPi R5S with eBPF and BTF, then migrate an
existing router by comparing its backup against the exact old and new firmware
defaults. Preserve the clean image, conflict checks, and source commit pin
when building the configured image.

Keep .env, backups, inventories, device identity, previews, build logs, and
generated images local. Use synthetic values in tests and examples. Flash only
an explicitly selected disk after interactive confirmation.
