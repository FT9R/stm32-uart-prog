import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from intelhex import IntelHex

from stm32_uart_prog import config
from stm32_uart_prog.bootloader import STM32BL
from stm32_uart_prog.job import Job, Reporter
from stm32_uart_prog.runner import Fatal, check_firmware, check_target_id, dump_flash, program_hex


class LogFormattingTests(unittest.TestCase):
    def test_job_log_starts_with_uppercase(self):
        job = Job()
        rep = Reporter(job)
        rep.write("target ID 1 still responds in the ROM bootloader")
        self.assertEqual(job.events[-1]["text"], "Target ID 1 still responds in the ROM bootloader")

    def test_job_log_preserves_case_after_first_character(self):
        job = Job()
        Reporter(job).write("target PID 0xABCD")
        self.assertEqual(job.events[-1]["text"], "Target PID 0xABCD")


class ReadValueTests(unittest.TestCase):
    def test_reads_little_and_big_endian_values_across_word_boundary(self):
        memory = bytes(range(8))
        for byteorder, expected in (("little", 0x05040302), ("big", 0x02030405)):
            with self.subTest(byteorder=byteorder):
                bl = object.__new__(STM32BL)
                bl.read_mem = Mock(return_value=memory)

                self.assertEqual(bl.read_value(0x08000002, 4, byteorder), expected)
                bl.read_mem.assert_called_once_with(0x08000000, 8)

    def test_returns_none_for_short_read(self):
        bl = object.__new__(STM32BL)
        bl.read_mem = Mock(return_value=b"\x01")

        self.assertIsNone(bl.read_value(0x08000000, 2))

    def test_rejects_unsupported_width_and_byte_order(self):
        bl = object.__new__(STM32BL)
        with self.assertRaises(ValueError):
            bl.read_value(0x08000000, 3)
        with self.assertRaises(ValueError):
            bl.read_value(0x08000000, 1, "native")


class BootloaderStateTests(unittest.TestCase):
    def test_failed_target_state_is_not_shared_between_instances(self):
        with TemporaryDirectory() as tmp:
            hexfile = Path(tmp) / "firmware.hex"
            hexfile.write_text(":0100000000FF\n:00000001FF\n", encoding="ascii")

            first = STM32BL(str(hexfile))
            first.failed_once = True
            second = STM32BL(str(hexfile))

            self.assertFalse(second.failed_once)

    def test_crc_matches_stm32_word_crc(self):
        bl = object.__new__(STM32BL)

        crc = getattr(bl, "_STM32BL__stm32_crc32")
        self.assertEqual(crc(bytes(range(4))), 0x76DBF7C7)


class BootloaderSyncTests(unittest.TestCase):
    def test_initial_probe_waits_for_handshake_response_at_high_baudrate(self):
        bl = object.__new__(STM32BL)
        serial_port = Mock()
        serial_port.baudrate = 230400
        serial_port.timeout = 0.1
        serial_port.recv_all.return_value = b""
        serial_port.recv_data.side_effect = [b""] * 9 + [bytes([STM32BL.ACK])]

        self.assertTrue(bl.sync(serial_port, Mock(), 1))
        self.assertEqual(serial_port.send_data.call_count, 10)
        self.assertEqual(serial_port.recv_data.call_count, 10)
        self.assertEqual(serial_port.send_data.call_args.args[0], bytes([STM32BL.ACTIVATE]))
        self.assertEqual(serial_port.recv_data.call_args.args[0], 1)
        serial_port.recv_all.assert_not_called()


class PreErasedSectorTests(unittest.TestCase):
    def make_bootloader(self, attempts_erase=1):
        bl = Mock()
        bl.used_sectors = [0]
        bl.units = {0: (0x08000000, 256)}
        bl.CHUNK = 256
        bl.attempts_erase = attempts_erase
        bl.attempts_cmd = 1
        bl.start_address = 0x08000000
        bl.ser = Mock()
        bl.get_chunk.return_value = b"\xa5" * 256
        bl.write_mem.return_value = True
        bl.read_mem.return_value = b"\xa5" * 256
        bl.start_application.return_value = True
        return bl

    def test_reuses_pre_erased_sector(self):
        bl = self.make_bootloader()

        self.assertEqual(program_hex(bl, 1, Mock(), {0}), "Success")
        bl.erase_sector.assert_not_called()

    def test_erases_again_on_retry_after_write_failure(self):
        bl = self.make_bootloader(attempts_erase=2)
        bl.write_mem.side_effect = [False, True]
        bl.probe_bootloader.return_value = True

        self.assertEqual(program_hex(bl, 1, Mock(), {0}), "Warning")
        bl.erase_sector.assert_called_once_with(0)


class FirmwareReadbackTests(unittest.TestCase):
    def test_check_compares_used_nonblank_firmware_chunks(self):
        bl = Mock()
        bl.CHUNK = 4
        bl.used_sectors = [0]
        bl.units = {0: (0x08000000, 8)}
        bl.get_chunk.side_effect = [b"\x01\x02\xff\xff", b"\xff" * 4]
        bl.read_mem.return_value = b"\x01\x02\xff\xff"
        rep = Reporter(Job())

        self.assertTrue(check_firmware(bl, 1, rep))
        bl.read_mem.assert_called_once_with(0x08000000, 4)

    def test_check_reports_first_byte_mismatch(self):
        bl = Mock()
        bl.CHUNK = 4
        bl.used_sectors = [0]
        bl.units = {0: (0x08000000, 4)}
        bl.get_chunk.return_value = b"\x01\x02\x03\x04"
        bl.read_mem.return_value = b"\x01\x02\x00\x04"
        job = Job()

        self.assertFalse(check_firmware(bl, 7, Reporter(job)))
        self.assertIn("0x08000002", job.events[-1]["text"])

    def test_check_stops_at_mismatch_limit(self):
        bl = Mock()
        bl.CHUNK = 4
        bl.used_sectors = [0]
        bl.units = {0: (0x08000000, 12)}
        bl.get_chunk.return_value = b"\x01" * 4
        bl.read_mem.return_value = b"\x00" * 4
        job = Job()

        self.assertFalse(check_firmware(bl, 1, Reporter(job), mismatch_limit=2))
        self.assertEqual(bl.read_mem.call_count, 2)
        self.assertIn("mismatch limit (2) reached", job.events[-1]["text"])

    def test_zero_mismatch_limit_checks_all_nonblank_chunks(self):
        bl = Mock()
        bl.CHUNK = 4
        bl.used_sectors = [0]
        bl.units = {0: (0x08000000, 8)}
        bl.get_chunk.return_value = b"\x01" * 4
        bl.read_mem.return_value = b"\x00" * 4

        self.assertFalse(check_firmware(bl, 1, Reporter(Job()), mismatch_limit=0))
        self.assertEqual(bl.read_mem.call_count, 2)

    def test_dump_saves_full_flash_as_intel_hex(self):
        with TemporaryDirectory() as tmp:
            bl = Mock()
            bl.CHUNK = 256
            bl.units = [(0x08000000, 512)]
            bl.info = {"file": "firmware.hex"}
            bl.read_mem.side_effect = [b"\x12" * 256, b"\x34" * 256]
            job = Job()

            name = dump_flash(bl, 5, Reporter(job), tmp)
            image = IntelHex(str(Path(tmp) / name))

            self.assertEqual(image.minaddr(), 0x08000000)
            self.assertEqual(image.maxaddr(), 0x080001FF)
            self.assertEqual(image.tobinarray().tobytes(), b"\x12" * 256 + b"\x34" * 256)
            self.assertEqual(job.events[-1]["url"], f"/api/dump/{name}")

    def test_dump_handles_a_64k_address_boundary(self):
        with TemporaryDirectory() as tmp:
            bl = Mock()
            bl.CHUNK = 256
            bl.units = [(0x0800FFF0, 32)]
            bl.info = {"file": "firmware.hex"}
            bl.read_mem.return_value = bytes(range(32))

            name = dump_flash(bl, 1, Reporter(Job()), tmp)
            image = IntelHex(str(Path(tmp) / name))

            self.assertEqual(image.tobinarray().tobytes(), bytes(range(32)))
            self.assertEqual(image.maxaddr(), 0x0801000F)

    def test_dump_saves_only_selected_unaligned_range(self):
        with TemporaryDirectory() as tmp:
            bl = Mock()
            bl.CHUNK = 256
            bl.units = [(0x08000000, 512)]
            bl.info = {"file": "firmware.hex"}
            bl.read_mem.return_value = b"\xa5" * 5
            start, end = 0x08000003, 0x08000008

            name = dump_flash(bl, 2, Reporter(Job()), tmp, start, end)
            image = IntelHex(str(Path(tmp) / name))

            bl.read_mem.assert_called_once_with(start, end - start)
            self.assertEqual(image.minaddr(), start)
            self.assertEqual(image.maxaddr(), end - 1)
            self.assertEqual(image.tobinarray(start=start, end=end - 1).tobytes(), b"\xa5" * 5)

    def test_dump_rejects_range_outside_detected_flash(self):
        bl = Mock()
        bl.CHUNK = 256
        bl.units = [(0x08000000, 256)]
        bl.info = {"file": "firmware.hex"}

        with self.assertRaisesRegex(ValueError, "outside flash"):
            dump_flash(bl, 2, Reporter(Job()), ".", 0x08000000, 0x08000101)


class TargetIdCheckTests(unittest.TestCase):
    def test_mismatch_stops_with_fatal_error(self):
        bl = Mock()
        bl.read_value.return_value = 2

        with self.assertRaisesRegex(Fatal, "target ID mismatch"):
            check_target_id(bl, 3, {"address": 0x08001000, "width": 16, "byteorder": "little"}, Mock())

    def test_unreadable_id_stops_with_fatal_error(self):
        bl = Mock()
        bl.read_value.return_value = None

        with self.assertRaisesRegex(Fatal, "could not read ID"):
            check_target_id(bl, 3, {"address": 0x08001000, "width": 8, "byteorder": "big"}, Mock())


class IdConfigTests(unittest.TestCase):
    def config(self, **overrides):
        data = {
            "targets": "1 10",
            "id_address": "",
            "id_width": "16",
            "id_endian": "little",
            "tune_threshold": 0.8,
            "port": "COM1",
            "erase": "",
            "attempts_erase": "1",
            "attempts": "1",
            "target_attempts": "1",
            "address": "0x08000000",
            "baudrate": "57600",
        }
        data.update(overrides)
        base = {"path": "firmware.hex", "flash_size": 0, "device": {"kind": "auto"}, "crc_range": {}}
        with patch.object(config, "stat_cfg", return_value=base):
            return config.prog_cfg(data, "")

    def test_id_check_is_optional_and_parses_format(self):
        self.assertIsNone(self.config()["id_check"])
        self.assertEqual(
            self.config(id_address="0x08001000", id_width="32", id_endian="big")["id_check"],
            {"address": 0x08001000, "width": 32, "byteorder": "big"},
        )

    def test_readback_operations_are_accepted_and_unknown_operation_rejected(self):
        self.assertEqual(self.config(operation="check")["operation"], "check")
        self.assertEqual(self.config(operation="check")["mismatch_limit"], 10)
        self.assertEqual(self.config(operation="dump")["operation"], "dump")
        self.assertEqual(self.config(operation="check", mismatch_limit="4")["mismatch_limit"], 4)
        self.assertEqual(self.config(operation="check", mismatch_limit="0")["mismatch_limit"], 0)
        self.assertEqual(self.config(operation="check", erase="invalid")["erase"], [])
        with self.assertRaisesRegex(ValueError, "Mismatch limit"):
            self.config(operation="check", mismatch_limit="-1")
        with self.assertRaisesRegex(ValueError, "unknown selection"):
            self.config(operation="erase")

    def test_dump_config_accepts_crc_style_optional_range(self):
        full = self.config(operation="dump")
        self.assertEqual(full["dump_range"], {"start": None, "end": None})
        custom = self.config(operation="dump", dump_range="0x08000003-134217736")
        self.assertEqual(custom["dump_range"], {"start": 0x08000003, "end": 0x08000008})
        self.assertEqual(
            self.config(operation="dump", dump_range="0x08000003-*")["dump_range"],
            {"start": 0x08000003, "end": None},
        )
        self.assertEqual(
            self.config(operation="dump", dump_range="*-0x08000008")["dump_range"],
            {"start": None, "end": 0x08000008},
        )

    def test_dump_config_rejects_invalid_range(self):
        for value, message in (
            ("0x08000008-0x08000008", "at least 1"),
            ("0x08000009-0x08000008", "at least 1"),
            ("invalid-*", "invalid"),
            ("0x100000001-*", "32-bit"),
            ("*-0x100000001", "32-bit"),
        ):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, message):
                self.config(operation="dump", dump_range=value)

    def test_rejects_target_ids_that_do_not_fit_selected_width(self):
        with self.assertRaisesRegex(ValueError, "must fit"):
            self.config(targets="256", id_address="0x08001000", id_width="8")

    def test_rejects_invalid_width_and_byte_order(self):
        with self.assertRaisesRegex(ValueError, "choose 8, 16, or 32"):
            self.config(id_address="0x08001000", id_width="24")
        with self.assertRaisesRegex(ValueError, "byte order"):
            self.config(id_address="0x08001000", id_endian="native")

    def test_accepts_decimal_addresses_with_leading_zeroes(self):
        self.assertEqual(self.config(id_address="0008")["id_check"]["address"], 8)

    def test_rejects_id_values_that_cross_the_address_space_end(self):
        with self.assertRaisesRegex(ValueError, "address range"):
            self.config(id_address="0xFFFFFFFF", id_width="16")


if __name__ == "__main__":
    unittest.main()
