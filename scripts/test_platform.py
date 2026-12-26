"""The CLI's store works on Windows and POSIX alike. This file needs no git or POSIX tool, so it runs on both."""
import ast
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from qp import osfs, store

SCRIPTS = Path(__file__).resolve().parent
POSIX_MODULES = {"fcntl", "grp", "posix", "pwd", "resource", "termios"}
POSIX_NAMES = {"O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK", "getuid", "geteuid", "fchmod", "fork", "st_uid"}
TITLE = "Señal → 計画"


class PortableStore(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        for name in ("home", "tmp", "project"):
            (self.root / name).mkdir()
        home = str(self.root / "home")
        self.env = dict(os.environ, HOME=home, USERPROFILE=home, TMPDIR=str(self.root / "tmp"))

    def start(self, command):
        return subprocess.Popen([sys.executable, "-B", str(SCRIPTS / "plan.py"), command], cwd=self.root / "project",
                                env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def finish(self, process, data, prefix=b""):
        out, err = process.communicate(prefix + json.dumps(data, ensure_ascii=False).encode(), timeout=60)
        self.assertTrue(out, err.decode(errors="replace"))
        return json.loads(out.decode("utf-8"))

    def call(self, command, prefix=b"", **data):
        result = self.finish(self.start(command), data, prefix)
        self.assertTrue(result["ok"], result)
        return result

    def init(self, key):
        return self.call("init", key=key, title=TITLE, spec={"outcome": TITLE})

    def test_a_plan_is_created_read_and_rendered_in_utf8(self):
        created = self.init("sample")
        self.assertEqual(created["storage"], "persistent", created)
        path = Path(created["path"])
        self.assertTrue(path.is_relative_to(self.root / "home"), path)
        self.assertIn(TITLE.encode(), (path / "spec.md").read_bytes())
        self.assertNotIn(b"\r\n", (path / "plan.json").read_bytes())
        self.assertEqual([plan["key"] for plan in self.call("resume", prefix=b"\xef\xbb\xbf")["plans"]], ["sample"])
        self.call("revise", key="sample", spec={"outcome": "Otro"}, reason="Cambió")
        self.assertEqual([entry.name for entry in path.iterdir() if entry.name.startswith("tmp")], [])

    def test_concurrent_writers_lose_no_update(self):
        path = Path(self.init("sample")["path"]) / "plan.json"
        before = json.loads(path.read_text(encoding="utf-8"))["revision"]
        writers = [self.start("revise") for _ in range(6)]
        for number, process in enumerate(writers):
            process.stdin.write(json.dumps({"key": "sample", "spec": {"outcome": f"Outcome {number}"},
                                            "reason": f"Writer {number}"}).encode())
            process.stdin.close()
            process.stdin = None
        for process in writers:
            out, err = process.communicate(timeout=60)
            self.assertTrue(json.loads(out)["ok"], (out, err))
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["revision"], before + 6)

    def test_gc_deletes_an_expired_plan(self):
        path = Path(self.init("old")["path"])
        document = json.loads((path / "plan.json").read_text(encoding="utf-8"))
        document["updated_at"] = (datetime.now(UTC) - timedelta(days=40)).isoformat()
        (path / "plan.json").write_text(json.dumps(document), encoding="utf-8")
        self.call("gc")
        self.assertFalse(path.exists())

    def test_a_held_lock_refuses_a_writer_that_does_not_wait_and_frees_on_exit(self):
        path = self.root / ".lock"
        with store.file_lock(path, write=True):
            began = time.monotonic()
            with self.assertRaises(BlockingIOError):
                with store.file_lock(path, write=True, wait=False):
                    pass
            self.assertLess(time.monotonic() - began, 1)
        with store.file_lock(path, write=True, wait=False):
            pass

    def test_readers_share_a_lock_that_shuts_a_writer_out(self):
        path = self.root / ".lock"
        with store.file_lock(path, write=True):
            pass
        with store.file_lock(path, write=False), store.file_lock(path, write=False, wait=False):
            with self.assertRaises(BlockingIOError):
                with store.file_lock(path, write=True, wait=False):
                    pass

    def test_the_temp_root_follows_tmpdir(self):
        code = "from qp import osfs; print(osfs.temp_root().parent)"
        out = subprocess.run([sys.executable, "-B", "-c", code], cwd=SCRIPTS, env=self.env, capture_output=True, check=True)
        self.assertEqual(Path(out.stdout.decode().strip()), self.root / "tmp")


class PlatformBoundary(unittest.TestCase):
    def test_only_osfs_uses_posix_only_names(self):
        for path in [SCRIPTS / "plan.py", *sorted((SCRIPTS / "qp").glob("*.py"))]:
            if path.name == Path(osfs.__file__).name:
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), str(path))):
                names = set()
                if isinstance(node, ast.Import):
                    names = {alias.name for alias in node.names} & POSIX_MODULES
                elif isinstance(node, ast.ImportFrom):
                    names = {node.module} & POSIX_MODULES
                elif isinstance(node, ast.Attribute):
                    names = {node.attr} & POSIX_NAMES
                self.assertFalse(names, f"{path.name}:{getattr(node, 'lineno', 0)} belongs in qp/osfs.py")


if __name__ == "__main__":
    unittest.main()
