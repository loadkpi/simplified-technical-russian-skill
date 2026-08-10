import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import utr_lint


class MainTest(unittest.TestCase):
    def test_missing_file_returns_read_error(self):
        stderr = io.StringIO()
        stdout = io.StringIO()

        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
            result = utr_lint.main(["missing-file.md", "--fail-on", "never"])

        self.assertEqual(result, 2)
        self.assertIn("Файл не прочитан", stderr.getvalue())

    @unittest.skipIf(os.name != "posix" or os.geteuid() == 0,
                     "нужны права POSIX и запуск не от root")
    def test_unreadable_directory_returns_read_error(self):
        root = tempfile.mkdtemp()
        closed = os.path.join(root, "closed")
        os.mkdir(closed)
        with open(os.path.join(closed, "doc.md"), "w", encoding="utf-8") as handle:
            handle.write("Текст.\n")
        os.chmod(closed, 0o000)
        try:
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
                result = utr_lint.main([root, "--fail-on", "never"])
            self.assertEqual(result, 2)
            self.assertIn("Каталог не прочитан", stderr.getvalue())
        finally:
            os.chmod(closed, 0o755)
            shutil.rmtree(root)

    def test_walk_error_returns_read_error(self):
        def fail_walk(path, onerror):
            onerror(PermissionError(13, "Permission denied", path))
            return []

        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as root:
            with mock.patch.object(utr_lint.os, "walk", side_effect=fail_walk):
                with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
                    result = utr_lint.main([root, "--fail-on", "never"])

        self.assertEqual(result, 2)
        self.assertIn("Каталог не прочитан", stderr.getvalue())
        self.assertIn(root, stderr.getvalue())

    def test_readable_file_returns_success(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", encoding="utf-8") as handle:
            handle.write("Проверьте файл.\n")
            handle.flush()
            with contextlib.redirect_stdout(io.StringIO()):
                result = utr_lint.main([handle.name])

        self.assertEqual(result, 0)


if __name__ == "__main__":
    unittest.main()
