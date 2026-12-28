"""Reject staged OPNsense exports, even after git add --force."""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXPORT = re.compile(
    r"(?:(?:ansible/(?:files|templates)|bootstrap/configs)/opnsense/config|"
    r"opnsense-config)[^/]*\.xml", re.I
)
TEMPLATE = "ansible/files/opnsense/config-custom.xml"
SENSITIVE = re.compile(rb"<(?:prv|apikeys|password)\b(?![^>]*?/\s*>)[^>]*>\s*(?!</)[^\s]", re.I)


def unsafe(path, data):
    if path != TEMPLATE and EXPORT.match(path):
        return True
    return bool(SENSITIVE.search(data))


class RepositoryHygiene(unittest.TestCase):
    def test_examples(self):
        self.assertTrue(unsafe("opnsense-config-sample.xml", b""))
        self.assertTrue(unsafe("ansible/templates/opnsense/config.xml.backup", b""))
        self.assertTrue(unsafe("archive.xml", b"<prv> fake </prv>"))
        self.assertTrue(unsafe(TEMPLATE, b"<password>fake</password>"))
        self.assertTrue(unsafe(TEMPLATE, b"<apikeys><item/></apikeys>"))
        self.assertFalse(unsafe(TEMPLATE, b"<prv> </prv><apikeys/>"))

    @unittest.skipUnless((ROOT / ".git").exists(), "requires a Git checkout")
    def test_index_excludes_firewall_exports(self):
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=ROOT)

        for path in git("ls-files", "-z").decode().split("\0"):
            if ".xml" in path.lower():
                with self.subTest(path=path):
                    if unsafe(path, git("show", ":" + path)):
                        self.fail("Remove the staged firewall export or credential data")
