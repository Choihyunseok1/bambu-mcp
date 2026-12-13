"""Cloud printing with the installed, signed Bambu Studio networking plugin.

No session tokens, LAN credentials or raw network responses leave the plugin
process. Run build_cloud.py from a VS x64 developer shell to rebuild it.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import msvcrt
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from xml.etree import ElementTree as ET
from zipfile import ZipFile, ZIP_DEFLATED

BRIDGE = Path(__file__).with_name("bambu_cloud.exe")
CONFIG = Path(os.environ["APPDATA"]) / "BambuStudio"
PLUGIN = CONFIG / "plugins/bambu_networking.dll"
# Signed Shanghai Lunkuo build bundled with Studio 02.07.01.62.
PLUGIN_HASH = "87ae4bd4ad142aebef7adfc1087d1f7e145a07f0e113577011b915797fdc0098"


def signing_blocked(api):
    marker = api.STATE / "cloud_signature_rejected.json"
    return marker.is_file() and BRIDGE.is_file() and PLUGIN.is_file() and api.data(marker) == {
        "helper": api.digest(BRIDGE), "plugin": api.digest(PLUGIN)}


def job_status(api, job_id):
    record = api.data(api.find_job(job_id) / "state.json")
    if record.get("action") == "cloud_print" and record.get("send_result") == -26:
        record.update(state="official_app_required", print_started=False,
                      error="Bambu requires a signed print client (-26). Use open_cloud_print.")
    return record


def native(api, op, **kwargs):
    if not BRIDGE.is_file() or not PLUGIN.is_file():
        raise ValueError("Install the Studio networking plugin and build the cloud helper.")
    if api.digest(PLUGIN) != PLUGIN_HASH:
        raise ValueError("Bambu networking plugin changed. Check the matching Studio API before printing.")
    settings, _ = json.JSONDecoder().raw_decode((CONFIG / "BambuStudio.conf").read_text(encoding="utf-8-sig").lstrip())
    region = settings.get("app", {}).get("region")
    country = {"China": "CN", "CHN": "CN", "USA": "US", "North America": "US", "Europe": "US"}.get(region, "Others")
    request = dict(op=op, config=str(CONFIG), studio=str(api.STUDIO.parent), country=country, **kwargs)
    proc = subprocess.run([str(BRIDGE)], input=json.dumps(request).encode(), capture_output=True,
                          timeout=210 if op == "submit" else 48, creationflags=subprocess.CREATE_NO_WINDOW)
    results = [s[11:] for s in proc.stdout.splitlines() if s.startswith(b"MCP_RESULT ")]
    if not results:
        raise ValueError(f"Plugin did not return a status (exit {proc.returncode}).")
    result = json.loads(results[-1])
    if "error" in result:
        raise ValueError(result["error"])
    if op != "list" and not result.get("live", {}).get("gcode_state"):
        raise ValueError("No fresh full status from this printer.")
    for unit in result.get("live", {}).get("ams", {}).get("units", []):
        for t in unit.get("trays", []):
            if str(unit["id"]) in {"0", "1", "2", "3"} and str(t["id"]) in {"0", "1", "2", "3"}:
                t["slot"] = chr(65 + int(unit["id"])) + str(int(t["id"]) + 1)
    if op == "submit":
        result["stages"] = [list(map(int, m.groups())) for m in
                            re.finditer(rb"(?m)^MCP_PROGRESS (-?\d+) (-?\d+)", proc.stdout)]
    return result


def register_lan(api, printer, name):
    """Save one bound printer locally, keeping its identifiers out of the tool response."""
    info = native(api, "pair", printer=printer)
    if info["model"] not in api.MODELS:
        raise ValueError("Select a P1S or P2S.")
    addresses = {str(ipaddress.IPv4Address(value.to_bytes(4, "little")))
                 for value in info.get("addresses", [])}
    if len(addresses) != 1:
        raise ValueError("No unique device address. Use lan_register_printer with the address from the printer.")
    address = addresses.pop()
    listing = api.cli("printer", "list")
    if listing["exit_code"] != 0:
        raise ValueError("Could not read the local printer configuration.")
    registered = None
    for device in listing.get("printers") or []:
        if device["name"] == name and device["serial"] != info["serial"]:
            raise ValueError("That local name already belongs to a different printer.")
        if device["name"] != name and device["serial"] == info["serial"]:
            raise ValueError("This printer is already registered as " + device["name"])
        if device["name"] == name:
            registered = device
    if not registered or registered["host"] != address or registered["model"] != info["model"]:
        result = api.printer_add(name, address, info["serial"], info["model"])
        if result["exit_code"] != 0:
            raise ValueError("The LAN CLI could not register the printer.")
        listing = api.cli("printer", "list")
        registered = next((d for d in listing.get("printers") or []
                           if d["name"] == name and d["serial"] == info["serial"]
                           and d["host"] == address and d["model"] == info["model"]), None)
        if listing["exit_code"] != 0 or not registered:
            raise ValueError("Could not verify the local printer registration.")
    return {"state": "registered", "name": name, "model": info["model"],
            "developer_mode": info["live"].get("developer_mode"),
            "credential_configured": registered.get("access_code_source") not in {None, "", "none"},
            "print_started": False}


def describe(api, path, sha256):
    p, model = api.cloud_package(path)
    if not re.fullmatch("[a-f0-9]{64}", sha256) or api.digest(p) != sha256:
        raise ValueError("The sliced plate does not match the prepared SHA-256.")
    with ZipFile(p) as z:
        if len(z.namelist()) != len(set(z.namelist())):
            raise ValueError("Duplicate package entries.")
        cfg = json.loads(z.read("Metadata/project_settings.config"))
        code = z.read("Metadata/plate_1.gcode")
        if hashlib.md5(code).hexdigest().upper() != z.read("Metadata/plate_1.gcode.md5").strip().decode().upper():
            raise ValueError("G-code integrity check failed.")
        plate = ET.fromstring(z.read("Metadata/slice_info.config")).findall("plate")
    if len(plate) != 1 or len(plate[0].findall("filament")) != 1:
        raise ValueError("A single plate with one PLA filament is required.")
    plate = plate[0]
    meta = {n.get("key"): n.get("value") for n in plate.findall("metadata")}
    fil = plate.find("filament")
    mat = fil.get("tray_info_idx", "")
    color = fil.get("color", "").upper()
    if (mat not in ("GFA00", "GFL99") or fil.get("type") != "PLA" or cfg["filament_ids"] != [mat]
            or not re.fullmatch("#[A-F0-9]{6}", color) or cfg["filament_colour"] != [color]
            or cfg["filament_type"] != ["PLA"] or cfg["nozzle_diameter"] != ["0.4"]
            or cfg["curr_bed_type"] != "Textured PEI Plate" or meta.get("outside") != "false"
            or meta.get("index") != "1" or meta.get("nozzle_diameters") != "0.4"):
        raise ValueError("Use one PLA Basic or Generic PLA, a 0.4 mm nozzle and Textured PEI.")
    header = code.partition(b"; CONFIG_BLOCK_END")[0].splitlines()
    for k, v in dict(printer_settings_id=cfg["printer_settings_id"], filament_ids=mat,
                     filament_type="PLA", nozzle_diameter="0.4", curr_bed_type=cfg["curr_bed_type"]).items():
        if f"; {k} = {v}".encode() not in header:
            raise ValueError(f"Slicer settings and G-code disagree on {k}.")
    objects = [n.get("name") for n in plate.findall("object") if n.get("skipped") == "false"]
    if not objects:
        raise ValueError("No printable objects.")
    return p, dict(model=model, material=mat, source=color[1:]+"FF", sha256=sha256,
                   grams=fil.get("used_g"), seconds=meta.get("prediction"), objects=objects,
                   warnings=[w.attrib for w in plate.findall("warning")])


def check(job, status, slot):
    if not re.fullmatch("[A-D][1-4]", slot):
        raise ValueError("Select an AMS slot A1 to D4.")
    live = status["live"]
    if status["model"] != job["model"] or str(live.get("nozzle_diameter")) != "0.4":
        raise ValueError("Printer model or nozzle mismatch.")
    if live.get("gcode_state") not in ("FINISH", "IDLE") or live.get("print_error") != 0 or str(live.get("mc_print_error_code", "0")) != "0":
        raise ValueError("Printer busy or reporting a print error.")
    if not isinstance(live.get("hms"), list):
        raise ValueError("Missing printer health report.")
    if live["hms"]:
        # Studio's model-specific HMS catalog marks non-displayed entries with empty translations.
        series = status["series"]
        if not re.fullmatch("[A-Za-z0-9]{3}", series):
            raise ValueError("Unknown printer series.")
        table = json.loads((CONFIG / f"hms/hms_en_{series}.json").read_bytes())["data"]["device_hms"]["en"]
        hidden = {r["ecode"] for r in table if r.get("intro") == ""}
        for h in live["hms"]:
            key = f"{h['attr']:08X}{h['code']:08X}"
            if key not in hidden or (h["code"] >> 16) < 2:
                raise ValueError("Check printer HMS " + key)
    ams = live["ams"]
    tray = (ord(slot[0]) - 65) * 4 + int(slot[1]) - 1
    if live.get("ams_status") != 0 or int(ams["tray_reading_bits"], 16) or not int(ams["tray_exist_bits"], 16) & (1 << tray):
        raise ValueError("Selected AMS slot is empty or busy.")
    match = [t for u in ams["units"] for t in u.get("trays", []) if t.get("slot") == slot]
    if len(match) != 1 or match[0].get("tray_type") != "PLA" or match[0].get("tray_info_idx") != job["material"]:
        raise ValueError("AMS material does not match the sliced PLA preset.")
    t = match[0]
    if t.get("tray_color") != job["source"] or t.get("remain") == 0:
        raise ValueError("AMS color mismatch or empty spool.")
    return dict(tray=tray, target=t["tray_color"], series=status["series"], checked_hms=live["hms"])


def preflight(api, path, sha256, printer, ams_slot):
    _, job = describe(api, path, sha256)
    status = native(api, "status", printer=printer)
    check(job, status, ams_slot)
    return dict(state="ready", printer=printer, ams_slot=ams_slot, previous=status["live"].get("subtask_name"),
                signed_app_required=signing_blocked(api), developer_mode=status["live"].get("developer_mode"),
                print_started=False, **job)


def start(api, path, sha256, printer, ams_slot, plate_clear, request_id):
    if plate_clear is not True or not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", request_id):
        raise ValueError("Confirm the clear plate and supply a unique request ID (8-80 letters, digits, _ or -).")
    p, _ = describe(api, path, sha256)
    values = dict(path=str(p), sha256=sha256, printer=printer, ams_slot=ams_slot, plate_clear=True, request_id=request_id)
    key = hashlib.sha256(("cloud:" + request_id).encode()).hexdigest()[:32]
    folder = api.JOBS / key
    if not folder.exists() and signing_blocked(api):
        return dict(state="official_app_required", print_started=False, file=str(p),
                    error="This helper was already refused by Bambu (-26). Use open_cloud_print.")
    try:
        folder.mkdir(parents=True)
    except FileExistsError:
        if api.data(folder / "input.json") != values:
            raise ValueError("Request ID already used with other parameters.")
        return job_status(api, key)
    api.save(folder / "input.json", values)
    api.save(folder / "state.json", dict(state="queued", action="cloud_print", job_id=key))
    api.run_worker(folder, "cloud_print")
    return api.data(folder / "state.json")


def make_profile(path, dest):
    # Studio's secondary cloud archive carries the settings and preview without toolpaths or geometry.
    with ZipFile(path) as z, ZipFile(dest, "x", ZIP_DEFLATED) as result:
        for name in z.namelist():
            if name.startswith(("3D/Objects/", "3D/_rels/", "Metadata/_rels/")) or name.endswith((".gcode", ".gcode.md5")):
                continue
            data = z.read(name)
            if name == "3D/3dmodel.model":
                root = ET.fromstring(data)
                for tag in ("resources", "build"):
                    item = root.find("{*}" + tag)
                    if item is not None:
                        item.clear()
                root.attrib.pop("requiredextensions", None)
                ET.register_namespace("", "http://schemas.microsoft.com/3dmanufacturing/core/2015/02")
                data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            result.writestr(name, data)


def dispatch(api, folder, values):
    name = values["printer"]
    key = hashlib.sha256(name.encode()).hexdigest()
    with (api.JOBS / f"printer-{key}.lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        if values["plate_clear"] is not True:
            raise ValueError("Missing clear plate confirmation.")
        p, job = describe(api, values["path"], values["sha256"])
        with tempfile.TemporaryDirectory(prefix="BambuMCP_") as scratch:
            title = re.sub("[^a-zA-Z0-9_-]", "_", p.name[:-10])[:48] + "_" + folder.name[:6]
            snapshot = Path(scratch) / (title + ".gcode.3mf")
            profile = Path(scratch) / (title + ".config.3mf")
            shutil.copyfile(p, snapshot)
            if api.digest(snapshot) != job["sha256"]:
                raise ValueError("File changed during staging.")
            make_profile(snapshot, profile)
            status = native(api, "status", printer=name)
            checked = check(job, status, values["ams_slot"])
            entry = dict(action="cloud_print", job_id=folder.name, printer=name, title=title,
                         sha256=job["sha256"], ams_slot=values["ams_slot"])
            # A failed or timed-out submission can already be on the printer. Never auto-resend.
            with (folder / "submitted").open("x"):
                api.save(folder / "state.json", dict(**entry, state="submitting"))
            try:
                result = native(api, "submit", printer=name, path=str(snapshot), profile=str(profile),
                                title=title, model=job["model"], source=job["source"], material=job["material"],
                                plate_clear=True, **checked)
                live = result["live"]
                state = "check_printer"
                if result.get("send_result") == -26:
                    api.save(api.STATE / "cloud_signature_rejected.json",
                             {"helper": api.digest(BRIDGE), "plugin": api.digest(PLUGIN)})
                    state = "official_app_required"
                elif result.get("matched"):
                    state = {"RUNNING": "started", "PAUSE": "paused"}.get(live["gcode_state"], "accepted")
                return dict(**entry, state=state, send_result=result.get("send_result"), stages=result.get("stages"),
                            actual_task=live.get("subtask_name"), printer_state=live.get("gcode_state"),
                            remaining_minutes=live.get("mc_remaining_time"), print_error=live.get("print_error"))
            except (OSError, KeyError, ValueError, subprocess.SubprocessError) as exc:
                return dict(**entry, state="check_printer", error=str(exc))
