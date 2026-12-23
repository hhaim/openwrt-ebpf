"""Load local project settings as literal KEY=value pairs."""

import os
from pathlib import Path
import re

PROJECT = Path(__file__).resolve().parent.parent
DEFAULT_REF = "v25.12.6"
DEFAULT_REPO = "https://github.com/openwrt/openwrt.git"
KEYS = set("""
BUILD_SERVER BUILD_SERVER_DIR OPENWRT_REF OPENWRT_REPO JOBS DOCKER_SUDO
BUILDER_DIR BUILDER_IMAGE SOURCE_DIR ROUTER_SSH ROUTER_RPC_URL ROUTER_RPC_USER
ROUTER_RPC_CA_CERT FLASH_IMAGE INPUT_DIR VALIDATE_ONLY
""".split())


class Settings:
    def __init__(self, project=PROJECT):
        self.project = project
        self.values = {}
        file = project / ".env"
        if file.is_file():
            for number, line in enumerate(file.read_text().splitlines(), 1):
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                key, separator, value = line.partition("=")
                if not separator or key not in KEYS or key in self.values:
                    raise ValueError(f"{file.name}:{number}: expected a unique supported KEY=value.")
                self.values[key] = value.strip()
        self.values.update({key: os.environ[key] for key in KEYS if key in os.environ})

    def get(self, name, default=""):
        return self.values.get(name, "") or default

    def path(self, name, default=""):
        value = self.get(name, default)
        if not value:
            raise ValueError(f"Set {name} in .env or supply the corresponding CLI argument.")
        return (self.project / Path(value).expanduser()).resolve()

    def flag(self, name):
        value = self.get(name, "0")
        if value not in {"0", "1"}:
            raise ValueError(f"{name} must be 0 or 1.")
        return value

    def jobs(self, default):
        jobs = self.get("JOBS", str(default))
        if not re.fullmatch(r"[1-9][0-9]*", jobs):
            raise ValueError("JOBS must be a positive integer.")
        return jobs


def ssh_target(value):
    if not re.fullmatch(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise ValueError("Supply an SSH hostname, IPv4 address, or alias, optionally prefixed with user@.")
    return value
