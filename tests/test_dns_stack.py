"""Exercise the DNS check offline with synthetic dig replies."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

CHECK = Path(__file__).resolve().parents[1] / "tools/validate-dns-stack.sh"


class DnsChecks(unittest.TestCase):
    def invoke(self, mode="normal"):
        with tempfile.TemporaryDirectory() as tmp:
            dig = Path(tmp) / "dig"
            dig.write_text("""#!/bin/sh
[ "$1" = -r ] && [ "$3" = -p ] && [ "$4" = 53 ] || exit 2
case "$2" in @10.10.20.1|@10.10.20.10) ;; *) exit 2 ;; esac
record=93.184.216.34
status=NOERROR
case "$*" in
    *privatebox.lan.*) record=10.10.20.10 ;;
    *doubleclick.net.*)
        record=0.0.0.0
        case "$MODE" in
            timeout) exit 9 ;;
            empty) echo ';; status: NOERROR,'; exit 0 ;;
            failure) status=SERVFAIL ;;
            unfiltered) record=93.184.216.34 ;;
        esac ;;
esac
if [ "$MODE" = tcpfail ] && [ "$5" = +tcp ]; then exit 9; fi
echo ";; status: $status,"
echo "name. 600 IN A $record"
""")
            dig.chmod(0o755)
            return subprocess.run(["bash", CHECK], timeout=10, capture_output=True, text=True,
                                  env=dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"], MODE=mode))

    def test_validate_both_resolvers_and_transports(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("PASS"), 8)
        for transport in ("udp", "tcp"):
            self.assertIn(f"10.10.20.1 {transport} example.com", result.stdout)

    def test_failure_is_not_filtering(self):
        for mode in ("timeout", "empty", "failure", "unfiltered", "tcpfail"):
            with self.subTest(mode=mode):
                result = self.invoke(mode)
                self.assertEqual(result.returncode, 1)
                self.assertIn("FAIL", result.stderr)
