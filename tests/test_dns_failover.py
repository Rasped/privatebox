"""Run the firewall's DNS watcher with simulated replies and packet filter tables."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "bootstrap/lib/dns-failover.sh"


class FailoverTests(unittest.TestCase):
    def watch(self, replies, listed=False):
        """One reply per check, 1 for a good answer. Returns table changes and the waits between checks."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "replies").write_text("\n".join(replies) + "\n")
            (root / "trace").touch()
            if listed:
                (root / "table").write_text("10.10.20.10\n")
            stubs = {
                "host": """reply=$(head -1 replies); sed 1d replies > rest; mv rest replies
case "$reply" in
    1) echo "privatebox.lan has address 10.10.20.10" ;;
    wrong) echo "privatebox.lan has address 10.9.9.9" ;;
    *) exit 1 ;;
esac""",
                "pfctl": """case "$*" in
    *"-T show") cat table 2>/dev/null ;;
    *"-T add 10.10.20.10") echo 10.10.20.10 > table; echo add >> trace ;;
    *"-T flush") rm table; echo flush >> trace ;;
    *) exit 2 ;;
esac""",
                "logger": "echo log >> trace",
                # Stop the endless loop when the replies run out.
                "sleep": 'echo "wait $1" >> trace; [ -s replies ] || kill $PPID',
            }
            for name, body in stubs.items():
                path = root / name
                path.write_text("#!/bin/sh\n" + body + "\n")
                path.chmod(0o755)
            subprocess.run(["sh", SCRIPT, "watch"], cwd=root, timeout=20, capture_output=True,
                           env={"PATH": tmp + os.pathsep + os.environ["PATH"]})
            trace = (root / "trace").read_text().split("\n")
            return ([t for t in trace if t in ("add", "flush")],
                    [int(t.split()[1]) for t in trace if t.startswith("wait")])

    def test_two_failures_start_failover_once(self):
        self.assertEqual(self.watch("000")[0], ["add"])

    def test_one_failure_or_working_adguard_changes_nothing(self):
        for replies in ("0", "01", "0101", "1111"):
            with self.subTest(replies):
                self.assertEqual(self.watch(replies)[0], [])

    def test_three_good_answers_end_failover(self):
        self.assertEqual(self.watch("00111")[0], ["add", "flush"])
        self.assertEqual(self.watch("0011011")[0], ["add"])

    def test_resumes_after_the_watcher_restarts(self):
        self.assertEqual(self.watch("111", listed=True)[0], ["flush"])
        self.assertEqual(self.watch("00", listed=True)[0], [])

    def test_wrong_answer_is_a_failure(self):
        self.assertEqual(self.watch(["wrong", "wrong"])[0], ["add"])

    def test_confirms_changes_quickly(self):
        self.assertEqual(self.watch("0001111")[1], [3, 10, 10, 3, 3, 10, 10])


if __name__ == "__main__":
    unittest.main()
