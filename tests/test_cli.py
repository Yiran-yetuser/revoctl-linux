"""Smoke-test the actual launcher without requiring GTK, D-Bus or BLE."""

from pathlib import Path
import subprocess
import unittest


class EntryPoint(unittest.TestCase):
    def invoke(self, *args, code=0):
        launcher = Path(__file__).resolve().parents[1] / "revoctl-linux"
        result = subprocess.run([str(launcher), "--demo", *args], cwd=launcher.parent.parent,
                                text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        if code == 0:
            self.assertIn("模拟模式", result.stdout)
        return result.stdout + result.stderr

    def test_full_journey(self):
        devices = self.invoke("scan").splitlines()[1:]
        self.assertEqual(len(devices), 2)
        for row in devices:
            key = row.split()[-1]
            with self.subTest(key=key):
                self.assertIn("未写入", self.invoke("inspect", key))
                self.assertIn("正常", self.invoke("status", key))
                self.assertIn("GATT 确认", self.invoke("fan", key, "80", "--confirm"))
                self.assertIn("GATT 确认", self.invoke("light", key, "static", "#ABC123", "--confirm"))
                self.assertIn("GATT 确认", self.invoke("light", key, "off", "--confirm"))

    def test_reject_confirmation_abbreviation(self):
        self.invoke("fan", "fake", "80", "--conf", code=2)
        self.invoke("light", "fake", "off", code=2)

    def test_bad_target_or_setting(self):
        self.invoke("status", "fake", code=1)
        self.invoke("fan", "fake", "0", "--confirm", code=2)
        self.invoke("light", "fake", "static", "#invalid", "--confirm", code=1)
