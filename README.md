# OpenWrt eBPF for NanoPi R5S

Build current stable OpenWrt on a Linux server with eBPF, BTF, bpftool, XDP
utilities, and LuCI. The migration compares the live router backup with defaults
from its exact old firmware, then applies the local changes to a clean image of
the new version. This keeps the new defaults where the router was unmodified and
stops on conflicts. The original clean image stays available.

The Python commands load machine-specific settings from an ignored .env file.
Linux is required for build, export, defaults, merge, and SD-card writes.
The Python scripts use the standard library. The default build backend needs
Docker on Debian/Ubuntu Linux and runs the compiler as a regular user.

## Run

Copy `.env.example` to `.env` and fill in the values for your machine. Set
`BUILD_SERVER` to your SSH alias or `user@host` and `BUILD_SERVER_DIR` to the
checkout path on Linux. From macOS, `python3 scripts/openwrt.py sync` copies
the shareable files there. Set up the Linux copy of .env separately. Establish
the SSH host keys through your normal SSH setup before the first sync or backup.

On the Linux host, with Python 3.9 or newer:

```sh
python3 scripts/openwrt.py check
python3 scripts/openwrt.py build
python3 scripts/openwrt.py backup
python3 scripts/openwrt.py merge --diff
python3 scripts/openwrt.py merge
```

Use `check --install` to install missing build tools explicitly. `backup --rpc`
uses HTTPS and prompts for the router password. `build --validate-only` checks
Kconfig and package availability without compiling. `export` uses an existing
build cache. `check`, `build`, `export`, `defaults`, and `merge` accept
`--native` for the native Linux toolchain.

The default release is pinned in `scripts/settings.py`. Use `OPENWRT_REF` in
.env to change it. The build records the OpenWrt commit, feed revisions, selected
packages, kernel configuration, and checksums. For a custom old firmware, use
`merge --diff --image PATH --sha256 CHECKSUM` and pass the same pair to `merge`.

Clean images are in `output/clean/`, merged images in `output/configured/`, and
private diffs in `output/preview/`. The configured images and inputs contain
router credentials and network details. Keep them private. On Linux, use
`flash --image PATH --device DEVICE` with an exported .img and an explicitly
selected spare SD card. The flash command requires interactive erase confirmation
and reads the bytes back for verification.
