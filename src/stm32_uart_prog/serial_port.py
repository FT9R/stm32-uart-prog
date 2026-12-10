import sys
import time
from collections.abc import Callable

import serial
import serial.tools.list_ports
from serial import SerialException

IO_ERRORS = (SerialException, OSError)


class SerialPort(serial.Serial):
    """Serial port that survives unplug/replug (USB adapters, usbip): an I/O error closes the port,
    waits for it to come back (same name, or the same USB adapter under a new name) and reopens it
    with the same settings. The failed call returns empty/False; callers retry as usual."""

    RECONNECT_TIMEOUT = 30.0  # [s] how long a vanished port is waited for
    RECONNECT_POLL = 0.5  # [s]
    on_event: Callable[[str, str], None] | None = None  # (level, text) -> UI / notifications
    cancelled: Callable[[], bool] = lambda: False  # lets the caller cut a long wait short

    def __init__(self, port: str, baudrate: int, parity=serial.PARITY_NONE, timeout: float | None = None):
        port = port.upper() if sys.platform.startswith("win") else port
        info = self.available().get(port)
        self._listed = info is not None  # virtual / usbip ports may be missing from the enumeration
        self._usb_id = self._ident(info)
        if not self._listed:
            self._emit("warning", f"Port {port}: not in the port list, trying to open anyway")

        super().__init__(port=port, baudrate=baudrate, bytesize=8, parity=parity, stopbits=1, timeout=timeout, exclusive=True)
        self._emit("info", f"Opened: {self}")

    # ---- discovery
    @staticmethod
    def available() -> dict:
        """Fresh scan: {device name: ListPortInfo}. Never cached, so ports attached later are seen."""
        win = sys.platform.startswith("win")
        return {(p.device.upper() if win else p.device): p for p in serial.tools.list_ports.comports()}

    @staticmethod
    def _ident(info):
        return (info.vid, info.pid, info.serial_number) if info is not None and info.vid else None

    def _find(self) -> str | None:
        """Our port's current name: same name, else the same USB adapter re-enumerated under another one."""
        if not self._listed:
            return self.port  # cannot be enumerated: just try to open it
        ports = self.available()
        if self.port in ports:
            return self.port
        same = [d for d, p in ports.items() if self._usb_id and self._ident(p) == self._usb_id]
        return same[0] if len(same) == 1 else None

    # ---- recovery
    def _emit(self, level: str, text: str):
        if self.on_event:
            self.on_event(level, text)
        else:
            print(text)

    def reconnect(self, err: Exception | None = None, timeout: float | None = None) -> bool:
        """Close and reopen, waiting for the port to reappear. True when it is usable again."""
        self._emit("warning", f"Port {self.port}: {err or 'port closed'} - waiting for the port")
        try:
            self.close()
        except IO_ERRORS:
            pass
        deadline = time.monotonic() + (self.RECONNECT_TIMEOUT if timeout is None else timeout)
        while not self.cancelled():
            name = self._find()
            if name:
                try:
                    self.port = name
                    self.open()  # baudrate/parity/timeout are kept by pyserial
                    self.reset_input_buffer()
                    self._emit("info", f"Port {name}: reconnected")
                    return True
                except IO_ERRORS:
                    pass
            if time.monotonic() > deadline:
                break
            time.sleep(self.RECONNECT_POLL)
        self._emit("error", f"Port {self.port}: could not reconnect")
        return False

    def _guard(self, fn, default):
        """Run an I/O action; on port errors try to recover and return `default`."""
        try:
            if not self.is_open:
                raise SerialException("port is not open")
            return fn()
        except IO_ERRORS as e:
            self.reconnect(e)
        except Exception as e:
            self._emit("error", f"Unexpected serial error: {e}")
        return default

    # ---- I/O
    def send_data(self, data: bytes) -> bool:
        def tx():
            written = self.write(data)
            if written != len(data):
                raise SerialException(f"incomplete write: {written}/{len(data)}")
            self.flush()
            return True

        return self._guard(tx, False)

    def recv_data(self, size: int = 1, stall_timeout: float = 0) -> bytes:
        """Read `size` bytes. With `stall_timeout` wait that long for new data before giving up,
        otherwise the port's own timeout applies. Returns what was received (may be short)."""
        if stall_timeout < 0:
            raise ValueError("stall_timeout must be a non-negative float")
        data = bytearray()

        def rx():
            if not stall_timeout:
                data.extend(self.read(size))
                return
            last = time.perf_counter()
            while len(data) < size:
                n = min(self.in_waiting, size - len(data))
                chunk = self.read(n) if n else b""
                if chunk:
                    data.extend(chunk)
                    last = time.perf_counter()
                elif time.perf_counter() - last > stall_timeout:
                    self._emit("warning", f"Stall timeout: got {len(data)} of {size} bytes {data.hex(sep=' ').upper()}")
                    return
                else:
                    time.sleep(min(1e-2, stall_timeout))

        self._guard(rx, None)
        return bytes(data)

    def recv_all(self) -> bytes:
        data = self._guard(self.read_all, b"") or b""
        return data

    def reset_input(self):
        self._guard(self.read_all, None)

    def reset_output(self):
        self._guard(self.reset_output_buffer, None)
