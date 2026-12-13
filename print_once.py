"""Submit a verified AMS plate via the same LAN workflow as the Windows MCP server."""
from __future__ import annotations

import argparse
import hashlib
import json
import msvcrt
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from zipfile import BadZipFile

import cloud_print


def check_slot(status, slot, job):
    if status.get("dev_mode") is not True:
        raise ValueError("Enable LAN Only and Developer Mode on the printer.")
    if status.get("state") not in {"IDLE", "FINISH"}:
        raise ValueError("The printer is busy or its state is unknown.")
    if status.get("sdcard") is not True:
        raise ValueError("bambu CLI v0.3.0 requires removable storage reported as sdcard=true. "
                         "Use Studio for internal storage.")
    trays = [t for t in status.get("ams") or [] if t.get("slot") == slot]
    if len(trays) != 1 or not trays[0].get("loaded"):
        raise ValueError(f"Load the requested filament in {slot}.")
    tray = trays[0]
    if tray.get("type") != "PLA" or tray.get("filament_id") != job["material"]:
        raise ValueError(f"Filament preset mismatch in {slot}.")
    if (tray.get("color") or "").upper() != "#" + job["source"][:6] or tray.get("remain_pct") == 0:
        raise ValueError(f"Wrong color or empty spool in {slot}.")


def prepare(api, path, sha256, printer, ams_slot):
    p, job = cloud_print.describe(api, path, sha256)
    if not re.fullmatch("[A-D][1-4]", ams_slot):
        raise ValueError("Specify an AMS slot from A1 to D4.")
    device = api.selected(printer, p)
    if device.get("access_code_source") in {None, "", "none"}:
        raise ValueError("LAN access code required. Use bambu auth set for this printer.")
    response = api.cli("status", "--printer", printer)
    if response["exit_code"] or not response.get("status"):
        raise ValueError("Could not read this LAN printer. Check its address, mode and pairing.")
    check_slot(response["status"], ams_slot, job)
    return p, hashlib.sha256(device["serial"].encode()).hexdigest()


def start(api, path, sha256, printer, ams_slot, plate_clear, request_id):
    if plate_clear is not True or not re.fullmatch("[A-Za-z0-9_-]{8,80}", request_id):
        raise ValueError("Confirm the clear plate and provide a unique request ID of 8 to 80 characters.")
    key = hashlib.sha256(("lan:" + request_id).encode()).hexdigest()[:32]
    folder = api.JOBS / key
    values = dict(path=str(api.local_file(path, ".gcode.3mf")), sha256=sha256, printer=printer,
                  ams_slot=ams_slot, plate_clear=True, request_id=request_id)
    if folder.exists():
        return existing(api, folder, values)
    _, serial_hash = prepare(api, values["path"], sha256, printer, ams_slot)
    api.JOBS.mkdir(parents=True, exist_ok=True)
    # Atomically publish both files so concurrent retries always see a complete job.
    with tempfile.TemporaryDirectory(dir=api.JOBS) as tmp:
        staged = Path(tmp) / key
        staged.mkdir()
        api.save(staged / "input.json", dict(values, serial_hash=serial_hash))
        api.save(staged / "state.json", dict(state="queued", action="lan_once", job_id=key))
        try:
            staged.rename(folder)
        except FileExistsError:
            return existing(api, folder, values)
    try:
        api.run_worker(folder, "lan_once")
    except OSError as exc:
        api.save(folder / "state.json", dict(state="failed", action="lan_once", job_id=key, error=str(exc)))
        raise
    return api.data(folder / "state.json")


def existing(api, folder, values):
    previous = api.data(folder / "input.json")
    if any(previous.get(k) != v for k, v in values.items()):
        raise ValueError("This request ID belongs to a different job.")
    return api.data(folder / "state.json")


def dispatch(api, folder, values):
    printer = values["printer"]
    slot = values["ams_slot"]
    if values.get("plate_clear") is not True:
        raise ValueError("A clear plate is required.")
    key = hashlib.sha256(printer.encode()).hexdigest()
    with (api.JOBS / f"printer-{key}.lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        p, serial_hash = prepare(api, values["path"], values["sha256"], printer, slot)
        if serial_hash != values["serial_hash"]:
            raise ValueError("The registered device changed.")
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / p.name
            shutil.copyfile(p, snapshot)
            if api.digest(snapshot) != values["sha256"]:
                raise ValueError("The print file changed during staging.")
            args = ["--printer", printer, "--slot", slot, "--strict"]
            with (folder / "submitted").open("x"):
                api.save(folder / "state.json", dict(state="submitting", action="lan_once", job_id=folder.name))
            try:
                result = api.send_lan(snapshot, args)
            except (OSError, subprocess.SubprocessError) as exc:
                return dict(state="check_printer", error=str(exc))
    details = result["details"]
    state = result["state"]
    if state == "started":
        if details.get("sent") is not True or details.get("dry_run") is not False:
            state = "check_printer"
        elif details.get("state") == "PREPARE":
            state = "accepted"
        elif details.get("state") != "RUNNING":
            state = "check_printer"
    return dict(state=state, printer=printer, ams_slot=slot, sha256=values["sha256"],
                filename=p.name, printer_state=details.get("state"),
                failed_checks=(details.get("preflight") or {}).get("failed") or [],
                exit_code=details.get("exit_code"))


def pair_if_needed(api, args):
    """Interactive CLI only. The LAN credential goes straight to bambu auth set."""
    path, _ = cloud_print.describe(api, args.path, args.sha256)
    device = api.selected(args.printer, path)
    if device.get("access_code_source") not in {None, "", "none"}:
        return
    try:
        with socket.create_connection((device["host"], 8883), timeout=5):
            pass
    except OSError:
        raise ValueError("LAN printer unreachable. Check LAN Only, the printer address and network connectivity.") from None
    if not sys.stdin.isatty():
        raise ValueError("Run bambu auth set in a terminal to pair this LAN printer.")
    subprocess.run([api.BAMBU, "auth", "set", args.printer, "--config", str(api.CONFIG), "--quiet"], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", help="One sliced .gcode.3mf inside BAMBU_MCP_FILES")
    parser.add_argument("--printer", required=True, help="Registered LAN printer name")
    parser.add_argument("--slot", required=True, help="AMS slot, e.g. A2")
    parser.add_argument("--sha256", required=True, help="Approved file digest")
    parser.add_argument("--request-id", required=True, help="Keep the same ID on retries")
    parser.add_argument("--pair-if-needed", action="store_true",
                        help="Let bambu auth set prompt for a missing LAN code in an interactive terminal")
    parser.add_argument("--confirm-clear-plate", action="store_true", help="Authorize this print on a clear plate")
    args = parser.parse_args()
    import server

    if args.pair_if_needed:
        pair_if_needed(server, args)
    if not args.confirm_clear_plate:
        path, _ = prepare(server, args.path, args.sha256, args.printer, args.slot)
        result = server.preflight(str(path), args.printer, args.slot)
        print(json.dumps(result.get("preflight", {"exit_code": result["exit_code"]})))
        return result["exit_code"]
    job = start(server, args.path, args.sha256, args.printer, args.slot, True, args.request_id)
    deadline = time.monotonic() + 320
    while job["state"] in {"queued", "running", "submitting"} and time.monotonic() < deadline:
        time.sleep(1)
        job = server.data(server.find_job(job["job_id"]) / "state.json")
    print(json.dumps(job))
    return 0 if job["state"] in {"accepted", "started"} else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, BadZipFile, subprocess.SubprocessError) as error:
        sys.exit(str(error))
