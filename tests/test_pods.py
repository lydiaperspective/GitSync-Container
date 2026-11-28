import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from app import pods


class PodPathTests(unittest.TestCase):
    def test_rejects_parent_traversal_and_absolute_paths(self):
        for value in ("../outside", "/etc/passwd", "safe/../../outside", "C:\\windows"):
            with self.subTest(value=value), self.assertRaises(HTTPException):
                pods.safe_relative(value)

    def test_allows_nested_relative_file(self):
        self.assertEqual(pods.safe_relative("config/app.yaml").as_posix(), "config/app.yaml")

    def test_stack_names_are_confined_to_pods_root(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "Pods"
            root.mkdir()
            with patch.object(pods, "PODS", root):
                with self.assertRaises(HTTPException):
                    pods.stack_path("../escape", create=True)
                self.assertEqual(pods.stack_path("my-stack", create=True), root / "my-stack")


class PushWorkflowTests(unittest.TestCase):
    def test_push_takes_stack_down_then_replaces_selected_files_then_brings_it_up(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data, backups, pods_root = root / "data", root / "data" / "backups", root / "Pods"
            db_path = data / "gitsync.sqlite3"
            source = backups / "octo" / "demo" / "source"
            target = pods_root / "demo"
            source.mkdir(parents=True)
            target.mkdir(parents=True)
            data.mkdir(exist_ok=True)
            (source / "compose.yaml").write_text("services:\n  web:\n    image: example:new\n")
            (source / "app.py").write_text("new app")
            (source / ".env").write_text("SECRET=new\n")
            (source / "config").mkdir()
            (source / "config" / "local.yaml").write_text("new: value\n")
            (target / "compose.yaml").write_text("services:\n  web:\n    image: example:old\n")
            (target / "app.py").write_text("old app")
            (target / ".env").write_text("SECRET=keep\n")
            (target / "config").mkdir()
            (target / "config" / "local.yaml").write_text("local: keep\n")
            with sqlite3.connect(db_path) as con:
                con.execute("CREATE TABLE repositories(owner TEXT,name TEXT,mode TEXT)")
                con.execute("INSERT INTO repositories VALUES('octo','demo','source')")

            with patch.object(pods, "DATA", data), patch.object(pods, "BACKUPS", backups), \
                 patch.object(pods, "PODS", pods_root), patch.object(pods, "DB", db_path), \
                 patch.object(pods, "compose_command", side_effect=lambda folder, action, compose_file=None: action) as compose:
                result = pods.push_to_pods(
                    pods.PushRequest(
                        owner="octo",
                        repo="demo",
                        stack="demo",
                        selected_paths=["compose.yaml", "app.py", ".env", "config/local.yaml"],
                        exception_paths=[".env", "config/"],
                    ),
                    "admin",
                )

            self.assertEqual(result["files_pushed"], ["compose.yaml", "app.py"])
            self.assertEqual((target / "app.py").read_text(), "new app")
            self.assertIn("example:new", (target / "compose.yaml").read_text())
            self.assertEqual((target / ".env").read_text(), "SECRET=keep\n")
            self.assertEqual((target / "config" / "local.yaml").read_text(), "local: keep\n")
            self.assertEqual([call.args[1] for call in compose.call_args_list], ["down", "up"])

    def test_failed_rebuild_restores_previous_file_contents(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data, backups, pods_root = root / "data", root / "data" / "backups", root / "Pods"
            db_path = data / "gitsync.sqlite3"
            source = backups / "octo" / "demo" / "source"
            target = pods_root / "demo"
            source.mkdir(parents=True)
            target.mkdir(parents=True)
            data.mkdir(exist_ok=True)
            (source / "compose.yaml").write_text("services:\n  web:\n    image: example:new\n")
            (source / "app.py").write_text("new app")
            (target / "compose.yaml").write_text("services:\n  web:\n    image: example:old\n")
            (target / "app.py").write_text("old app")
            with sqlite3.connect(db_path) as con:
                con.execute("CREATE TABLE repositories(owner TEXT,name TEXT,mode TEXT)")
                con.execute("INSERT INTO repositories VALUES('octo','demo','source')")

            def fail_on_up(folder, action, compose_file=None):
                if action == "up":
                    raise HTTPException(502, "build failed")
                return "down"

            with patch.object(pods, "DATA", data), patch.object(pods, "BACKUPS", backups), \
                 patch.object(pods, "PODS", pods_root), patch.object(pods, "DB", db_path), \
                 patch.object(pods, "compose_command", side_effect=fail_on_up):
                with self.assertRaises(HTTPException):
                    pods.push_to_pods(
                        pods.PushRequest(owner="octo", repo="demo", stack="demo", selected_paths=["compose.yaml", "app.py"]),
                        "admin",
                    )

            self.assertEqual((target / "app.py").read_text(), "old app")
            self.assertIn("example:old", (target / "compose.yaml").read_text())


if __name__ == "__main__":
    unittest.main()
