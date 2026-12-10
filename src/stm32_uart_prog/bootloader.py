import array
import math
import os
import struct
import time

from intelhex import IntelHex

from .devices import Device
from .job import Reporter
from .serial_port import SerialPort, serial

_STM32_CRC_POLY = 0x04C11DB7


def _stm32_crc_table() -> tuple[int, ...]:
    table = []
    for value in range(256):
        crc = value << 24
        for _ in range(8):
            crc = (crc << 1) ^ _STM32_CRC_POLY if crc & 0x80000000 else crc << 1
        table.append(crc & 0xFFFFFFFF)
    return tuple(table)


_STM32_CRC_TABLE = _stm32_crc_table()


def _console(level: str, text: str) -> None:
    if SerialPort.on_event:
        SerialPort.on_event(level, text)
    else:
        print(text)


class STM32BL:
    attempts_erase = 1
    attempts_cmd = 1
    start_address = 0
    initial_baudrate = 57600
    __target_id = 0

    ACTIVATE = 0x7F
    ACK = 0x79
    NACK = 0x1F
    CHUNK = 256
    BAUDRATES = [19200, 38400, 56000, 57600, 74880, 76800, 115200, 230400]

    ERASE_LEGACY = 0x43
    ERASE_EXT = 0x44

    COMMAND_SET = {
        "get": 0x00,
        # "get_version": 0x01,
        "get_id": 0x02,
        "read_memory": 0x11,
        "go": 0x21,
        "write_memory": 0x31,
        # erase (0x43) / extended erase (0x44): chosen at runtime from the GET response
        # "special": 0x50,
        # "extended_special": 0x51,
        # "write_protect": 0x63,
        # "write_unprotect": 0x73,
        # "readout_protect": 0x82,
        # "readout_unprotect": 0x92,
        # "get_checksum": 0xA1,
    }
    COMMAND_REQUIRED = {f"0x{b:02X}" for b in COMMAND_SET.values()}

    def __init__(self, hexfile: str = "", flash_size: int = 0, crc_range: dict[str, int | None] | None = None, device: Device | None = None):
        if not os.path.isfile(hexfile):
            raise RuntimeError(f"hexfile '{hexfile}' not found")
        if not hexfile.lower().endswith(".hex"):
            raise RuntimeError("only .hex files are supported")

        self.baudrate = self.initial_baudrate
        self.failed_once = False
        self.ih = IntelHex(hexfile)
        self.ih.padding = 0xFF
        self.data = self.ih.tobinarray()
        self.data_len = len(self.data)

        if self.data_len == 0:
            raise ValueError(f"hexfile is empty or invalid: {hexfile}")

        min_addr = self.ih.minaddr()
        max_addr = self.ih.maxaddr()
        if min_addr is None or max_addr is None or self.data_len == 0:
            raise ValueError("hexfile contains no addressable data")
        self.min_addr: int = min_addr
        self.max_addr: int = max_addr

        self.segments = self.ih.segments() or [(self.min_addr, self.max_addr + 1)]
        self.dev: Device | None = None
        self.units: list[tuple[int, int]] = []
        self.used_sectors: list[int] = []
        self.erase_ext = True
        self.flash_size = flash_size

        # CRC range resolution
        crc_range = crc_range or {}
        req_start = crc_range.get("start")
        req_end = crc_range.get("end")
        calc_start = req_start if req_start is not None else self.min_addr
        calc_end = req_end if req_end is not None else (self.max_addr + 1)
        calc_start &= ~3
        calc_end = (calc_end + 3) & ~3
        expected_bytes = calc_end - calc_start
        if expected_bytes < 4:
            raise ValueError(f"resolved CRC range too small: 0x{calc_start:X}-0x{calc_end:X} " f"({expected_bytes} byte(s), need at least 4)")

        start_idx = max(0, min(calc_start - self.min_addr, self.data_len))
        end_idx = max(0, min(calc_end - self.min_addr, self.data_len))
        sub_data = self.data[start_idx:end_idx]

        if len(sub_data) < expected_bytes:
            if len(sub_data) == 0:
                sub_data = array.array("B", b"\xff" * expected_bytes)
            else:
                if calc_start < self.min_addr:
                    front = self.min_addr - calc_start
                    sub_data = array.array("B", b"\xff" * front) + sub_data
                if len(sub_data) < expected_bytes:
                    sub_data = sub_data + array.array("B", b"\xff" * (expected_bytes - len(sub_data)))

        self.crc32 = self.__stm32_crc32(sub_data)

        self._crc = (calc_start, calc_end, expected_bytes)
        self._file = os.path.basename(hexfile)
        self.info = self._info()
        if device:
            self.set_device(device, flash_size)

    def _info(self) -> dict:
        used = set(self.used_sectors)
        calc_start, calc_end, expected_bytes = self._crc
        return {
            "file": self._file,
            "eip": self.ih.start_addr.get("EIP", 0) if self.ih.start_addr else 0,
            "start": self.min_addr,
            "end": self.max_addr,
            "bytes": self.data_len,
            "payload": sum(e - s for s, e in self.segments),
            "flash_size": self.flash_size,
            "device": self.dev.name if self.dev else None,
            "pid": f"0x{self.dev.pid:04X}" if self.dev and self.dev.pid is not None else None,
            "crc_start": calc_start,
            "crc_end": calc_end,
            "crc_words": expected_bytes // 4,
            "crc32": self.crc32,
            "segments": len(self.segments),
            "sectors": [
                {
                    "index": i,
                    "start": s0,
                    "size": sz,
                    "used": i in used,
                    "fill": sum(max(0, min(e, s0 + sz) - max(s, s0)) for s, e in self.segments),
                }
                for i, (s0, sz) in enumerate(self.units)
            ],
        }

    def set_device(self, dev: Device, flash_size: int = 0):
        """Resolve the erase-unit layout for `dev` and map the hex onto it."""
        units = dev.layout(flash_size)
        if not units:
            raise ValueError(f"{dev.name}: empty flash layout (flash size {flash_size})")
        if any(sz % self.CHUNK for _, sz in units):
            raise ValueError(f"{dev.name}: erase units must be multiples of {self.CHUNK} bytes")
        start, end = units[0][0], units[-1][0] + units[-1][1]
        if self.min_addr < start or self.max_addr >= end:
            raise RuntimeError(
                f"hexfile content 0x{self.min_addr:08X}-0x{self.max_addr:08X} is out of {dev.name} flash "
                f"0x{start:08X}-0x{end - 1:08X} ({(end - start) // 1024} KB)"
            )
        used = [i for i, (u0, uz) in enumerate(units) if any(a < u0 + uz and b > u0 for a, b in self.segments)]
        if not used:
            raise ValueError("hexfile doesn't map to any flash sectors")
        self.dev, self.units, self.used_sectors = dev, units, used
        self.flash_size = flash_size or dev.total
        self.info = self._info()

    def read_value(self, addr: int, size: int, byteorder: str = "little") -> int | None:
        """Read an 8/16/32-bit value via aligned 32-bit reads."""
        if size not in (1, 2, 4):
            raise ValueError(f"value size must be 1, 2, or 4 bytes, got {size}")
        if byteorder not in ("little", "big"):
            raise ValueError(f"byteorder must be 'little' or 'big', got {byteorder!r}")
        if addr < 0 or addr > 0xFFFFFFFF or addr + size > 0x100000000:
            raise ValueError(f"address range 0x{addr:X}-0x{addr + size - 1:X} is outside 32-bit memory")

        start = addr & ~3
        end = (addr + size + 3) & ~3
        data = self.read_mem(start, end - start)
        if len(data) != end - start:
            return None
        offset = addr - start
        return int.from_bytes(data[offset : offset + size], byteorder)

    def read_halfword(self, addr: int) -> int | None:
        """Read a 16-bit little-endian value (e.g. the flash-size register)."""
        return self.read_value(addr, 2, "little")

    def get_chunk(self, addr: int, size: int | None = None) -> bytes:
        """Return a memory window [addr, addr + size) padded with 0xFF outside [min_addr, max_addr]."""
        if size is None:
            size = self.CHUNK
        if size <= 0:
            raise ValueError(f"chunk size must be positive, got {size}")
        win_start = max(addr, self.min_addr)
        win_end = min(addr + size, self.max_addr + 1)
        if win_start >= win_end:
            return b"\xff" * size
        prefix = b"\xff" * (win_start - addr)
        body = bytes(self.data[win_start - self.min_addr : win_end - self.min_addr])
        suffix = b"\xff" * (addr + size - win_end)
        return prefix + body + suffix

    def __stm32_crc32(self, data, timeout: float = 30.0) -> int:
        """Calculates the standard STM32 hardware CRC32 over 32-bit words."""
        crc = 0xFFFFFFFF

        if isinstance(data, array.array):
            data_len = data.tobytes()
        else:
            data_len = bytes(data)
        if len(data_len) % 4 != 0:
            raise ValueError("CRC data payload must be 32-bit word aligned.")

        deadline = time.monotonic() + timeout
        for i in range(0, len(data_len), 4):
            if time.monotonic() > deadline:
                raise TimeoutError(f"CRC32 calculation timed out after {timeout}s ({i} of {len(data_len)} bytes processed)\nWrong CRC range?")
            word = int.from_bytes(data_len[i : i + 4], "little")
            crc ^= word
            for _ in range(4):
                crc = ((crc << 8) & 0xFFFFFFFF) ^ _STM32_CRC_TABLE[(crc >> 24) & 0xFF]
        return crc

    def _read_ack(self, timeout: float = 0):
        r = self.ser.recv_data(1, timeout)
        if not r or r[0] != self.ACK:
            self.probe_bootloader(0.5)  # Reconstruct byte order
            time.sleep(0.05)
            self.ser.reset_input()  # Clear buffer
            return False
        return True

    def sync(self, sp: SerialPort, total_bar: Reporter, dev_id: int, tune_requests=500, success_threshold=0.0):
        self.__target_id = dev_id
        span, step = 0.2, 0.005
        steps = int(span / step)
        self.ser = sp
        self.baudrate = self.initial_baudrate = sp.baudrate

        if not success_threshold:
            try:
                for _ in range(10):
                    self.ser.reset_input()
                    self.ser.send_data(self.ACTIVATE.to_bytes())

                    if (resp := self.ser.recv_data(1)) and resp[0] in {self.ACK, self.NACK}:
                        return True
                return False
            finally:
                self.ser.reset_input()

        def sync_rate(baud: int, bar) -> float:
            try:
                self.ser.baudrate = baud
            except Exception:
                return 0.0

            self.ser.reset_input()
            byte_time = 11 / baud
            response_count = 0
            for _ in range(tune_requests):
                bar.update(1)
                self.ser.send_data(self.ACTIVATE.to_bytes())
                time.sleep(max(byte_time * 2, 0.002))
                self.ser.send_data(self.ACTIVATE.to_bytes())
                time.sleep(max(byte_time * 4, 0.005))
                resp = self.ser.recv_all()
                if not resp or not any(b in (self.ACK, self.NACK) for b in resp):
                    break
                response_count += 1
            return response_count / tune_requests

        # Build baud list
        baud_candidates = [self.initial_baudrate] * 20  # Try initial baud more times
        baud_candidates += sorted(
            {
                int(self.initial_baudrate * (1 + i * step))
                for i in range(-steps, steps + 1)
                if int(self.initial_baudrate * (1 + i * step)) > 0 and int(self.initial_baudrate * (1 + i * step)) != self.initial_baudrate
            }
        )
        other_bases = [b for b in self.BAUDRATES if b > 0 and b != self.initial_baudrate]
        baud_candidates += [
            b
            for b in sorted({int(base * (1 + i * step)) for base in other_bases for i in range(-steps, steps + 1) if int(base * (1 + i * step)) > 0})
            if b not in baud_candidates
        ]

        best_baud = None
        best_rate = 0.0
        for baud in baud_candidates:
            with total_bar.sub(f"Sync baud {baud}", tune_requests) as bar:
                rate = sync_rate(baud, bar)

            if rate > best_rate:
                best_rate = rate
                best_baud = baud

            # Perfect match: stop scanning
            if rate == 1.0:
                best_baud = baud
                best_rate = rate
                break
            total_bar.update(0)

        # Decide result
        if best_baud is None or best_rate < success_threshold:
            self.baudrate = self.ser.baudrate = self.initial_baudrate
            self.ser.reset_input()
            raise RuntimeError(f"target ID{self.__target_id} - could not sync baudrate")

        # Apply selected baud and finalize
        self.baudrate = self.ser.baudrate = best_baud
        self.probe_bootloader(10, 0.01, verbose=False)
        time.sleep(0.1)
        self.ser.reset_input()
        total_bar.write(f"Sync at baudrate {best_baud} ({best_rate:.1%})")
        if not math.isclose(best_baud, self.initial_baudrate, rel_tol=0.01):
            total_bar.write(f"Baudrate after sync differs from initial: {best_baud}/{self.initial_baudrate}", "warn")
        return True

    def baud_tune(self, total_bar: Reporter, tune_requests=500, success_threshold=0.0):
        """
        Autodetect target baudrate using STM32 GET command.

        Accepts baud if:
        - 100% GET success -> immediate lock
        - otherwise picks best baud >= `success_threshold`
        """

        orig_baud = self.ser.baudrate
        if not success_threshold:
            return orig_baud

        orig_cmd_attempts = self.attempts_cmd
        self.attempts_cmd = 2
        self.ser.timeout = max(11 * 20 / orig_baud * 30, 0.1)
        span, step = 0.1, 0.002
        steps = int(span / step)

        # Build baud list
        baud_candidates = [orig_baud] * 10  # Try initial baud more times
        baud_candidates += sorted(
            {
                int(orig_baud * (1 + i * step))
                for i in range(-steps, steps + 1)
                if int(orig_baud * (1 + i * step)) > 0 and int(orig_baud * (1 + i * step)) != orig_baud
            }
        )

        best_baud = None
        best_rate = 0.0

        try:
            for baud in baud_candidates:
                try:
                    self.baudrate = self.ser.baudrate = baud
                except Exception as e:
                    _console("warn", f"Failed to set baudrate {baud}: {e}")
                    continue

                response_count = 0
                with total_bar.sub(f"Tune baud {baud}", tune_requests) as bar:
                    for _ in range(tune_requests):
                        bar.update(1)
                        cmds = self.get_commands()
                        if not cmds or not self.COMMAND_REQUIRED.issubset(cmds):
                            break
                        response_count += 1

                rate = response_count / tune_requests

                if rate == 1.0:
                    best_baud, best_rate = baud, rate
                    return baud

                if rate >= success_threshold and rate > best_rate:
                    best_baud, best_rate = baud, rate

            if best_baud:
                self.baudrate = self.ser.baudrate = best_baud
                _console("warn", f"No 100% baud found, using {best_baud} ({best_rate:.1%} success)")
                return best_baud

            self.baudrate = self.ser.baudrate = orig_baud
            raise RuntimeError("baudrate autodetection failed")
        finally:
            self.attempts_cmd = orig_cmd_attempts
            if not best_baud:
                self.baudrate = self.ser.baudrate = orig_baud
            self.ser.reset_input()
            self.ser.timeout = max((11 * 256 / self.baudrate) * 1.3, 0.1)  # Timeout to read one mem page based on new baudrate
            time.sleep(0.1)

            if best_rate:
                if self.baudrate != orig_baud:
                    total_bar.write(f"Baudrate tuned to {self.baudrate} ({best_rate:.1%})")
            else:
                total_bar.write("No baudrate candidate found", "error")

    def get_commands(self) -> set[str]:
        if not self.cmd(self.COMMAND_SET["get"]):
            return set()

        cmds_len = self.ser.recv_data(1)
        if not cmds_len:
            return set()

        expected_len = cmds_len[0] + 1
        cmds = self.ser.recv_data(expected_len)

        if len(cmds) != expected_len:
            return set()

        if not self._read_ack():
            return set()
        # First byte is bootloader version; remaining bytes are supported command codes
        return {f"0x{b:02X}" for b in cmds[1:]}

    def get_pid(self):
        if not self.cmd(self.COMMAND_SET["get_id"]):
            return str()

        pid_len = self.ser.recv_data(1)
        if not pid_len:
            return str()

        pid = self.ser.recv_data(pid_len[0] + 1)
        if len(pid) != pid_len[0] + 1:
            return str()

        if not self._read_ack():
            return str()
        return hex(int.from_bytes(pid, "big"))

    def read_mem(self, addr, size):
        if not (1 <= size <= 256):
            raise ValueError(f"read_mem size must be 1..256, got {size}")
        if not self.cmd(self.COMMAND_SET["read_memory"]):
            return bytes()

        a = struct.pack(">I", addr)
        self.ser.send_data(a + bytes([self.__checksum(a)]))
        if not self._read_ack():
            return bytes()

        self.ser.send_data(bytes([size - 1, (size - 1) ^ 0xFF]))
        if not self._read_ack():
            return bytes()
        return self.ser.recv_data(size)

    def write_mem(self, addr: int, data: bytes):
        data_len = len(data)
        if not (1 <= data_len <= 256):
            raise ValueError(f"write_mem data length must be 1..256, got {data_len}")
        if not self.cmd(self.COMMAND_SET["write_memory"]):
            return False

        a = struct.pack(">I", addr)
        self.ser.send_data(a + bytes([self.__checksum(a)]))
        if not self._read_ack():
            return False

        payload = bytes([data_len - 1]) + bytes(data)
        self.ser.send_data(payload + bytes([self.__checksum(payload)]))
        return self._read_ack()

    def select_erase(self, cmds: set[str]):
        """Bootloaders implement either Erase (0x43) or Extended Erase (0x44), never both."""
        if f"0x{self.ERASE_EXT:02X}" in cmds:
            self.erase_ext = True
        elif f"0x{self.ERASE_LEGACY:02X}" in cmds:
            self.erase_ext = False
        else:
            raise RuntimeError("bootloader supports neither Erase (0x43) nor Extended Erase (0x44)")

    def erase_sector(self, sector: int):
        """Erase one unit (sector or group of pages)."""
        if not self.dev or not (0 <= sector < len(self.units)):
            raise ValueError(f"invalid erase unit {sector}, expected 0..{len(self.units) - 1}")
        pages = self.dev.pages(sector)
        if self.erase_ext:
            payload = (len(pages) - 1).to_bytes(2, "big") + b"".join(p.to_bytes(2, "big") for p in pages)
            code = self.ERASE_EXT
        else:
            if max(pages) > 0xFF:
                raise RuntimeError(f"page {max(pages)} cannot be addressed with legacy Erase (0x43)")
            payload = bytes([len(pages) - 1] + pages)
            code = self.ERASE_LEGACY
        if not self.cmd(code):
            return False
        self.ser.send_data(payload + bytes([self.__checksum(payload)]))
        return self._read_ack(2.0 + self.units[sector][1] / 32768)  # 128 KB sector -> 6 s

    def start_application(self, addr: int):
        if not self.cmd(self.COMMAND_SET["go"]):
            return False

        a = struct.pack(">I", addr)  # > = big-endian, I = uint32_t
        self.ser.send_data(a + bytes([self.__checksum(a)]))
        return self._read_ack()

    def cmd(self, cmd: int):
        for _ in range(self.attempts_cmd):
            self.ser.send_data(bytes([cmd, cmd ^ 0xFF]))
            if self._read_ack():
                return True
            else:
                continue
        return False

    def probe_bootloader(self, timeout=5.0, interval=0.005, verbose=True):
        """
        Continuously send `0xFF` until any response is received
        or timeout expires.

        Returns:
            bool: True if any response byte was received, False on timeout or error
        """
        end = time.monotonic() + timeout
        if verbose:
            _console("warn", f"Target ID{self.__target_id}: resync requested")

        if not self.ser:
            return False

        try:
            if not self.ser.is_open:
                raise serial.SerialException(f"target ID{self.__target_id}: serial port not open during probe_bootloader")

            while time.monotonic() < end:
                self.ser.send_data(b"\xff")
                time.sleep(interval)
                resp = self.ser.recv_all()
                if resp:
                    return True
            return False
        except serial.SerialException as se:
            _console("error", str(se))
            self.ser.reconnect(se)
            return False

    @classmethod
    def __checksum(cls, data):
        c = 0
        for b in data:
            c ^= b
        return c
