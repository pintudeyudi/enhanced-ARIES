import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location("local_report", Path(__file__).with_name("local_report.py"))
m = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(m)


class LocalReportTests(unittest.TestCase):
    def test_measurement_null_is_not_zero_and_html_is_escaped(self):
        document = m.render({"run_id": "<script>alert(1)</script>", "tools": [{"tool_name": "bash", "native_duration_ns": 1200000000}],
                             "warnings": ["<img src=https://external.invalid>"], "measurement_notes": []})
        self.assertIn("1.200000 s", document)
        self.assertIn("未知 / 未采集", document)
        self.assertNotIn("<script>", document)
        self.assertNotIn("<img", document)
        self.assertIn("default-src 'none'", document)
        self.assertIn("report.json", document)

    def test_reads_native_without_console_or_payload_and_preserves_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary); run = base / "run"; run.mkdir()
            raw = json.dumps({"run_id": "offline-report-1", "duration": 123, "tasks": [], "private": "must-not-appear"}).encode()
            (run / "run-result.json").write_bytes(raw)
            proof = m.generate(run, base / "report")
            self.assertEqual(proof["run_id"], "offline-report-1")
            self.assertEqual((run / "run-result.json").read_bytes(), raw)
            for name in ("index.html", "report.json"):
                self.assertNotIn("must-not-appear", (base / "report" / name).read_text())
            with self.assertRaises(ValueError): m.generate(run, base / "report")


if __name__ == "__main__":
    unittest.main()
