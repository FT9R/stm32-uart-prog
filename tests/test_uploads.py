import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from stm32_uart_prog import server


class UploadStorageTests(unittest.TestCase):
    def test_identical_content_is_not_stored_twice(self):
        with TemporaryDirectory() as tmp, patch.object(server, "UPLOADS", Path(tmp)):
            self.assertEqual(server.store_upload(b"same firmware", "first.hex"), ("first.hex", False))
            self.assertEqual(server.store_upload(b"same firmware", "renamed.hex"), ("first.hex", True))
            self.assertEqual(sorted(path.name for path in Path(tmp).glob("*.hex")), ["first.hex"])

    def test_different_content_with_same_name_gets_incrementing_suffixes(self):
        with TemporaryDirectory() as tmp, patch.object(server, "UPLOADS", Path(tmp)):
            self.assertEqual(server.store_upload(b"version 1", "firmware.hex"), ("firmware.hex", False))
            self.assertEqual(server.store_upload(b"version 2", "firmware.hex"), ("firmware_1.hex", False))
            self.assertEqual(server.store_upload(b"version 3", "firmware.hex"), ("firmware_2.hex", False))
            self.assertEqual((Path(tmp) / "firmware.hex").read_bytes(), b"version 1")
            self.assertEqual((Path(tmp) / "firmware_1.hex").read_bytes(), b"version 2")
            self.assertEqual((Path(tmp) / "firmware_2.hex").read_bytes(), b"version 3")


if __name__ == "__main__":
    unittest.main()
