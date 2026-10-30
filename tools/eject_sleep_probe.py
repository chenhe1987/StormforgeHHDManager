"""Opt-in hardware experiment. Default is read-only inventory.

Requires an elevated Windows console for --execute. No standby fallback,
force dismount, subtree removal, automatic reset, or post-SLEEP disk probes.
"""
import argparse
import ctypes as C
from ctypes import wintypes as W
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.eject_sleep_protocol import run
from src.hal.win32_api import Win32API, SCSI_PASS_THROUGH_DIRECT


from src.hal.eject_backend import inventory, WindowsBackend


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--drive", required=True)
    p.add_argument("--expect-serial")
    p.add_argument("--execute", action="store_true")
    p.add_argument("--output", required=True)
    args = p.parse_args()
    output = Path(args.output).resolve()
    if output.drive.upper().rstrip(":") == args.drive.upper().rstrip(":"):
        p.error("Journal cannot be stored on the test disk")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as stream:
        def record(event, data):
            line = json.dumps({"at": dt.datetime.now().astimezone().isoformat(),
                               "event": event, **data}, ensure_ascii=False)
            stream.write(line + "\n")
            stream.flush()
            os.fsync(stream.fileno())
            print(line, flush=True)
        try:
            snap = inventory(args.drive)
            record("inventory", snap)
            if not args.execute:
                return 0
            if not args.expect_serial:
                raise ValueError("--execute requires --expect-serial")
            b = WindowsBackend(snap, args.expect_serial, record)
            result = run(b)
            return 0 if result.ejected else 2
        except Exception as exc:
            record("fatal", {"error": str(exc)})
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
