"""Use only disposable local repositories. No Telegram, Gemini or GitHub access."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from briefing import __main__ as app


class StateSyncTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.enterContext(patch.object(app, "ROOT", self.root))
        self.path = ".state/briefing-power.json"
        self.journal = app.Journal(self.root / self.path, persist=True)

    def run_mocked(self, rejection, failure=None):
        pushes = []

        def fake(command, **kwargs):
            code, output = 0, b"refs/heads/main\n"
            if command[1] == "push":
                pushes.append(command)
                code, output = 1, rejection
            elif command[1] == failure:
                code = 1
            return subprocess.CompletedProcess(command, code, output, b"private-token")

        with patch.object(subprocess, "run", side_effect=fake), self.assertRaises(app.ServiceError) as error:
            self.journal.save()
        self.assertNotIn("private-token", str(error.exception))
        return pushes

    def test_no_retry_on_permission_denied(self):
        self.assertEqual(len(self.run_mocked(b"private-token: 403 Forbidden")), 1)

    def test_no_retry_on_same_file_change_or_divergence(self):
        for stage in ("diff", "merge-base", "fetch"):
            with self.subTest(stage=stage):
                self.assertEqual(len(self.run_mocked(b"!\tHEAD:main\t[rejected] (fetch first)\n", stage)), 1)

    def test_only_one_retry_on_repeated_race(self):
        pushes = self.run_mocked(b"!\tHEAD:refs/heads/main\t[rejected] (non-fast-forward)\n")
        self.assertEqual(len(pushes), 2)
        self.assertEqual(pushes[0], pushes[1])
        self.assertFalse(any(arg.startswith(("--force", "+")) for arg in pushes[0]))

    @unittest.skipUnless(shutil.which("git"), "git is required for local shallow clone")
    def test_shallow_clone_preserves_other_jobs_and_refuses_same_file_conflicts(self):
        upstream = self.root / "upstream.git"
        other = self.root / "other"
        other.mkdir()

        def git(where, *args):
            result = subprocess.run(["git", "-c", "user.name=bot", "-c", "user.email=bot@example.com",
                                     *args], cwd=where, capture_output=True)
            if result.returncode and b"NtCreateDirectoryObject" in result.stderr:
                self.skipTest("Git for Windows cannot start its local transport in this sandbox")
            self.assertEqual(result.returncode, 0, args[0])
            return result.stdout.strip()

        git(self.root, "init", "--bare", "-b", "main", str(upstream))
        git(other, "init", "-b", "main")
        git(other, "remote", "add", "origin", str(upstream))
        git(other, "commit", "--allow-empty", "-m", "initial")
        git(other, "push", "origin", "main")
        checkout = self.root / "runner"
        git(self.root, "clone", "--no-local", "--depth=1", str(upstream), str(checkout))

        def external_update(path):
            app.write_json(other / path, {"other": True})
            git(other, "add", path)
            git(other, "commit", "-m", "external")
            git(other, "push", "origin", "main")

        with patch.object(app, "ROOT", checkout):
            journal = app.Journal(checkout / self.path, persist=True)
            external_update(".state/high60.json")
            journal.save()
            git(other, "pull", "--ff-only", "origin", "main")
            self.assertEqual(app.read_json(other / self.path), journal.data)
            self.assertTrue(app.read_json(other / ".state/high60.json")["other"])
            external_update(self.path)
            journal.data["articles"]["foo"] = "2026-12-14"
            with self.assertRaisesRegex(app.ServiceError, "동일 발송 이력"):
                journal.save()
            self.assertEqual(git(other, "rev-parse", "HEAD"), git(upstream, "rev-parse", "HEAD"))
