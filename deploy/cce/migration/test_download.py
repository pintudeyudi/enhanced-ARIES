import hashlib
import io
import tempfile
from pathlib import Path
import unittest
import download


class Response(io.BytesIO):
    def geturl(self):
        return 'https://bucket.example/file'


class DownloadTests(unittest.TestCase):
    def manifest(self, content=b'payload'):
        return {'schema': 1, 'files': [{'name': 'runtime.tar.gz', 'size': len(content),
                'sha256': hashlib.sha256(content).hexdigest(), 'url': 'https://bucket.example/file?Signature=private'}]}

    def test_download_verified_then_idempotent_without_network(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            download.download(self.manifest(), root, lambda *a, **k: Response(b'payload'))
            download.download(self.manifest(), root, lambda *a, **k: self.fail('network should not be used'))
            self.assertEqual((root/'runtime.tar.gz').read_bytes(), b'payload')

    def test_corruption_never_installs(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):
                download.download(self.manifest(), Path(d), lambda *a, **k: Response(b'corrupt'))
            self.assertEqual(list(Path(d).iterdir()), [])

    def test_traversal_and_symlink_refused(self):
        m = self.manifest(); m['files'][0]['name'] = '../outside'
        with self.assertRaises(ValueError):
            download.validate(m)
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); (root/'runtime.tar.gz').symlink_to(root/'outside')
            with self.assertRaises(ValueError):
                download.download(self.manifest(), root, lambda *a, **k: self.fail('network should not be used'))


if __name__ == '__main__':
    unittest.main()
