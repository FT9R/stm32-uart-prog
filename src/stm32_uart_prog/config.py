"""Validation/parsing of settings submitted from the web UI (replaces arg_parser.py)."""

import os
import re

from . import devices


def parse_numbers(value, name: str) -> list[int]:
    """'1-10 12 25' -> sorted unique ints. Commas allowed."""
    text = re.sub(r"\s*-\s*", "-", str(value or "").replace(",", " ")).lower()
    out: set[int] = set()
    try:
        for entry in text.split():
            if "-" in entry:
                a, b = entry.split("-")
                a, b = int(a), int(b)
                if a < 0 or a > b:
                    raise ValueError
                out.update(range(a, b + 1))
            else:
                v = int(entry)
                if v < 0:
                    raise ValueError
                out.add(v)
    except ValueError:
        raise ValueError(f"{name}: invalid list '{value}' (expected e.g. '1-10 12 25')") from None
    return sorted(out)


def parse_range(value, name: str = "CRC range", min_span: int = 4) -> dict:
    """Parse 'start-end', 'start-*', '*-end', '*', bare 'end' or empty."""
    raw = str(value or "").strip()
    if raw in ("", "-", "*"):
        return {"start": None, "end": None}
    parts = re.split(r"[-:,]", raw)
    try:
        if len(parts) == 1:
            return {"start": None, "end": int(parts[0].strip(), 0)}
        if len(parts) != 2:
            raise ValueError
        start = None if parts[0].strip() in ("", "*") else int(parts[0].strip(), 0)
        end = None if parts[1].strip() in ("", "*") else int(parts[1].strip(), 0)
    except ValueError:
        raise ValueError(f"{name}: invalid '{value}' (expected 'start-end', 'start-*', '*-end', '*' or bare 'end')") from None
    if start is not None and end is not None and end - start < min_span:
        raise ValueError(f"{name}: spans {end - start} byte(s), need at least {min_span}")
    return {"start": start, "end": end}


def _int(value, name: str, lo: int | None = None, default: int | None = None) -> int:
    if value in (None, ""):
        if default is None:
            raise ValueError(f"{name}: required")
        return default
    try:
        v = int(str(value).strip(), 0)
    except ValueError:
        raise ValueError(f"{name}: '{value}' is not an integer") from None
    if lo is not None and v < lo:
        raise ValueError(f"{name}: must be >= {lo}")
    return v


def device_sel(d: dict) -> dict:
    """UI value: '' / 'auto' -> detect from PID, 'custom', or a PID like '0x413'."""
    v = str(d.get("device") or "auto").strip().lower()
    if v in ("", "auto"):
        return {"kind": "auto"}
    if v == "custom":
        base = _int(d.get("dev_base"), "Device base address", 0, 0x08000000)
        layout = str(d.get("dev_layout") or "")
        devices.parse_layout(layout)  # validate
        return {"kind": "custom", "base": base, "layout": layout}
    try:
        pid = int(v, 0)
    except ValueError:
        raise ValueError(f"Device: unknown selection '{v}'") from None
    if devices.lookup(pid) is None:
        raise ValueError(f"Device: PID 0x{pid:04X} not in database")
    return {"kind": "pid", "pid": pid}


def resolve_device(sel: dict):
    """Device for a selection, or None for auto-detect."""
    if sel["kind"] == "pid":
        return devices.lookup(sel["pid"])
    if sel["kind"] == "custom":
        return devices.custom(sel["base"], sel["layout"])
    return None


def resolve_file(d: dict, uploads: str) -> str:
    name = os.path.basename(str(d.get("file") or ""))
    path = os.path.join(uploads, name)
    if not name or not os.path.isfile(path):
        raise ValueError("Firmware: select or upload a .hex file")
    return path


def stat_cfg(d: dict, uploads: str) -> dict:
    return {
        "path": resolve_file(d, uploads),
        "flash_size": _int(d.get("flash_size"), "Flash size", 0, 0),
        "device": device_sel(d),
        "crc_range": parse_range(d.get("crc_range")),
    }


def prog_cfg(d: dict, uploads: str) -> dict:
    cfg = stat_cfg(d, uploads)
    operation = str(d.get("operation") or "program").strip().lower()
    if operation not in ("program", "check", "dump"):
        raise ValueError(f"Operation: unknown selection '{operation}'")
    mismatch_limit = _int(d.get("mismatch_limit"), "Mismatch limit", 0, 10) if operation == "check" else 10
    dump_range = parse_range(d.get("dump_range"), "Dump range", min_span=1) if operation == "dump" else {"start": None, "end": None}
    if operation == "dump":
        if dump_range["start"] is not None and not 0 <= dump_range["start"] <= 0xFFFFFFFF:
            raise ValueError("Dump range: start address must fit in 32-bit memory")
        if dump_range["end"] is not None and not 0 < dump_range["end"] <= 0x100000000:
            raise ValueError("Dump range: end address must fit in 32-bit memory")
    try:
        tune = float(d.get("tune_threshold", 0.8))
    except (TypeError, ValueError):
        raise ValueError("Tune threshold: not a number") from None
    if not 0.0 <= tune <= 1.0:
        raise ValueError("Tune threshold: must be between 0.0 and 1.0")
    targets = parse_numbers(d.get("targets"), "Targets")
    id_check = None
    id_address = str(d.get("id_address") or "").strip()
    if id_address:
        if not re.fullmatch(r"(?:0[xX][0-9a-fA-F]+|\d+)", id_address):
            raise ValueError(f"Target ID address: invalid '{id_address}' (expected decimal or hex)")
        address = int(id_address, 16 if id_address.lower().startswith("0x") else 10)
        width = _int(d.get("id_width"), "Target ID width", 1, 16)
        if width not in (8, 16, 32):
            raise ValueError("Target ID width: choose 8, 16, or 32 bits")
        if address + width // 8 > 0x100000000:
            raise ValueError("Target ID address range: must fit in 32-bit memory")
        byteorder = str(d.get("id_endian") or "little").strip().lower()
        if byteorder not in ("little", "big"):
            raise ValueError("Target ID byte order: choose little or big endian")
        max_id = (1 << width) - 1
        if any(target > max_id for target in targets):
            raise ValueError(f"Target IDs must fit in the selected {width}-bit ID format")
        id_check = {"address": address, "width": width, "byteorder": byteorder}
    cfg.update(
        operation=operation,
        mismatch_limit=mismatch_limit,
        dump_range=dump_range,
        port=str(d.get("port") or "").strip(),
        targets=targets,
        erase=parse_numbers(d.get("erase"), "Pre-erase sectors") if operation == "program" else [],
        attempts_erase=_int(d.get("attempts_erase"), "Erase attempts", 1, 10),
        attempts=_int(d.get("attempts"), "Command attempts", 1, 10),
        target_attempts=_int(d.get("target_attempts"), "Target attempts", 1, 3),
        address=_int(d.get("address"), "Application address", 0, 0x08000000),
        baudrate=_int(d.get("baudrate"), "Baudrate", 1, 57600),
        tune_threshold=tune,
        id_check=id_check,
    )
    if not cfg["port"]:
        raise ValueError("Serial: select a port")
    if not cfg["targets"]:
        raise ValueError("Targets: specify at least one target ID")
    return cfg
