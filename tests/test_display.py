import argparse
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/lib"))
import immich

import display

ROOT = Path(__file__).resolve().parents[1]


class CliTest(unittest.TestCase):
    def run_cli(self, *args):
        # A plain Python install should be enough to ask for help or validate arguments.
        return subprocess.run(
            [sys.executable, "-S", str(ROOT / "src/display.py"), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_help_before_configuration_or_dependencies(self):
        result = self.run_cli("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--gamma", result.stdout)
        self.assertIn("IMMICH_PEOPLE", result.stdout)

    def test_reject_invalid_controls_before_photo_selection(self):
        for option, value in (
            ("--gamma", "0"),
            ("--gamma", "-1"),
            ("--gamma", "nan"),
            ("--saturation", "inf"),
            ("--contrast", "-1"),
        ):
            with self.subTest(option=option, value=value):
                result = self.run_cli(option, value)
                self.assertEqual(result.returncode, 2)
                self.assertIn(option, result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_missing_configuration_has_a_cli_error(self):
        self.enterContext(patch.object(sys, "argv", ["display.py", "--album", "Holiday"]))
        self.enterContext(patch.object(display, "load_env"))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        clock = self.enterContext(patch.object(display, "datetime"))
        clock.now.return_value = datetime(2026, 5, 1, 12)
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as result:
            display.main()
        self.assertEqual(result.exception.code, 2)
        self.assertIn("IMMICH_URL", stderr.getvalue())


class PanelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import waveshare_epd

        with patch.object(waveshare_epd, "epdconfig", ModuleType("epdconfig"), create=True):
            from waveshare_epd import epd7in3e
        cls.driver = epd7in3e

    def setUp(self):
        self.hw = Mock(RST_PIN=17, DC_PIN=25, BUSY_PIN=24, CS_PIN=8)
        self.enterContext(patch.object(self.driver, "epdconfig", self.hw))

    def test_stuck_refresh_releases_power_and_removes_preview(self):
        self.hw.digital_read.side_effect = [1, 1, 1, 0, 0]
        self.enterContext(
            patch.object(self.driver.time, "monotonic", side_effect=[0, 1, 2, 3, 4, 124])
        )
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        preview = directory / "preview.jpg"
        Image.new("RGB", (80, 48)).save(preview)
        asset = {"id": "demo", "_faces": [], "_is_memory": False}
        self.enterContext(
            patch.object(immich, "get_random_photo_from_album", return_value=(preview, asset))
        )
        self.enterContext(patch.object(self.driver.EPD, "getbuffer", return_value=b"buffer"))
        args = argparse.Namespace(orientation=0, saturation=1, contrast=1, gamma=1)
        with self.assertRaisesRegex(TimeoutError, "refresh"):
            display._refresh(args, "https://example.invalid", "test", "demo", [])
        self.hw.module_exit.assert_called_once()
        self.assertFalse(preview.exists())
        self.assertNotIn(unittest.mock.call([0x07]), self.hw.spi_writebyte.call_args_list)

    def test_sleep_command_failure_still_powers_off(self):
        self.hw.spi_writebyte.side_effect = OSError("SPI write failed")
        with self.assertRaisesRegex(OSError, "SPI write failed"):
            self.driver.EPD().sleep()
        self.hw.module_exit.assert_called_once()

    def test_teardown_failure_still_cuts_panel_power(self):
        self.hw.module_exit.side_effect = OSError("SPI close failed")
        with self.assertRaisesRegex(OSError, "SPI close failed"):
            self.driver.EPD().power_off()
        self.hw.digital_write.assert_called_once_with(self.hw.PWR_PIN, 0)
