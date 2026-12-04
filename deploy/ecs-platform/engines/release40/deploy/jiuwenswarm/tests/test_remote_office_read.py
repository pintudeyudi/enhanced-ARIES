"""Real LOCAL and SANDBOX Office reads in two image8 containers; no model/cloud.

Reuse the existing native-provider/guest-worker fixture. The Agent deliberately
has different bytes at the same path, so a local-file fallback cannot pass.
"""
import copy
from pathlib import Path
import shutil
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_remote_native_tools import NativeRemoteTests
from openjiuwen.core.sys_operation import SysOperation, SysOperationCard, OperationMode
from openjiuwen.core.sys_operation.config import LocalWorkConfig
from openjiuwen.harness.tools.filesystem import ReadFileTool, _FILE_READ_REGISTRY
from jiuwenswarm.agents.harness.flash.tools.flash_read_tool import FlashReadFileTool


def make_documents(root):
    from docx import Document
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as SheetImage
    from pptx import Presentation
    from pptx.util import Inches
    from PIL import Image
    root.mkdir(parents=True, exist_ok=True)
    image = root / 'picture.png'
    Image.new('RGB', (8, 8), 'red').save(image)
    doc = Document()
    doc.add_heading('Actual guest document', 0)
    doc.add_paragraph('Office body | original Unicode 内容')
    table = doc.add_table(rows=2, cols=2)
    for row, values in zip(table.rows, [('column|one', 'two'), ('value', '42')]):
        for cell, value in zip(row.cells, values):
            cell.text = value
    doc.add_picture(str(image))
    doc.save(root / 'sample.docx')
    book = Workbook()
    sheet = book.active
    sheet.title = 'Actual guest sheet'
    sheet.append(['column|one', 'two'])
    sheet.append(['original 内容', 42])
    sheet.add_image(SheetImage(image), 'D1')
    book.save(root / 'sample.xlsx')
    book.close()
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(0, 0, Inches(4), Inches(1)).text = 'Actual guest slide 内容'
    slide.shapes.add_picture(str(image), 0, Inches(2))
    deck.save(root / 'sample.pptx')
    Document().save(root / 'empty.docx')
    (root / 'corrupt.docx').write_bytes(b'not an Office container')
    # A small genuine PDF avoids adding a fixture dependency to the native image.
    content = b'BT /F1 16 Tf 30 50 Td (Actual guest PDF) Tj ET'
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>',
               b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
               b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 100] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
               b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
               b'<< /Length ' + str(len(content)).encode() + b' >>\nstream\n' + content + b'\nendstream']
    pdf = bytearray(b'%PDF-1.4\n')
    offsets = [0]
    for index, body in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(str(index).encode() + b' 0 obj\n' + body + b'\nendobj\n')
    xref = len(pdf)
    pdf.extend(b'xref\n0 6\n0000000000 65535 f \n')
    for offset in offsets[1:]:
        pdf.extend(f'{offset:010d} 00000 n \n'.encode())
    pdf.extend(f'trailer << /Size 6 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode())
    (root / 'sample.pdf').write_bytes(pdf)


class OfficeReadTests(NativeRemoteTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.expected = self.work / 'local-baseline'
        make_documents(self.expected)
        self.local = SysOperation(SysOperationCard(id='local-' + self.sid, mode=OperationMode.LOCAL,
                                                   work_config=LocalWorkConfig(restrict_to_sandbox=False)))
        for source in self.expected.iterdir():
            result = await self.op.fs().write_file(str(self.work / source.name), source.read_bytes(), mode='bytes')
            self.assertEqual(result.code, 0, result.message)

    async def test_office_renderers_use_guest_bytes_and_preserve_local_output(self):
        for cls in (ReadFileTool, FlashReadFileTool):
            for extension in ('docx', 'xlsx', 'pptx', 'pdf'):
                with self.subTest(tool=cls.__name__, format=extension):
                    path = self.work / ('sample.' + extension)
                    # Larger than either native size check; only the guest copy is valid.
                    with path.open('wb') as stream:
                        stream.truncate(ReadFileTool.MAX_OFFICE_DOC_SIZE_BYTES + 1)
                    remote, local = cls(self.op, language='en'), cls(self.local, language='en')
                    inputs = {'file_path': str(path)}
                    unchanged = copy.deepcopy(inputs)
                    actual = await remote.invoke(inputs, tool_call_id='office-' + extension)
                    expected = await local.invoke({'file_path': str(self.expected / path.name)})
                    self.assertTrue(actual.success, actual.error)
                    self.assertTrue(expected.success, expected.error)
                    self.assertEqual(actual.data['content'], expected.data['content'])
                    self.assertEqual(actual.data['line_count'], expected.data['line_count'])
                    self.assertEqual(inputs, unchanged)
                    self.assertEqual(remote.card.input_params, local.card.input_params)
                    if extension != 'pdf':
                        self.assertIn('嵌入图片', actual.data['content'])
                        state = _FILE_READ_REGISTRY[str(path)]
                        self.assertNotIn('嵌入图片', state.content)
                        self.assertIn('Actual guest', state.content)
                        self.assertEqual((state.mtime_ns, state.size_bytes), (0, 0))
        reads = [event[2] for event in self.events if event[0] == 'bridge' and
                 event[2].get('operation') == {'kind': 'fs', 'method': 'read_file'}]
        self.assertTrue(reads)
        self.assertTrue(all(row['params']['mode'] == 'bytes' for row in reads))

    async def test_office_flash_multi_ignores_agent_shadow_metadata(self):
        paths = [self.work / ('sample.' + ext) for ext in ('docx', 'xlsx', 'pptx')]
        for path in paths:
            with path.open('wb') as stream:
                stream.truncate(ReadFileTool.MAX_OFFICE_DOC_SIZE_BYTES + 1)
        result = await FlashReadFileTool(self.op, language='en').invoke({'file_paths': list(map(str, paths))})
        self.assertTrue(result.success, result.error)
        self.assertEqual((result.data['total'], result.data['succeeded'], result.data['failed']), (3, 3, 0))
        for row in result.data['files']:
            self.assertIn('Actual guest', row['content'])
            self.assertIn('嵌入图片', row['content'])

    async def test_office_errors_and_limits_keep_native_contract(self):
        for cls in (ReadFileTool, FlashReadFileTool):
            for name in ('empty.docx', 'corrupt.docx', 'legacy.doc', 'legacy.xls', 'legacy.ppt'):
                with self.subTest(tool=cls.__name__, file=name):
                    actual = await cls(self.op, language='en').invoke({'file_path': str(self.work / name)})
                    expected = await cls(self.local, language='en').invoke({'file_path': str(self.expected / name)})
                    self.assertEqual(actual.success, expected.success)
                    if name == 'corrupt.docx':
                        # python-docx reports path and BytesIO failures differently.
                        self.assertEqual(actual.error.split('Details:', 1)[0], expected.error.split('Details:', 1)[0])
                        self.assertIn('the file is not a valid Office (binary) document or is corrupt.', actual.error)
                        self.assertTrue(actual.error.split('Details:', 1)[1].strip())
                    else:
                        self.assertEqual(actual.error, expected.error)
                    if actual.success:
                        self.assertEqual(actual.data['content'], expected.data['content'])
            missing = self.work / 'missing.docx'
            shutil.copyfile(self.expected / 'sample.docx', missing)
            result = await cls(self.op, language='en').invoke({'file_path': str(missing)})
            self.assertFalse(result.success, 'Agent-local document substituted for missing guest file')
            maximum = ReadFileTool.MAX_OFFICE_DOC_SIZE_BYTES
            self.assertEqual(maximum, 10 * 1024 * 1024)
            await self.command(f'truncate -s {maximum + 1} {self.work}/oversized.docx')
            with (self.expected / 'oversized.docx').open('wb') as stream:
                stream.truncate(maximum + 1)
            actual = await cls(self.op, language='en').invoke({'file_path': str(self.work / 'oversized.docx')})
            expected = await cls(self.local, language='en').invoke({'file_path': str(self.expected / 'oversized.docx')})
            self.assertFalse(actual.success)
            self.assertEqual(actual.error, expected.error)
            self.assertIn('maximum allowed size (10 MB)', actual.error)
            limited = cls(self.op, language='en')
            limited.MAX_TOKENS = 1
            result = await limited.invoke({'file_path': str(self.work / 'sample.docx')})
            self.assertFalse(result.success)
            self.assertIn('maximum allowed tokens (1)', result.error)


def load_tests(loader, tests, pattern):
    names = [name for name in OfficeReadTests.__dict__ if name.startswith('test_office_')]
    return unittest.TestSuite(OfficeReadTests(name) for name in sorted(names))


if __name__ == '__main__':
    unittest.main()
