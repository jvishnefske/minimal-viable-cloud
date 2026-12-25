#!/usr/bin/env python3
"""Terraform external data source: compiles Butane (YAML) -> Ignition (JSON) + sha256."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys


def main() -> int:
    query = json.load(sys.stdin)
    butane_yaml = query["butane_yaml"]

    res = subprocess.run(
        ["butane", "--pretty", "--strict"],
        input=butane_yaml,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        sys.stderr.write(f"butane compilation failed:\n{res.stderr}\n")
        return res.returncode

    ignition_json = res.stdout
    digest = hashlib.sha256(ignition_json.encode("utf-8")).hexdigest()
    json.dump({"ignition_json": ignition_json, "ignition_sha256": digest}, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
