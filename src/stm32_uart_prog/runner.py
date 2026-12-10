"""Programming session logic (former main.py) driven by Job/Reporter instead of CLI/tqdm."""

import re
import tempfile
import time
from datetime import timedelta
from pathlib import Path

from intelhex import IntelHexError

from . import config, devices
from .bootloader import STM32BL
from .context import post, pre
from .job import Job, Reporter
from .serial_port import SerialPort, serial


class Fatal(Exception):
    """Problem that makes continuing with other targets pointless."""


def format_duration(seconds: float):
    td = timedelta(seconds=seconds)
    ms = int(td.microseconds / 1000)
    d, rem = divmod(td.total_seconds(), 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{int(d)}d")
    if h or parts:
        parts.append(f"{int(h)}h")
    if m or parts:
        parts.append(f"{int(m)}min")
    if s or parts:
        parts.append(f"{int(s)}s")
    parts.append(f"{ms}ms")
    return "-".join(parts)


def retry(fn, *, attempts=20, delay=0.5, rep=None):
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:
            if i == attempts - 1:
                raise
            if rep:
                rep.write(f"Attempt {i+1} failed: {e}", "warn")
            else:
                print(f"Attempt {i+1} failed: {e}")
            time.sleep(delay)


def program_hex(bl: STM32BL, target_id: int, rep: Reporter, pre_erased: set[int] | None = None):
    """Program hex into target MCU with separate program/verify attempts and conditional sector erase"""
    warn_detected = False
    pre_erased = pre_erased or set()

    for sector_idx, sector in enumerate(bl.used_sectors, 1):
        rep.set_postfix(id=target_id, sector=sector, n=sector_idx, of=len(bl.used_sectors))
        start, size = bl.units[sector]
        chunks = size // bl.CHUNK

        for erase_attempt in range(bl.attempts_erase):
            time.sleep(0.1)
            bl.ser.reset_input()
            bl.ser.reset_output()
            if erase_attempt == 0 and sector in pre_erased:
                rep.sector(target_id, sector, "erased")
            else:
                rep.sector(target_id, sector, "erasing")
                if not bl.erase_sector(sector):
                    warn_detected = True
                    rep.write(f"Retry sector {sector}, erase attempt {erase_attempt + 1}/{bl.attempts_erase}", "warn")
                    continue

            all_ok = True
            credited = 0  # chunks credited to the total bar in THIS attempt
            for i in range(chunks):
                chunk_start = start + i * bl.CHUNK
                chunk = bl.get_chunk(chunk_start, bl.CHUNK)
                rep.sector(target_id, sector, "writing", i, chunks, force=False)
                if not chunk.strip(b"\xff"):
                    continue  # blank chunk: erased already, not part of the progress work

                for _ in range(bl.attempts_cmd):
                    t0 = time.perf_counter()
                    if bl.write_mem(chunk_start, chunk):
                        rep.wrote(len(chunk), time.perf_counter() - t0)
                        break
                    if not bl.probe_bootloader():
                        bl.ser.send_data(bl.ACTIVATE.to_bytes())
                        bl._read_ack()
                    time.sleep(0.1)
                else:
                    rep.write(f"Sector {sector}: write failed at 0x{chunk_start:08X}", "warn")
                    warn_detected = True
                    all_ok = False
                    break

                for _ in range(bl.attempts_cmd):
                    if bl.read_mem(chunk_start, len(chunk)) == chunk:
                        rep.update(1)
                        credited += 1
                        break
                    time.sleep(0.1)
                else:
                    rep.write(f"Sector {sector}: verify failed at 0x{chunk_start:08X}", "warn")
                    warn_detected = True
                    all_ok = False
                    break

            if all_ok:
                rep.sector(target_id, sector, "verified", chunks, chunks)
                rep.write(f"Sector {sector} (0x{start:08X}) verified", "ok")
                break
            rep.update(-credited)  # roll back progress of the failed attempt
            rep.sector(target_id, sector, "retry")
            rep.write(f"Retry sector {sector}, attempt {erase_attempt + 1}/{bl.attempts_erase}", "warn")
        else:
            rep.sector(target_id, sector, "failed")
            return "Fail"

    rep.stage(target_id, "Starting application")
    for _ in range(bl.attempts_cmd):
        if bl.start_application(bl.start_address):
            break
        time.sleep(0.5)
    else:
        return "Fail"

    return "Success" if not warn_detected else "Warning"


def check_target_id(bl: STM32BL, target_id: int, check: dict | None, rep: Reporter) -> None:
    if check is None:
        return
    width = check["width"]
    value = bl.read_value(check["address"], width // 8, check["byteorder"])
    if value is None:
        raise Fatal(f"target ID {target_id}: could not read ID at 0x{check['address']:08X}")
    rep.write(f"ID at 0x{check['address']:08X}: 0x{value:0{width // 4}X}")
    if value != target_id:
        raise Fatal(
            f"target ID mismatch at 0x{check['address']:08X}: " f"expected {target_id}, read {value} ({width}-bit {check['byteorder']}-endian)"
        )


def check_firmware(bl: STM32BL, target_id: int, rep: Reporter, mismatch_limit: int = 10) -> bool:
    """Compare every nonblank firmware chunk with flash without modifying it."""
    passed = True
    mismatches = 0
    for sector in bl.used_sectors:
        start, size = bl.units[sector]
        for offset in range(0, size, bl.CHUNK):
            address = start + offset
            expected = bl.get_chunk(address, bl.CHUNK)
            if not expected.strip(b"\xff"):
                continue
            rep.job.check()
            actual = bl.read_mem(address, len(expected))
            if len(actual) != len(expected):
                raise RuntimeError(f"could not read firmware at 0x{address:08X}")
            rep.update(1)
            if actual != expected:
                mismatch = next(i for i, (a, b) in enumerate(zip(actual, expected)) if a != b)
                rep.write(
                    f"Target ID {target_id}: firmware mismatch at 0x{address + mismatch:08X} "
                    f"(expected 0x{expected[mismatch]:02X}, read 0x{actual[mismatch]:02X})",
                    "error",
                )
                passed = False
                mismatches += 1
                if mismatch_limit and mismatches >= mismatch_limit:
                    rep.write(f"Target ID {target_id}: mismatch limit ({mismatch_limit}) reached; stopping this check", "warn")
                    return False
    if passed:
        rep.write(f"Target ID {target_id}: selected firmware verified", "ok")
    return passed


def dump_flash(
    bl: STM32BL,
    target_id: int,
    rep: Reporter,
    dump_dir: str,
    start: int | None = None,
    end: int | None = None,
) -> str:
    """Read the selected flash range and save it as an Intel HEX file."""
    flash_start = bl.units[0][0]
    flash_end = bl.units[-1][0] + bl.units[-1][1]
    start = flash_start if start is None else start
    end = flash_end if end is None else end
    if not flash_start <= start < end <= flash_end:
        raise ValueError(f"Dump range 0x{start:08X}-0x{end:08X} is outside flash 0x{flash_start:08X}-0x{flash_end:08X}")

    stem = Path(bl.info["file"]).stem
    stem = re.sub(r"[^A-Za-z0-9.-]", "_", stem).strip("._") or "firmware"
    name = f"{stem}-target-{target_id}-{time.time_ns()}.hex"
    directory = Path(dump_dir)
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / name
    temp_path: Path | None = None

    def write_record(output, address: int, record_type: int, data: bytes) -> None:
        record = bytes((len(data), (address >> 8) & 0xFF, address & 0xFF, record_type)) + data
        output.write(f":{record.hex().upper()}{(-sum(record)) & 0xFF:02X}\n")

    try:
        with tempfile.NamedTemporaryFile("w", encoding="ascii", newline="\n", dir=directory, delete=False) as output:
            temp_path = Path(output.name)
            upper_address = None
            for address in range(start, end, bl.CHUNK):
                rep.job.check()
                data = bl.read_mem(address, min(bl.CHUNK, end - address))
                expected_size = min(bl.CHUNK, end - address)
                if len(data) != expected_size:
                    raise RuntimeError(f"could not read flash at 0x{address:08X}")
                cursor = 0
                while cursor < len(data):
                    current_address = address + cursor
                    current_upper = current_address >> 16
                    if current_upper != upper_address:
                        write_record(output, 0, 0x04, current_upper.to_bytes(2, "big"))
                        upper_address = current_upper
                    low_address = current_address & 0xFFFF
                    length = min(16, len(data) - cursor, 0x10000 - low_address)
                    write_record(output, low_address, 0x00, data[cursor : cursor + length])
                    cursor += length
                rep.update(1)
            write_record(output, 0, 0x01, b"")
        temp_path.replace(destination)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    rep.job.emit("dump", name=name, url=f"/api/dump/{name}")
    return name


def run(job: Job, cfg: dict):
    rep = Reporter(job)
    operation = cfg.get("operation", "program")
    targets: list[int] = cfg["targets"]
    prog_status = {t: "Undefined" for t in targets}
    sp: SerialPort | None = None
    start_time = 0.0

    STM32BL.attempts_erase = cfg["attempts_erase"]
    STM32BL.attempts_cmd = cfg["attempts"]

    def ask(text: str, interrupted: str) -> bool:
        if job.ask(text):
            return True
        rep.write(interrupted, "warn")
        return False

    def set_status(tid: int, status: str):
        prog_status[tid] = status
        job.emit("target", id=tid, status=status)

    try:
        rep.write(f"Configuration: {cfg}")

        job.emit("targets", ids=targets)
        fixed = config.resolve_device(cfg["device"])  # None -> auto-detect from PID
        bl = STM32BL(cfg["path"], cfg["flash_size"], cfg["crc_range"], fixed)
        rep.write(f"Firmware: {cfg['path']} ({bl.data_len} bytes)")
        rep.write(f"CRC32: 0x{bl.crc32:08X}")
        if bl.dev:
            rep.write(f"Device: {bl.dev.name}, {len(bl.units)} erase units, used: {bl.used_sectors}")
        job.emit("info", info=bl.info)
        layout: dict[str, int | None] = {"pid": None}
        dump_bounds: tuple[int, int] | None = None
        if operation == "program" and bl.min_addr != cfg["address"]:
            if not ask(
                f"Non-default application start address detected: from hexfile - {hex(bl.min_addr)}, "
                f"from settings - {hex(cfg['address'])}.\nContinue?",
                "Check addresses match",
            ):
                raise InterruptedError
        bl.start_address = cfg["address"]

        if cfg["baudrate"] not in STM32BL.BAUDRATES:
            if not ask(f"Baudrate {cfg['baudrate']} does not fit into {STM32BL.BAUDRATES}\nContinue?", "Provide proper baudrate"):
                raise InterruptedError
        STM32BL.initial_baudrate = cfg["baudrate"]

        def port_cancelled() -> bool:
            return job.aborted

        def port_event(level: str, text: str) -> None:
            rep.write(text, "warn" if level == "warning" else level)

        SerialPort.on_event = staticmethod(port_event)
        sp = SerialPort(cfg["port"], STM32BL.initial_baudrate, serial.PARITY_EVEN, 0.1)
        sp.cancelled = port_cancelled
        start_time = time.time()
        rep.begin(0)

        def resolve_layout(pid_val: int):
            nonlocal dump_bounds
            """Once per run: PID -> device -> erase units, flash size, totals."""
            dev = fixed or devices.lookup(pid_val)
            if fixed and fixed.pid is not None and fixed.pid != pid_val:
                known = devices.lookup(pid_val)
                raise Fatal(
                    f"Selected device {fixed.name} (PID 0x{fixed.pid:04X}) but target reports PID 0x{pid_val:04X}"
                    + (f" ({known.name})" if known else "")
                )
            if dev is None:
                raise Fatal(f"Unknown product ID 0x{pid_val:04X}. Choose the 'Custom' device profile and enter flash base and sector layout.")
            size = cfg["flash_size"]
            if not size and dev.size_reg and dev.pid is not None:
                kb = bl.read_halfword(dev.size_reg)
                if kb and kb * 1024 <= dev.total:
                    size = kb * 1024
                    rep.write(f"Flash size register: {kb} KB")
            try:
                bl.set_device(dev, size)
            except (RuntimeError, ValueError) as e:
                raise Fatal(str(e)) from None
            if fixed is None:
                rep.write(f"Device: {dev.name}, {len(bl.units)} erase units, used: {bl.used_sectors}")
            if operation == "program":
                invalid = [s for s in cfg["erase"] if not (0 <= s < len(bl.units))]
                if invalid:
                    raise Fatal(f"Invalid unit(s) for pre-erase: {invalid} (valid: 0..{len(bl.units) - 1})")
            if operation == "dump":
                flash_start = bl.units[0][0]
                flash_end = bl.units[-1][0] + bl.units[-1][1]
                start = flash_start if cfg["dump_range"]["start"] is None else cfg["dump_range"]["start"]
                end = flash_end if cfg["dump_range"]["end"] is None else cfg["dump_range"]["end"]
                if not flash_start <= start < end <= flash_end:
                    raise Fatal(f"Dump range 0x{start:08X}-0x{end:08X} is outside flash 0x{flash_start:08X}-0x{flash_end:08X}")
                dump_bounds = (start, end)
            layout["pid"] = pid_val
            job.emit("info", info=bl.info)
            if operation == "dump":
                if dump_bounds is None:
                    raise Fatal("Dump range was not resolved")
                start, end = dump_bounds
                work = (end - start + bl.CHUNK - 1) // bl.CHUNK
            else:
                work = sum(
                    1
                    for s in bl.used_sectors
                    for off in range(0, bl.units[s][1], bl.CHUNK)
                    if bl.get_chunk(bl.units[s][0] + off, bl.CHUNK).strip(b"\xff")
                )
            rep.begin(work * len(targets))

        def program_target(target_id: int) -> str:
            """One full attempt for one target: enter bootloader, sync, identify, erase, write+verify, go."""
            sp.baudrate = STM32BL.initial_baudrate
            sp.parity = serial.PARITY_EVEN
            sp.timeout = 0.1
            sp.reset_input()

            # Probe first: the target may already be in bootloader mode
            rep.stage(target_id, "Probing bootloader")
            if bl.sync(sp, rep, target_id):
                rep.write("Bootloader already activated")
            else:
                rep.stage(target_id, "Entering bootloader")
                retry(lambda: pre(sp, target_id), rep=rep)
            rep.stage(target_id, "Syncing baudrate")
            if not bl.sync(sp, rep, target_id, success_threshold=cfg["tune_threshold"]):
                raise RuntimeError(f"target ID{target_id} - could not sync bootloader")
            rep.stage(target_id, "Tuning baudrate")
            bl.baud_tune(rep, 1000, cfg["tune_threshold"])

            rep.stage(target_id, "Reading product ID")
            pid = bl.get_pid()
            if not pid:
                raise RuntimeError("could not get product id")
            pid_val = int(pid, base=16)
            known = devices.lookup(pid_val)
            rep.write(f"Product ID {pid}" + (f" ({known.name})" if known else " (not in database)"))
            time.sleep(0.1)

            sup = bl.get_commands()
            required = bl.COMMAND_REQUIRED
            if operation != "program":
                required = {f"0x{STM32BL.COMMAND_SET[name]:02X}" for name in ("get", "get_id", "read_memory", "go")}
            if not required.issubset(sup):
                raise RuntimeError(f"required bootloader commands not supported: {required.difference(sup)}")
            if operation == "program":
                bl.select_erase(sup)
                rep.write(f"Erase command: {'extended 0x44' if bl.erase_ext else 'legacy 0x43'}")
            if layout["pid"] is None:
                resolve_layout(pid_val)
            elif layout["pid"] != pid_val:
                raise RuntimeError(f"target reports PID {pid}, expected 0x{layout['pid']:04X} (mixed devices are not supported in one run)")
            check_target_id(bl, target_id, cfg.get("id_check"), rep)
            time.sleep(0.1)

            if operation == "check":
                rep.stage(target_id, "Checking firmware")
                verified = check_firmware(bl, target_id, rep, cfg["mismatch_limit"])
                rep.stage(target_id, "Starting application")
                if not bl.start_application(bl.start_address):
                    return "Fail"
                return "Success" if verified else "Fail"
            if operation == "dump":
                rep.stage(target_id, "Dumping flash")
                if dump_bounds is None:
                    raise Fatal("Dump range was not resolved")
                name = dump_flash(bl, target_id, rep, cfg["dump_dir"], *dump_bounds)
                rep.write(f"Target ID {target_id}: flash range saved as {name}", "ok")
                rep.stage(target_id, "Starting application")
                if not bl.start_application(bl.start_address):
                    return "Fail"
                return "Success"

            if cfg["erase"]:
                rep.stage(target_id, "Pre-erasing sectors")
            pre_erased: set[int] = set()
            for sector in cfg["erase"]:
                job.check()
                rep.sector(target_id, sector, "erasing")
                for n in range(bl.attempts_erase):
                    if bl.erase_sector(sector):
                        rep.sector(target_id, sector, "erased")
                        pre_erased.add(sector)
                        break
                    rep.write(f"Retry sector {sector}, pre-erase attempt {n + 1}/{bl.attempts_erase}", "warn")
                else:
                    rep.sector(target_id, sector, "failed")
                    raise RuntimeError(f"sector {sector}: pre-erase failed after {bl.attempts_erase} attempts")

            rep.stage(target_id, "Programming")
            return program_hex(bl, target_id, rep, pre_erased)

        attempts = 1 if operation == "check" else cfg["target_attempts"]
        for target_id in targets:
            time.sleep(0.5)
            job.check()
            if (
                operation == "program"
                and bl.failed_once
                and not ask(
                    f"At least one target programming failed.\nContinue programming target ID {target_id}?",
                    "Programming aborted by user",
                )
            ):
                raise InterruptedError
            action = {"program": "Programming", "check": "Checking", "dump": "Dumping"}[operation]
            rep.write(f"{action} target ID {target_id}")
            set_status(target_id, "Running")

            base, status = rep.done, "Fail"
            for n in range(1, attempts + 1):
                try:
                    if n > 1:  # recover: roll progress back, bring the port up again, redo the whole target
                        rep.write(f"Target ID {target_id}: attempt {n}/{attempts}", "warn")
                        rep.update(base - rep.done)
                        time.sleep(1.0)
                        if not sp.is_open:
                            sp.reconnect()
                    status = program_target(target_id)
                except (InterruptedError, Fatal):
                    raise
                except Exception as e:
                    status = "Fail"
                    rep.write(f"Target ID {target_id}: {e}", "error")
                if status != "Fail":
                    break

            rep.stage(target_id, "Finalizing target")
            try:
                retry(lambda: post(sp, target_id), rep=rep)
            except Exception as e:
                rep.write(f"Could not finalize target ID {target_id}: {e}", "warn")
            bootloader_still_active = bl.sync(sp, rep, target_id)
            rep.stage(target_id, "")
            if bootloader_still_active:
                raise Fatal(
                    f"target ID {target_id} still responds in the ROM bootloader after finalization; "
                    "stopping to avoid programming the wrong target"
                )

            set_status(target_id, status)
            if status == "Success":
                rep.write(f"{action} completed successfully", "ok")
            elif status == "Warning":
                rep.write(f"{action} completed with warnings", "warn")
            else:
                if operation == "program":
                    bl.failed_once = True
                rep.write(f"{action} failed", "error")
            rep.flush()
    except InterruptedError:
        rep.write("Operation cancelled by user", "warn")
    except Fatal as fe:
        rep.write(str(fe), "error")
        for t, st in prog_status.items():
            if st == "Running":
                set_status(t, "Fail")
    except serial.SerialException as se:
        rep.write(f"Could not open serial port: {se}", "error")
    except IntelHexError as ihe:
        rep.write(f"Error while parsing hexfile: {ihe}", "error")
    except TimeoutError as te:
        rep.write(f"Operation timed out: {te}", "error")
    except Exception as e:
        rep.write(f"{type(e).__name__}: {e}", "error")
    finally:
        if sp is not None and getattr(sp, "is_open", False):
            try:
                sp.close()
            except Exception as e:
                rep.write(f"Failed to close serial port: {e}", "warn")
        for t, st in prog_status.items():
            if st == "Running":
                prog_status[t] = "Aborted"
        duration = format_duration(time.time() - start_time) if start_time else None
        if start_time:
            rep.write(f"Session ended, time taken: {duration}; statuses: {prog_status}")
        job.emit("summary", statuses=prog_status, duration=duration, seconds=(time.time() - start_time) if start_time else 0)
        SerialPort.on_event = None
