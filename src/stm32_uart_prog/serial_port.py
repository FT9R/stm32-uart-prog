import sys
import time

import serial.tools.list_ports
from serial import SerialException

from .loggers import log


class SerialPort(serial.Serial):
    RECONNECT_INTERVAL = 2
    ports_valid: dict[str, str] = {}

    def __init__(self, port: str, baudrate: int, parity=serial.PARITY_NONE, timeout: float | None = None):
        self.connected_time = time.perf_counter()
        self.log = log.with_context(port or "no ctx")

        if not SerialPort.ports_valid:
            SerialPort.__scan_ports()
        if sys.platform.startswith("win"):
            port = port.upper()
        if port not in SerialPort.ports_valid.keys():
            self.log.error(f"{port}: could not find port")
            raise SerialException(f"{port}: could not find port")

        super().__init__(port=port, baudrate=baudrate, bytesize=8, parity=parity, stopbits=1, timeout=timeout, exclusive=True)
        self.log.info(f"opened: {self}")

    def reconnect(self, se: SerialException | Exception):
        if not self.port:
            return  # Prevent reconnecting if was not connected at least once
        if time.perf_counter() - self.connected_time < SerialPort.RECONNECT_INTERVAL:
            time.sleep(self.timeout or 0.1)
            return  # Prevent rapid reconnect attempts

        time.sleep(0.5)
        self.log.error(f"{getattr(self, 'port', 'PORT:')}: {se}")
        try:
            self.close()
            SerialPort.ports_valid.clear()  # Clear the cached ports
            self.__init__(self.port, self.baudrate, self.parity, self.timeout)
        except SerialException as se:
            self.log.exception(f"{se}")

    def send_data(self, data: bytes):
        try:
            if getattr(self, "is_open", False):
                written = self.write(data)
                if written != len(data):
                    raise SerialException(f"incomplete write: {written}/{len(data)}")
                self.flush()
                time.sleep(0)
                self.log.debug(f"{len(data)} bytes: {data.hex(sep=' ').upper()}")
            else:
                raise SerialException("port is not open during send_data")
        except SerialException as se:
            self.reconnect(se)

    def recv_data(self, size: int = 1, stall_timeout: float = 0):
        """Receive data from the serial port
        Args:
            size (int): The number of bytes to read
            stall_timeout (float): Timeout in seconds to wait for data changes before giving up
        Returns:
            bytes: The received data
        Notes:
            - If no `stall_timeout` provided, default serial timeout will be used
        """

        data = bytearray()

        try:
            if stall_timeout < 0:
                raise ValueError("stall_timeout must be a non-negative float")
            if not getattr(self, "is_open", False):
                raise SerialException("port is not open during recv_data")

            if stall_timeout:
                start_time = time.perf_counter()
                while len(data) < size:
                    available = self.in_waiting
                    if available:
                        if available > size - len(data):
                            self.log.warning(f"available bytes {available} exceed remaining {size - len(data)}")
                            available = size - len(data)
                        chunk = self.read(available)
                        if chunk:
                            data.extend(chunk)
                            start_time = time.perf_counter()
                        else:
                            self.log.error("bytes available in buffer but could not read any data")
                    elif time.perf_counter() - start_time > stall_timeout:
                        self.log.warning(f"stall timeout after waiting for {size} bytes, got {len(data)} bytes {data.hex(sep=' ').upper()}")
                        return bytes(data)
                    else:
                        time.sleep(min(1e-2, stall_timeout))
            else:
                data = bytearray(self.read(size))  # Read with default timeout

            data_length = len(data)
            if data_length == size:
                self.log.debug(f"{data_length} bytes: {data.hex(sep=' ').upper()}")
            elif data_length != 0:
                self.log.debug(f"length {data_length} does not match requested size {size}: {data.hex(sep=' ').upper()}")
            else:
                self.log.debug("no data received")
        except SerialException as se:
            self.reconnect(se)
        except Exception as e:
            self.log.exception(f"common error during data rcv: {e}")
        return bytes(data)

    def recv_all(self):
        data = bytes()

        try:
            if not getattr(self, "is_open", False):
                raise SerialException("port is not open during recv_all")
            data = self.read_all()
            if data:
                self.log.debug(f"{len(data)} bytes: {data.hex(sep=' ').upper()}")
            else:
                self.log.debug("no data received")
                pass
        except SerialException as se:
            self.reconnect(se)
        except Exception as e:
            self.log.exception(f"common error during data frame rcv: {e}")
        return bytes() if data is None else data

    def reset_input(self):
        try:
            if getattr(self, "is_open", False):
                if self.in_waiting:
                    self.log.debug(f"discarding input buffer with {self.in_waiting} bytes")
                self.read_all()
            else:
                raise SerialException("port is not open during reset_input")
        except (SerialException, Exception) as se_e:
            self.reconnect(se_e)

    def reset_output(self):
        try:
            if getattr(self, "is_open", False):
                self.reset_output_buffer()
            else:
                raise SerialException("port is not open during reset_output")
        except (SerialException, Exception) as se_e:
            self.reconnect(se_e)

    @classmethod
    def __scan_ports(cls):
        cls.ports_valid.clear()
        ports = serial.tools.list_ports.comports()
        for dev in ports:
            port_key = dev.device.upper() if sys.platform.startswith("win") else dev.device
            cls.ports_valid[port_key] = f"{dev.description}, manufacturer: {dev.manufacturer}, location: {dev.location}"
        log.info(f"Available ports:\n{chr(10).join(f'{k}: {v}' for k, v in cls.ports_valid.items())}")

    @classmethod
    def pick_port(cls):
        dev_name = "COM" if sys.platform.startswith("win") else "/dev/tty"
        candidates: list[tuple[str, str]] = []
        choice = str()

        # Get all ports
        cls.__scan_ports()
        for port, desc in cls.ports_valid.items():
            if port.startswith(dev_name):
                candidates.append((port, desc))

        # Filter by name
        if not candidates:
            print("No ports found")
            raise SerialException("No serial ports found")

        print("Available ports:")
        for i, (port, desc) in enumerate(candidates):
            print(f"\t[{i}] - {port}: {desc}")

        # Let the user choose the right one
        while True:
            user_input = input("Which port to use? ").strip()
            if not user_input.isdigit():
                print("Invalid input: enter a non-negative integer")
                continue
            index = int(user_input)
            if index >= len(candidates):
                print(f"Invalid selection: enter a number between 0 and {len(candidates) - 1}")
                continue
            choice, _ = candidates[index]
            break
        return choice


if __name__ == "__main__":
    request = "Hello from serial port"
    response = str()

    try:
        port = SerialPort.pick_port()
        sp = SerialPort(port, 115200, timeout=0.1)
    except SerialException as se:
        print(se)
        exit(1)

    if not sp.is_open:
        print("Could not open serial port")
        exit(1)

    print("Listening...")
    time.sleep(1)
    sp.send_data(request.encode())
    time.sleep(10)
    response = sp.recv_all().decode(errors="replace")
    print(f"Received {len(response)} bytes: {response}" if response else "No data received")
    sp.close()
    time.sleep(1)

    if sp.is_open:
        print("Could not close serial port")
