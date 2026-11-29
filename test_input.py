import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

from read_bundle import read_input


class BundleTest(unittest.TestCase):
    def test_original_bytes(self):
        source, records = read_input()
        self.assertEqual(source, Path("fixtures/program.txt").read_bytes())
        self.assertEqual(records, json.loads(Path("fixtures/records.json").read_bytes()))

    def test_alternate_location(self):
        with TemporaryDirectory() as scratch:
            folder = Path(scratch) / "materials"
            shutil.copytree("fixtures", folder)
            self.assertEqual(read_input(folder), read_input())

    def test_integrity_failure(self):
        for name in ("program.txt", "records.json"):
            with self.subTest(name=name), TemporaryDirectory() as scratch:
                folder = Path(scratch) / "materials"
                shutil.copytree("fixtures", folder)
                with (folder / name).open("ab") as file:
                    file.write(b"\n")
                with self.assertRaisesRegex(ValueError, name):
                    read_input(folder)
