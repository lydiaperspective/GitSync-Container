import io
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from app import main


class RepoValidationTests(unittest.TestCase):
    def test_normalizes_repository_url(self):
        self.assertEqual(main.RepoIn(url="https://github.com/octo/demo.git").url, "octo/demo")
        self.assertEqual(main.RepoIn(url="octo/demo/").url, "octo/demo")

    def test_rejects_non_github_and_path_traversal_names(self):
        for value in ("https://gitlab.com/octo/demo", "../demo", "octo/../secret", "octo"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                main.RepoIn(url=value)


class SyncToggleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_data, self.old_backups, self.old_db = main.DATA, main.BACKUPS, main.DB
        root = Path(self.temp.name)
        main.DATA, main.BACKUPS, main.DB = root, root / "backups", root / "gitsync.sqlite3"
        main.init_db()
        with main.db() as con:
            cur = con.execute(
                """INSERT INTO repositories(owner,name,sync_source,sync_release,created_at)
                   VALUES('octo','demo',1,0,?)""",
                (main.utcnow(),),
            )
            self.repo_id = cur.lastrowid

    def tearDown(self):
        main.DATA, main.BACKUPS, main.DB = self.old_data, self.old_backups, self.old_db
        self.temp.cleanup()

    def test_sync_all_with_releases_disabled_queues_repository_only(self):
        with patch.object(main, "queue_sync") as queue:
            result = main.trigger_sync(self.repo_id, "all")
        self.assertEqual(result, {"queued": ["repository"]})
        queue.assert_called_once_with(self.repo_id, "repository")

    def test_explicit_release_sync_is_rejected_when_disabled(self):
        with patch.object(main, "queue_sync") as queue:
            with self.assertRaises(HTTPException) as raised:
                main.trigger_sync(self.repo_id, "release")
        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn("Release syncing is disabled", raised.exception.detail)
        queue.assert_not_called()

    def test_sync_all_with_both_types_disabled_returns_clear_error(self):
        with main.db() as con:
            con.execute("UPDATE repositories SET sync_source=0,sync_release=0 WHERE id=?", (self.repo_id,))
        with patch.object(main, "queue_sync") as queue:
            with self.assertRaises(HTTPException) as raised:
                main.trigger_sync(self.repo_id, "all")
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(raised.exception.detail, "Both sync types are disabled")
        queue.assert_not_called()

    def test_repository_sync_can_run_when_release_sync_is_disabled(self):
        with patch.object(main, "queue_sync") as queue:
            result = main.trigger_sync(self.repo_id, "repository")
        self.assertEqual(result, {"queued": ["repository"]})
        queue.assert_called_once_with(self.repo_id, "repository")


class FilesystemSafetyTests(unittest.TestCase):
    def test_atomic_replace_keeps_old_directory_until_stage_is_ready(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            current, staged = root / "current", root / "staged"
            current.mkdir(); (current / "old").write_text("old")
            staged.mkdir(); (staged / "new").write_text("new")
            main.safe_replace(staged, current)
            self.assertFalse((current / "old").exists())
            self.assertEqual((current / "new").read_text(), "new")
            self.assertFalse((root / "current.previous").exists())

    def test_source_archive_extracts_folder_without_retaining_zip(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old = root / "source"
            old.mkdir(); (old / "old.txt").write_text("old")
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("octo-demo-main/README.md", "hello")
            class Response:
                content = buf.getvalue()
            repo = {"owner": "octo", "name": "demo"}
            with patch.object(main, "request", return_value=Response()):
                main.sync_source(repo, old)
            self.assertEqual((old / "README.md").read_text(), "hello")
            self.assertFalse((old / "old.txt").exists())
            self.assertEqual(list(root.iterdir()), [old])

    def test_unsafe_source_archive_preserves_existing_backup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old = root / "source"
            old.mkdir(); (old / "keep.txt").write_text("safe")
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("repo-main/../../escape.txt", "bad")
            class Response:
                content = buf.getvalue()
            with patch.object(main, "request", return_value=Response()):
                with self.assertRaisesRegex(RuntimeError, "unsafe path"):
                    main.sync_source({"owner": "octo", "name": "demo"}, old)
            self.assertEqual((old / "keep.txt").read_text(), "safe")
            self.assertFalse((root.parent / "escape.txt").exists())

    def test_failed_release_asset_download_does_not_replace_previous_assets(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "latest"
            root.mkdir(parents=True); (root / "previous.bin").write_bytes(b"previous")
            class Response:
                def __init__(self, data): self._data = data
                def json(self): return self._data
                @property
                def content(self): return self._data
            metadata = Response({"tag_name": "v2", "assets": [
                {"name": "first.bin", "browser_download_url": "https://asset/1", "size": 3},
                {"name": "second.bin", "browser_download_url": "https://asset/2", "size": 4},
            ]})
            def fake_request(url):
                if url.endswith("/releases/latest"): return metadata
                if url.endswith("/1"): return Response(b"new")
                raise RuntimeError("network disconnected")
            with patch.object(main, "request", side_effect=fake_request):
                with self.assertRaisesRegex(RuntimeError, "network disconnected"):
                    main.sync_release({"owner": "octo", "name": "demo"}, root)
            self.assertEqual((root / "previous.bin").read_bytes(), b"previous")
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["previous.bin"])


if __name__ == "__main__":
    unittest.main()
