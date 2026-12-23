#!/usr/bin/env python3
"""Collect an OpenWrt backup through ubus JSON-RPC without changing settings."""
import argparse
import base64
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import ssl
import sys
from image_defaults import HARDWARE_COMMAND
from router_backup import PACKAGE_COMMAND, write_inputs
from settings import Settings
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

ANONYMOUS = "0" * 32


class Rpc:
    def __init__(self, url, context=None):
        self.url = url
        self.context = context
        self.session = ANONYMOUS
        self.request_id = 0

    def call(self, object_name, method, arguments):
        self.request_id += 1
        payload = {"jsonrpc": "2.0", "id": self.request_id, "method": "call",
                   "params": [self.session, object_name, method, arguments]}
        request = Request(self.url, json.dumps(payload).encode(),
                          {"Content-Type": "application/json"}, method="POST")
        with urlopen(request, timeout=60, context=self.context) as response:
            reply = json.load(response)
        result = reply.get("result")
        if reply.get("id") != self.request_id or not isinstance(result, list) or not result or result[0] != 0:
            raise ValueError(f"RPC denied or failed: {object_name}.{method}; check the account's RPC permissions.")
        return result[1] if len(result) > 1 else {}

    def execute(self, command):
        result = self.call("file", "exec", {"command": "/bin/sh", "params": ["-c", command]})
        if result.get("code") != 0:
            raise ValueError("Router backup or package-list command failed.")
        return result.get("stdout", "")


def collect(client, username, password, output):
    login = client.call("session", "login", {"username": username, "password": password, "timeout": 300})
    client.session = login["ubus_rpc_session"]
    try:
        board = client.call("system", "board", {})
        cid = client.execute(HARDWARE_COMMAND).strip()
        packages = client.execute(PACKAGE_COMMAND)
        if not packages.strip():
            raise ValueError("Router returned an empty installed-package list; collection stopped without replacing existing inputs.")
        # Backup mode only. Never use -k: it writes an installed-package list on the router.
        encoded = client.execute("sysupgrade -b - | base64").strip()
        backup = base64.b64decode("".join(encoded.split()), validate=True)
        write_inputs(output, board, cid, packages, backup,
                     ("Collected via ubus RPC at " + datetime.now(timezone.utc).isoformat() + "\n").encode())
    finally:
        try:
            client.call("session", "destroy", {"ubus_rpc_session": client.session})
        except (ValueError, OSError):
            pass  # The short-lived session also expires automatically.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", nargs="?", help="Exact ubus JSON-RPC URL, normally https://ROUTER/ubus")
    parser.add_argument("--username")
    parser.add_argument("--ca-cert", help="CA certificate for a private HTTPS endpoint")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        settings = Settings()
        endpoint = args.url or settings.get("ROUTER_RPC_URL")
        url = urlsplit(endpoint)
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
            parser.error("Supply an HTTPS ubus URL without credentials, query, or fragment.")
        ca_cert = args.ca_cert or (settings.path("ROUTER_RPC_CA_CERT") if settings.get("ROUTER_RPC_CA_CERT") else None)
        output = args.output or settings.path("INPUT_DIR", "inputs")
        username = args.username or settings.get("ROUTER_RPC_USER", "root")
    except (OSError, ValueError) as error:
        parser.error(str(error))
    os.umask(0o077)
    try:
        client = Rpc(endpoint, ssl.create_default_context(cafile=ca_cert))
        collect(client, username, getpass.getpass("Router password: "), output)
    except HTTPError as error:
        sys.exit(f"Router RPC returned HTTP {error.code}.")
    except URLError:
        sys.exit("Could not reach or verify the RPC endpoint.")
    except (ValueError, KeyError, OSError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
