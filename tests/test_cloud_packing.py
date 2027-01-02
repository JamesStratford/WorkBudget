import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

from workbudget.cloud.packing import PackingError, gather, looks_secret, write_archive


class Packing(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "project"
        self.write("src/main.py", b"print(1)\r\n")
        self.write("src/build.sh", b"#!/bin/sh\r\necho hi\r\n")
        self.write("src/out/big.bin", b"built")

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def git(self, *words):
        subprocess.run(["git", "-C", str(self.root), *words], check=True, capture_output=True)

    def test_a_folder_sends_what_git_keeps(self):
        self.git("init")
        self.write(".gitignore", b"out/\n")
        parcel = gather(["src"], self.root)
        self.assertEqual({"src/main.py", "src/build.sh"}, set(parcel.files))

    def test_an_ignored_folder_is_sent_when_it_is_named(self):
        self.git("init")
        self.write(".gitignore", b"out/\n")
        self.assertEqual({"src/out/big.bin"}, set(gather(["src/out"], self.root).files))

    def test_the_current_folder_keeps_its_paths(self):
        self.assertIn("src/main.py", gather(["."], self.root).files)

    def test_a_path_from_elsewhere_lands_under_its_own_name(self):
        outside = self.root.parent / "other"
        outside.mkdir()
        (outside / "a.txt").write_text("a")
        self.assertEqual({"other/a.txt"}, set(gather(["../other"], self.root).files))

    def test_secrets_in_a_folder_are_left_out_and_named(self):
        for name in (".env", "deploy.key", ".env.example"):
            self.write(f"src/{name}", b"x")
        parcel = gather(["src"], self.root)
        self.assertEqual({"src/.env", "src/deploy.key"}, set(parcel.left_out))
        self.assertIn("src/.env.example", parcel.files)

    def test_a_secret_named_outright_is_refused(self):
        self.write(".env", b"x")
        with self.assertRaises(PackingError):
            gather([".env"], self.root)

    def test_common_secret_names(self):
        for name in ("ID_RSA", "credentials.json", "server.PEM", ".env.local", ".npmrc"):
            self.assertTrue(looks_secret(name), name)
        for name in ("id_rsa.pub", "keyboard.py", "environment.toml", "monkey.png"):
            self.assertFalse(looks_secret(name), name)

    def test_a_missing_path_is_refused(self):
        with self.assertRaises(PackingError):
            gather(["nowhere"], self.root)

    def test_scripts_can_run_on_linux_and_other_files_are_untouched(self):
        archive = self.root / "files.tar"
        write_archive(gather(["src"], self.root), archive)
        with tarfile.open(archive) as opened:
            script = opened.getmember("src/build.sh")
            self.assertEqual(0o755, script.mode)
            self.assertEqual(b"#!/bin/sh\necho hi\n", opened.extractfile(script).read())
            self.assertEqual(b"print(1)\r\n", opened.extractfile("src/main.py").read())


if __name__ == "__main__":
    unittest.main()
