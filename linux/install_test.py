"""Run the real installer against a throwaway home folder."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

INSTALL = Path(__file__).resolve().parent / "install.sh"
LINE = 'export PATH="{home}/.local/bin:$PATH"'


def has_window():
    result = subprocess.run(
        ["python3", "-c", "from PySide6.QtWidgets import QApplication"],
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


@unittest.skipUnless(shutil.which("mpv") and has_window(), "needs mpv and PySide6 already installed")
class InstallTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.home = Path(self.folder.name) / "home"
        self.home.mkdir()

    def tearDown(self):
        self.folder.cleanup()

    def install(self, extra_path=None):
        env = {key: value for key, value in os.environ.items() if key not in ("PREFIX",)}
        env["HOME"] = str(self.home)
        if extra_path:
            env["PATH"] = f"{extra_path}{os.pathsep}{env['PATH']}"
        return subprocess.run(
            ["sh", str(INSTALL)],
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )

    def pipe(self, script, stubs, cwd=None):
        """Run the script the way the README does: on sh's standard input."""
        env = {key: value for key, value in os.environ.items() if key != "PREFIX"}
        env.update(HOME=str(self.home), PATH=f"{stubs}{os.pathsep}{env['PATH']}")
        return subprocess.run(
            ["sh"], input=script, env=env, cwd=cwd, text=True, capture_output=True, timeout=60, check=False
        )

    def stubs(self, **scripts):
        folder = Path(self.folder.name) / "stubs"
        folder.mkdir()
        for name, body in scripts.items():
            (folder / name).write_text("#!/bin/sh\n" + textwrap.dedent(body))
            (folder / name).chmod(0o755)
        return folder

    def test_a_script_cut_off_anywhere_does_nothing(self):
        stubs = self.stubs(curl="touch $HOME/ran; exit 1", sudo="touch $HOME/ran; exit 1")
        script = INSTALL.read_text()
        for share in (0.2, 0.4, 0.6, 0.8, 0.99):
            with self.subTest(share=share):
                self.pipe(script[: int(len(script) * share)], stubs)
                self.assertEqual(list(self.home.iterdir()), [])

    def test_a_failed_download_installs_nothing_and_says_so(self):
        # What a broken connection leaves: an error, and half an archive.
        for body in ("exit 22", 'while [ "$1" != -o ]; do shift; done; echo half > "$2"'):
            with self.subTest(body=body):
                stubs = self.stubs(curl=body)
                result = self.pipe(INSTALL.read_text(), stubs)
                shutil.rmtree(stubs)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("did not download", result.stdout)
                self.assertEqual(list(self.home.iterdir()), [])

    def test_piped_it_ignores_a_vela_in_the_current_folder(self):
        planted = Path(self.folder.name) / "planted"
        (planted / "vela").mkdir(parents=True)
        (planted / "vela" / "__main__.py").write_text("")
        (planted / "sh").write_text("")
        result = self.pipe(INSTALL.read_text(), self.stubs(curl="exit 22"), cwd=planted)
        self.assertIn("did not download", result.stdout)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_an_update_removes_modules_the_new_version_dropped(self):
        old = self.home / ".local/opt/vela"
        old.mkdir(parents=True)
        (old / "desk.py").write_text("")
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((old / "desk.py").exists())
        self.assertTrue((old / "text.py").is_file())

    def test_a_linked_install_folder_is_left_alone(self):
        checkout = Path(self.folder.name) / "checkout"
        checkout.mkdir()
        (checkout / "mine.py").write_text("")
        (self.home / ".local/opt").mkdir(parents=True)
        (self.home / ".local/opt/vela").symlink_to(checkout)
        self.assertEqual(self.install().returncode, 1)
        self.assertTrue((checkout / "mine.py").exists())

    def line(self):
        return LINE.format(home=self.home)

    def test_installs_into_the_home_folder(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        launcher = self.home / ".local/bin/vela"
        self.assertTrue(os.access(launcher, os.X_OK))
        self.assertTrue((self.home / ".local/opt/vela/gui.py").is_file())
        desktop = (self.home / ".local/share/applications/vela.desktop").read_text()
        self.assertNotIn("__PREFIX__", desktop)

    def test_without_shell_files_only_a_profile_is_written(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.home / ".bashrc").exists())
        self.assertFalse((self.home / ".zshrc").exists())
        self.assertIn(self.line(), (self.home / ".profile").read_text())

    def test_existing_shell_files_get_the_path_once(self):
        (self.home / ".bashrc").write_text("# mine\n")
        (self.home / ".zshrc").write_text("# mine\n")
        for _ in range(2):
            result = self.install()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for name in (".bashrc", ".zshrc"):
            text = (self.home / name).read_text()
            self.assertTrue(text.startswith("# mine\n"))
            self.assertEqual(text.count(self.line()), 1, name)
        self.assertFalse((self.home / ".profile").exists())

    def test_pip_refusal_explains_what_to_do(self):
        stubs = Path(self.folder.name) / "stubs"
        stubs.mkdir()
        real_python = shutil.which("python3")
        scripts = {
            # No PySide6, and pip refuses like on Arch.
            "python3": f"""
                if [ "$1" = "-c" ]; then exit 1; fi
                if [ "$1" = "-m" ] && [ "$2" = "pip" ]; then
                  echo "error: externally-managed-environment" >&2
                  exit 1
                fi
                exec {real_python} "$@"
            """,
            # The package manager step fails too (say the password was refused).
            "sudo": "exit 1",
        }
        for name, body in scripts.items():
            path = stubs / name
            path.write_text("#!/bin/sh\n" + textwrap.dedent(body))
            path.chmod(0o755)
        result = self.install(extra_path=stubs)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("could not add PySide6 with pip", result.stdout)
        self.assertIn("sudo pacman -S pyside6", result.stdout)
        self.assertFalse((self.home / ".local/bin/vela").exists())


if __name__ == "__main__":
    unittest.main()
