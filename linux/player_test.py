"""Check that mpv accepts Vela's options, and how play() picks https or http."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / "vela"))

import player


def gone(pid, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return True
        except OSError:
            return True
        time.sleep(0.05)
    return False


class PlayerOptionsTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("mpv"), "mpv is not installed")
    def test_mpv_accepts_playback_options(self):
        with tempfile.TemporaryDirectory() as folder:
            socket_path = str(Path(folder) / "player.sock")
            with patch.object(player, "_runtime_socket", return_value=socket_path):
                with patch.object(player.subprocess, "Popen") as popen:
                    radio = player.Player()
                    radio._start("https://example.invalid/stream")
                    command = popen.call_args.args[0]
                    radio._lifeline.close()

        self.assertEqual(command[-2:], ["--", "https://example.invalid/stream"])
        result = subprocess.run(
            [*command[:-2], "--list-options"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # Each of these keeps a hostile stream away from scripts, files or a
        # forged certificate. The yt-dlp hook was CVE-2026-123095.
        for flag in ("--no-config", "--ytdl=no", "--load-scripts=no", "--load-unsafe-playlists=no", "--tls-verify=yes"):
            self.assertIn(flag, command)

    @unittest.skipUnless(shutil.which("mpv"), "mpv is not installed")
    def test_mpv_does_not_outlive_a_killed_vela(self):
        child = textwrap.dedent(
            """
            import sys, time
            sys.path.insert(0, sys.argv[1])
            import player
            player._runtime_socket = lambda: sys.argv[2]
            radio = player.Player()
            radio._start(sys.argv[3])
            print(radio.proc.pid, flush=True)
            time.sleep(60)
            """
        )
        with tempfile.TemporaryDirectory() as folder, socket.create_server(("127.0.0.1", 0)) as silent:
            # Accepts and never answers, so mpv stays connecting.
            url = f"http://127.0.0.1:{silent.getsockname()[1]}/"
            vela = subprocess.Popen(
                [sys.executable, "-c", child, str(Path(player.__file__).parent), f"{folder}/s", url],
                stdout=subprocess.PIPE,
                text=True,
            )
            with vela.stdout:
                mpv = int(vela.stdout.readline())
            silent.settimeout(5)
            connection, _ = silent.accept()
            vela.kill()
            vela.wait()
            try:
                self.assertTrue(gone(mpv, 5), "mpv is still running")
            finally:
                connection.close()


# Stands in for mpv. FAKE_MPV_HTTPS / FAKE_MPV_HTTP pick what each scheme
# does: "hang" keeps connecting forever with no IPC, "exit" fails at once,
# anything else decodes. The IPC socket sends an event before each reply,
# as mpv does.
FAKE_MPV = textwrap.dedent(
    """
    import json, os, socket, sys, threading, time
    args = sys.argv[1:]
    url = args[args.index("--") + 1]
    sock = next(a.split("=", 1)[1] for a in args if a.startswith("--input-ipc-server="))
    with open(os.environ["FAKE_MPV_LOG"], "a") as log:
        log.write(url + "\\n")
    mode = os.environ.get("FAKE_MPV_HTTPS" if url.startswith("https://") else "FAKE_MPV_HTTP", "")
    if mode == "hang":
        time.sleep(60)
        sys.exit(1)
    if mode == "exit":
        sys.exit(1)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock)
    server.listen(4)
    def answer(conn):
        with conn:
            line = conn.makefile().readline()
            request = json.loads(line)
            conn.sendall(b'{"event":"audio-reconfig"}\\n')
            reply = {"request_id": request["request_id"], "error": "success", "data": "mp3"}
            conn.sendall((json.dumps(reply) + "\\n").encode())
    while True:
        conn, _ = server.accept()
        threading.Thread(target=answer, args=(conn,), daemon=True).start()
    """
)


class PlayFallbackTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        root = Path(self.folder.name)
        script = root / "mpv"
        script.write_text(f"#!{sys.executable}\n" + FAKE_MPV)
        script.chmod(0o755)
        self.log = root / "calls.log"
        self.env = patch.dict(
            os.environ,
            {
                "PATH": f"{root}{os.pathsep}{os.environ.get('PATH', '')}",
                "FAKE_MPV_LOG": str(self.log),
                "FAKE_MPV_HTTPS": "",
                "FAKE_MPV_HTTP": "",
            },
        )
        self.env.start()
        self.sock = patch.object(player, "_runtime_socket", return_value=str(root / "player.sock"))
        self.sock.start()
        self.player = player.Player()
        self.player.UPGRADE_WAIT = 1.0

    def tearDown(self):
        self.player.stop()
        self.sock.stop()
        self.env.stop()
        self.folder.cleanup()

    def calls(self):
        return self.log.read_text().split()

    def test_https_upgrade_that_never_decodes_falls_back_to_http(self):
        os.environ["FAKE_MPV_HTTPS"] = "hang"
        started = time.monotonic()
        message = self.player.play("http://radio.example.com/live")
        self.assertIsNone(message)
        self.assertEqual(self.player.url, "http://radio.example.com/live")
        self.assertEqual(self.calls(), ["https://radio.example.com/live", "http://radio.example.com/live"])
        self.assertLess(time.monotonic() - started, 4)

    def test_working_https_upgrade_is_kept(self):
        os.environ["FAKE_MPV_HTTPS"] = "serve"
        message = self.player.play("http://radio.example.com/live")
        self.assertIsNone(message)
        self.assertEqual(self.player.url, "https://radio.example.com/live")
        self.assertEqual(self.calls(), ["https://radio.example.com/live"])

    def test_unreachable_station_is_an_error_not_playing(self):
        os.environ["FAKE_MPV_HTTPS"] = "hang"
        os.environ["FAKE_MPV_HTTP"] = "hang"
        self.player.UPGRADE_WAIT = 0.5
        self.player.PLAY_WAIT = 1.0
        started = time.monotonic()
        message = self.player.play("http://radio.example.com/live")
        self.assertEqual(message, "This station did not answer.")
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(self.player.url, "")
        self.assertFalse(self.player.alive())

    def test_a_stream_that_fails_at_once_is_reported_at_once(self):
        os.environ["FAKE_MPV_HTTPS"] = "exit"
        os.environ["FAKE_MPV_HTTP"] = "exit"
        self.player.UPGRADE_WAIT = 10.0
        self.player.PLAY_WAIT = 10.0
        started = time.monotonic()
        message = self.player.play("http://radio.example.com/live")
        self.assertEqual(message, "This station did not answer.")
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.calls(), ["https://radio.example.com/live", "http://radio.example.com/live"])

    def test_cancel_abandons_a_station_that_is_still_tuning(self):
        os.environ["FAKE_MPV_HTTPS"] = "hang"
        os.environ["FAKE_MPV_HTTP"] = "hang"
        self.player.PLAY_WAIT = 30.0
        outcome = []
        worker = threading.Thread(target=lambda: outcome.append(self.player.play("https://radio.example.com/live")))
        worker.start()
        time.sleep(0.4)
        started = time.monotonic()
        self.player.cancel()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(outcome, [player.CANCELLED])
        self.assertFalse(self.player.alive())
        # The next station is not affected by the earlier cancel.
        os.environ["FAKE_MPV_HTTPS"] = ""
        self.assertIsNone(self.player.play("https://radio.example.com/other"))
        self.assertEqual(self.player.url, "https://radio.example.com/other")

    def test_restart_stays_paused_and_reports_failure(self):
        self.assertIsNone(self.player.play("https://radio.example.com/live"))
        self.player.toggle()
        self.assertIsNone(self.player.restart())
        self.assertTrue(self.player.paused)
        os.environ["FAKE_MPV_HTTPS"] = "exit"
        self.assertEqual(self.player.restart(), "This station did not answer.")
        self.assertFalse(self.player.paused)

    def test_ipc_skips_events_to_find_its_reply(self):
        os.environ["FAKE_MPV_HTTPS"] = "serve"
        self.player.play("https://radio.example.com/live")
        reply = self.player._reply(["get_property", "audio-codec-name"])
        self.assertEqual(reply["data"], "mp3")
        self.assertEqual(reply["request_id"], self.player._request)


class SafeUrlTest(unittest.TestCase):
    def test_local_addresses_in_any_spelling_are_refused(self):
        for url in (
            "http://localhost/",
            "http://localhost./",
            "http://radio.localhost/",
            "http://127.0.0.1/",
            "http://127.1/",
            "http://0x7f000001/",
            "http://0177.0.0.1/",
            "http://2130706433/",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
            "http://169.254.169.254/latest/",
            "http://0.0.0.0/",
            "http://metadata.google.internal/",
        ):
            with self.subTest(url=url):
                self.assertEqual(player.safe_url(url), "")
                self.assertEqual(player.safe_url(url, allow_private=True), "")

    def test_private_networks_only_for_your_own_streams(self):
        for url in ("http://10.0.0.5:8000/live", "http://192.168.1.20/live", "http://10.1/live"):
            with self.subTest(url=url):
                self.assertEqual(player.safe_url(url), "")
                self.assertEqual(player.safe_url(url, allow_private=True), url)

    def test_shared_and_local_only_names_need_your_own_stream(self):
        for url in ("http://100.64.0.5/live", "http://router/live", "http://nas.local/live", "http://box.home.arpa./live"):
            with self.subTest(url=url):
                self.assertEqual(player.safe_url(url), "")
                self.assertEqual(player.safe_url(url, allow_private=True), url)

    def test_characters_that_cannot_be_an_argument_are_refused(self):
        for url in ("https://example.com/\ud800", "https://example.com/\x9b", "https://example.com/a\nb"):
            with self.subTest(url=ascii(url)):
                self.assertEqual(player.safe_url(url, allow_private=True), "")

    def test_odd_hostnames_and_other_schemes_are_refused(self):
        for url in ("http://ex ample.com/", "http://user:pw@example.com/", "file:///etc/passwd", "rtmp://example.com/"):
            with self.subTest(url=url):
                self.assertEqual(player.safe_url(url), "")

    def test_ordinary_streams_pass(self):
        for url in (
            "https://icecast.walmradio.com:8443/classic",
            "http://jking.cdnstream1.com/b22139_128mp3",
            "https://stream_1.example.com/live",
            "http://1.1.1.1/live",
            "http://[2606:4700::1111]/live",
            "http://радио.рф/stream",
        ):
            with self.subTest(url=url):
                self.assertEqual(player.safe_url(url), url)


class TrackParseTest(unittest.TestCase):
    def test_a_stream_cannot_send_terminal_controls(self):
        self.assertEqual(player.parse_track({"icy-title": "A\x1b]0;x\x07 - B\x9b2J"}), ("A ]0;x", "B 2J"))

    def test_icy_title_splits_artist_and_song(self):
        self.assertEqual(player.parse_track({"icy-title": "Miles Davis - So What"}), ("Miles Davis", "So What"))

    def test_separate_tags_stay_separate(self):
        self.assertEqual(
            player.parse_track({"artist": "The Band", "title": "The Weight - Live"}),
            ("The Band", "The Weight - Live"),
        )

    def test_song_without_an_artist(self):
        self.assertEqual(player.parse_track({"icy-title": "So What"}), ("", "So What"))

    def test_em_dash_and_quotes(self):
        self.assertEqual(
            player.parse_track({"icy-title": '"Bill Evans – Waltz for Debby"'}),
            ("Bill Evans", "Waltz for Debby"),
        )

    def test_station_name_is_not_the_song(self):
        self.assertEqual(
            player.parse_track({"icy-title": "MANGORADIO", "icy-name": "MANGORADIO"}, station="MANGORADIO"),
            ("", ""),
        )
        self.assertEqual(
            player.parse_track({"icy-title": "MANGORADIO - So What"}, station="MANGORADIO"),
            ("", "So What"),
        )

    def test_blank_unknown_and_codec_are_ignored(self):
        self.assertEqual(player.parse_track(None), ("", ""))
        self.assertEqual(player.parse_track({"icy-title": "Unknown"}), ("", ""))
        self.assertEqual(player.parse_track("mp3", "mp3"), ("", ""))
        self.assertEqual(player.parse_track({}, "https://radio.example/live"), ("", ""))

    def test_media_title_fills_in_when_metadata_is_empty(self):
        self.assertEqual(player.parse_track({}, "Portishead - Roads", "FIP"), ("Portishead", "Roads"))
        self.assertEqual(player.parse_track({"icy-name": "FIP"}, "FIP", "FIP"), ("", ""))


if __name__ == "__main__":
    unittest.main()
