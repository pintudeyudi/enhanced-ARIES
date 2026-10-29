import hashlib
import importlib.util
import pathlib
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("capture", pathlib.Path(__file__).with_name("custom_capture.py"))
capture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(capture)


class CaptureTests(unittest.TestCase):
    def test_root_and_output_artifacts_with_excluded_dependencies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            (root / "deck.pptx").write_bytes(b"pptx bytes")
            (root / "README.md").write_text("prompt")
            (root / ".private").write_text("not exported")
            (root / "node_modules").mkdir()
            (root / "node_modules" / "dependency.js").write_text("ignored")
            (root / "output").mkdir()
            (root / "output" / "empty.txt").touch()
            files = capture.capture(root)
            self.assertEqual([f["path"] for f in files], ["deck.pptx", "output/empty.txt"])
            self.assertEqual(files[0]["sha256"], hashlib.sha256(b"pptx bytes").hexdigest())
            self.assertEqual(files[1]["size_bytes"], 0)

    def test_refuses_links(self):
        for directory in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp).resolve()
                (root / "link").symlink_to("/tmp" if directory else "/etc/passwd", target_is_directory=directory)
                with self.assertRaises(ValueError):
                    capture.capture(root)

    def test_refuses_oversized_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp).resolve()
            with (root / "large.bin").open("wb") as output:
                output.truncate(capture.MAX_FILE_BYTES + 1)
            with self.assertRaises(ValueError):
                capture.capture(root)

    def test_empty_capture_is_an_empty_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(capture.capture(pathlib.Path(tmp).resolve()), [])


if __name__ == "__main__":
    unittest.main()
