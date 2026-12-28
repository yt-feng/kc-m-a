"""Exercise private restore, recovery, validation and write/readback without accounts."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from mna_case_reports.case_selection import discovery_cutoff, recent_weekly_workbooks
from scripts import private_batch as batch


class BatchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        previous = Path.cwd()
        os.chdir(tmp.name)
        self.addCleanup(os.chdir, previous)
        self.temp = Path.cwd() / "runner"
        self.temp.mkdir()
        batch.SOURCE.mkdir()
        env = patch.dict(os.environ, {
            "RUNNER_TEMP": str(self.temp), "GITHUB_RUN_ID": "123",
            "GITHUB_OUTPUT": str(self.temp / "output.txt"), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
            "GIT_COMMITTER_NAME": "fixture", "GIT_AUTHOR_NAME": "fixture",
            "GIT_AUTHOR_EMAIL": "writer@example.invalid", "GIT_COMMITTER_EMAIL": "writer@example.invalid",
        })
        env.start()
        self.addCleanup(env.stop)

    def test_restore_only_allowed_documents(self):
        source = batch.SOURCE / "outputs"
        source.mkdir()
        (source / "old.xlsx").write_bytes(b"table")
        (source / "unsafe.py").write_text("raise AssertionError")
        batch.restore("reports")
        self.assertEqual(Path("outputs/old.xlsx").read_bytes(), b"table")
        self.assertFalse(Path("outputs/unsafe.py").exists())

    def test_path_guard(self):
        for value in ("../bad.docx", ".git/entry.json", "/bad.xlsx", "data/not_allowed.py", ".env"):
            with self.assertRaises(ValueError):
                batch.checked_path(Path("."), Path(value))
        (batch.SOURCE / "outputs").symlink_to(self.temp, target_is_directory=True)
        with self.assertRaises(ValueError):
            batch.restore("tables")

    @patch.dict(os.environ, {"START_DATE": "2025-01-03", "END_DATE": "2025-01-10", "REQUIRE_CHECKPOINT": "true"})
    def test_exact_window_requires_saved_data(self):
        with self.assertRaises(ValueError):
            batch.table_args()
        inputs = batch.SOURCE / "inputs"
        inputs.mkdir()
        source = inputs / "20250103T050000_20250110T050000.raw.json"
        source.write_text('[{"title":"fixture"}]')
        args = batch.table_args()
        self.assertEqual(args[args.index("--raw-json") + 1], str(source))
        with patch.dict(os.environ, {"START_DATE": "2025-01-04"}):
            with self.assertRaises(ValueError):
                batch.table_args()

    @patch.dict(os.environ, {"WINDOW_END": "2025-01-10"})
    def test_discovery_cutoff_and_workbook_order(self):
        self.assertEqual(discovery_cutoff().isoformat(), "2025-01-10T05:00:00+08:00")
        for end in ("20250103", "20250110", "20250117"):
            Path("并购案例一览_fixture_" + end + ".xlsx").touch()
        self.assertEqual([p.stem.rsplit("_", 1)[1] for p in recent_weekly_workbooks(Path("."))],
                         ["20250110", "20250103"])
        with patch.dict(os.environ, {"WINDOW_END": "2025-01-12"}):
            with self.assertRaises(ValueError):
                discovery_cutoff()

    def test_private_output_not_logged_on_failure(self):
        captured = io.StringIO()
        with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
            with self.assertRaisesRegex(RuntimeError, "credit unavailable") as exc:
                batch.quiet_run(["-c", "raise SystemExit('not-for-log InsufficientBalance')"], "Request")
        self.assertNotIn("not-for-log", captured.getvalue() + str(exc.exception))

    def test_only_current_validated_files(self):
        root = Path("case_reports")
        root.mkdir()
        (root / "existing.docx").write_bytes(b"existing")
        def generate(mode, before):
            self.assertIn(str(root / "existing.docx"), before)
            (root / "current.docx").write_bytes(b"new")
            return [str(root / "current.docx")]
        with patch.object(batch, "reports", side_effect=generate):
            batch.stage("reports")
        self.assertTrue((self.temp / "outgoing/case_reports/current.docx").is_file())
        self.assertFalse((self.temp / "outgoing/case_reports/existing.docx").exists())

    def test_interrupted_files_are_not_deliveries(self):
        def fail(mode, before):
            Path("case_reports").mkdir()
            Path("case_reports/partial.docx").write_bytes(b"pending")
            raise RuntimeError("fixture")
        with patch.object(batch, "reports", side_effect=fail):
            with self.assertRaises(RuntimeError):
                batch.stage("reports")
        self.assertFalse((self.temp / "outgoing/case_reports").exists())
        self.assertTrue((self.temp / "outgoing/pending/123/case_reports/partial.docx").exists())
        self.assertIn("staged=true", (self.temp / "output.txt").read_text())

    @patch.dict(os.environ, {"PROGRESS_MANIFEST": "case_reports/_manifests/../data_progress.json"})
    def test_untrusted_manifest_path(self):
        with self.assertRaises(ValueError):
            batch.review(True)

    @patch("time.sleep")
    def test_remote_readback_concurrent_change_and_second_attempt(self, sleep):
        def run(*args):
            return subprocess.run(["git", *args], check=True, capture_output=True).stdout

        run("init", "--bare", "-b", "main", "origin.git")
        origin = (Path.cwd() / "origin.git").as_uri()
        run("clone", origin, "author")
        Path("author/base").write_text("base")
        run("-C", "author", "add", "base")
        run("-C", "author", "commit", "-m", "seed")
        run("-C", "author", "push", "origin", "HEAD:main")
        run("clone", "--depth=1", origin, str(batch.STORE))
        Path("author/sibling").write_text("concurrent")
        run("-C", "author", "add", "sibling")
        run("-C", "author", "commit", "-m", "update")
        run("-C", "author", "push", "origin", "HEAD:main")
        out = self.temp / "outgoing/outputs"
        out.mkdir(parents=True)
        (out / "table.xlsx").write_bytes(b"fixture")
        batch.commit()
        batch.commit()
        self.assertEqual(run("--git-dir=origin.git", "show", "main:outputs/table.xlsx"), b"fixture")
        self.assertEqual(run("--git-dir=origin.git", "show", "main:sibling"), b"concurrent")
        self.assertEqual(int(run("--git-dir=origin.git", "rev-list", "--count", "main")), 3)


if __name__ == "__main__":
    unittest.main()
