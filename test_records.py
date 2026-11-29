import unittest
from read_bundle import read_input

class SourceRecordsTest(unittest.TestCase):
    def test_fixture(self):
        """未保存文档与预览基础不同，旧站点仍有实际已安装记录。"""
        _, records = read_input()
        self.assertNotEqual(records["rename"]["baseRev"],records["documents"]["north"]["revision"])
        self.assertNotEqual(records["installed"][1]["state"],records["installed"][2]["state"])
        self.assertEqual(records["attempts"][0]["name"],"sourceTray")
