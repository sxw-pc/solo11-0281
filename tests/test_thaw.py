from pathlib import Path
import tempfile
import unittest

from cloudcourt.thaw_audit import audit


class ThawAuditTest(unittest.TestCase):
    def test_fenced_gateway_can_be_restored_without_reviving_a_return(self):
        with tempfile.TemporaryDirectory() as folder:
            cases = audit(Path(folder) / "isolated")
            self.assertEqual(cases["restore"]["owner"]["gateway"], "source")
            self.assertEqual(cases["continue"]["owner"]["gateway"], "target")
