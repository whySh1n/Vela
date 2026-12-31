"""mpv-backed playback with a small JSON IPC socket."""

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import shutil
import socket
import subprocess
import time
from urllib.parse import urlsplit

from text import clean, has_control

EQS = ("flat", "voice", "night", "bass")
CANCELLED = "Tuning stopped."
_DEVICE = re.compile(r"^[A-Za-z0-9_.:/=+-]+$")
_HOSTNAME = re.compile(r"^[a-z0-9_.-]+$")
# Names that only mean something on the network you are on.
_LOCAL_NAMES = (".local", ".localdomain", ".lan", ".internal", ".home.arpa")
_HELP = re.compile(r"^\s*'([^']+)'\s+\((.*)\)\s*$")


def safe_url(url, allow_private=False):
    """Accept only a plain http(s) stream. No files, credentials, or local services."""
    if not isinstance(url, str):
        return ""
    url = url.strip()
    if not url or len(url) > 500:
        return ""
    if has_control(url):
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or parts.username or parts.password:
        return ""
    host = (parts.hostname or "").lower()
    if not host:
        return ""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
        try:
            ascii_host = host.encode("idna").decode("ascii")
        except UnicodeError:
            return ""
        if not _HOSTNAME.match(ascii_host):
            return ""
        name = ascii_host.rstrip(".")
        if name in ("localhost", "metadata.google.internal") or name.endswith(".localhost"):
            return ""
        # The resolver also reads shorthand IPv4 such as 127.1, 0x7f000001
        # or 2130706433. Judge those as the address they really are.
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(name))
        except OSError:
            address = None
        if address is None and not allow_private and ("." not in name or name.endswith(_LOCAL_NAMES)):
            return ""
    if address is not None and address.version == 6 and address.ipv4_mapped:
        address = address.ipv4_mapped
    if address is not None:
        if (
            address.is_loopback
            or address.is_link_local
            or address.is_multicast
            or address.is_reserved
            or address.is_unspecified
            or (not address.is_global and not allow_private)
        ):
            return ""
    return url


def parse_devices(text):
    devices = []
    seen = set()
    for line in text.splitlines():
        match = _HELP.match(line)
        if not match:
            continue
        device_id = match.group(1).strip()
        if not device_id or device_id in seen or _safe_device(device_id) != device_id:
            continue
        seen.add(device_id)
        devices.append({"id": device_id, "label": match.group(2).strip() or device_id})
    return devices


def _safe_device(device):
    if not device or device == "auto":
        return "auto"
    if len(device) > 180 or not _DEVICE.match(device):
        return "auto"
    return device


_SPLIT = re.compile(r"\s+[-–—|]\s+")
_JUNK = {
    "",
    "unknown",
    "unknown artist",
    "unknown title",
    "n/a",
    "na",
    "null",
    "none",
    "undefined",
    "-",
    "–",
    "—",
    "no title",
    "not available",
    "stream title",
    "unspecified",
}
_CODECS = {"mp3", "aac", "opus", "flac", "vorbis", "ogg", "mpeg", "mp2"}


def _clean_tag(value):
    if not isinstance(value, str):
        return ""
    text = " ".join(clean(value).split())
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()
    text = text.strip(" -–—|")
    if len(text) > 160:
        text = text[:160].rstrip()
    if text.casefold() in _JUNK or text.lower().startswith(("http://", "https://")):
        return ""
    return text


def _split_title(text):
    parts = _SPLIT.split(text, maxsplit=1)
    if len(parts) == 2:
        left, right = _clean_tag(parts[0]), _clean_tag(parts[1])
        if left and right:
            return left, right
    return "", _clean_tag(text)


def _strip_artist(artist, title):
    folded = title.casefold()
    for sep in (" - ", " – ", " — ", " | "):
        prefix = (artist + sep).casefold()
        if folded.startswith(prefix) and len(title) >= len(prefix):
            return _clean_tag(title[len(prefix) :])
    return title


def parse_track(metadata, media_title="", station=""):
    """Artist and song from an mpv metadata dict. Empty strings when the stream did not say."""
    meta = {}
    if isinstance(metadata, dict):
        for key, value in metadata.items():
            if isinstance(key, str):
                meta[key.strip().lower()] = value
    artist = _clean_tag(meta.get("artist") or meta.get("album_artist") or "")
    title = _clean_tag(meta.get("title") or "")
    icy = _clean_tag(meta.get("icy-title") or meta.get("streamtitle") or "")
    if not title and icy:
        left, right = _split_title(icy)
        if left and not artist:
            artist = left
        title = right
    if title and not artist:
        left, right = _split_title(title)
        if left:
            artist, title = left, right
    if artist and title:
        title = _strip_artist(artist, title)
    if not artist and not title:
        media = _clean_tag(media_title)
        icy_name = _clean_tag(meta.get("icy-name") or "")
        if media and not (icy_name and media.casefold() == icy_name.casefold()):
            if media.casefold() not in _CODECS:
                artist, title = _split_title(media)
    station_name = _clean_tag(station)
    icy_name = _clean_tag(meta.get("icy-name") or "")
    for name in (station_name, icy_name):
        if not name:
            continue
        if title and title.casefold() == name.casefold():
            title = ""
        if artist and artist.casefold() == name.casefold():
            artist = ""
    if artist and title and artist.casefold() == title.casefold():
        artist = ""
    return artist, title


def _filter(balance, eq):
    parts = []
    if abs(balance) >= 0.05:
        parts.append(f"stereotools=balance_out={balance:.2f}")
    if eq == "voice":
        parts.append("highpass=f=140")
        parts.append("treble=g=3")
    elif eq == "night":
        parts.append("bass=g=-3")
        parts.append("treble=g=-4")
    elif eq == "bass":
        parts.append("bass=g=7")
        parts.append("treble=g=-1")
    if not parts:
        return ""
    return "lavfi=[" + ",".join(parts) + "]"


def _runtime_socket():
    runtime = os.environ.get("XDG_RUNTIME_DIR") or ""
    if runtime and os.path.isdir(runtime):
        mode = os.stat(runtime).st_mode
        if mode & 0o077 == 0:
            return os.path.join(runtime, f"vela-{os.getpid()}.sock")
    folder = os.path.join(os.path.expanduser("~"), ".local", "share", "vela")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)
    return os.path.join(folder, f"vela-{os.getpid()}.sock")


class Player:
    # How long an https upgrade of an http station gets to start decoding
    # before Vela gives up on it and plays the original http address.
    UPGRADE_WAIT = 4.0
    # How long any station gets to start decoding. Matches --network-timeout.
    PLAY_WAIT = 12.0

    def __init__(self, volume=82, route=None):
        self.volume = max(0, min(100, int(volume)))
        self.muted = False
        self.paused = False
        self.allow_private = False
        route = route or {}
        self.device = _safe_device(route.get("device"))
        try:
            self.balance = max(-1.0, min(1.0, float(route.get("balance") or 0)))
        except (TypeError, ValueError):
            self.balance = 0.0
        if not math.isfinite(self.balance):
            self.balance = 0.0
        self.eq = route.get("eq") if route.get("eq") in EQS else "flat"
        self.sock = _runtime_socket()
        self.proc = None
        self._lifeline = None
        self.url = ""
        self._request = 0
        self._play_gen = 0
        self._cancelled_gen = -1
        self._track_key = None
        self._track_at = 0.0
        self._track_value = ("", "")

    def available(self):
        return shutil.which("mpv") is not None

    def devices(self):
        if not self.available():
            return []
        try:
            result = subprocess.run(
                ["mpv", "--audio-device=help"],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        return parse_devices((result.stdout or "") + "\n" + (result.stderr or ""))

    def cancel(self):
        """Abandon a play() in progress on another thread. Safe from any thread."""
        self._cancelled_gen = self._play_gen
        proc = self.proc
        if proc and proc.poll() is None:
            proc.terminate()

    def _was_cancelled(self, gen):
        return self._cancelled_gen == gen

    def play(self, url, allow_private=None):
        self._forget_track()
        self._play_gen += 1
        gen = self._play_gen
        if allow_private is None:
            allow_private = self.allow_private
        checked = safe_url(url, allow_private=allow_private)
        if not checked:
            self.url = ""
            return "That address is not a plain http or https stream."
        if not self.available():
            return "mpv is not installed. The installer adds it on Arch and Debian."
        self.allow_private = bool(allow_private)
        self.paused = False
        urls = [checked]
        if checked.startswith("http://"):
            upgraded = safe_url("https://" + checked[len("http://") :], allow_private=allow_private)
            if upgraded:
                urls = [upgraded, checked]
        for position, candidate in enumerate(urls):
            if self._was_cancelled(gen):
                break
            self._start(candidate)
            # Still connecting is not playing. Each attempt must be decoding
            # audio in time; an https upgrade gets less, then http has a turn.
            wait = self.UPGRADE_WAIT if position < len(urls) - 1 else self.PLAY_WAIT
            if self._ready(wait, gen):
                self.url = candidate
                return None
        self.stop()
        self.url = ""
        if self._was_cancelled(gen):
            return CANCELLED
        return "This station did not answer."

    def _start(self, url):
        self.stop()
        if os.path.exists(self.sock):
            try:
                os.remove(self.sock)
            except OSError:
                pass
        command = [
            "mpv",
            "--no-config",
            "--no-video",
            "--no-terminal",
            "--really-quiet",
            "--idle=no",
            "--load-scripts=no",
            "--ytdl=no",
            "--load-unsafe-playlists=no",
            "--network-timeout=12",
            "--tls-verify=yes",
            "--demuxer-lavf-o-append=protocol_whitelist=http,https,tcp,tls,crypto,hls",
            f"--volume={0 if self.muted else self.volume}",
            f"--input-ipc-server={self.sock}",
        ]
        if self.device != "auto":
            command.append(f"--audio-device={self.device}")
        filt = _filter(self.balance, self.eq)
        if filt:
            command.append(f"--af={filt}")
        # mpv quits when this connection closes, which the kernel does however
        # Vela ends. Without it a killed Vela leaves the radio playing.
        ours, theirs = socket.socketpair()
        try:
            ours.sendall(b'{"command":["disable_event","all"]}\n')
            command.append(f"--input-ipc-client=fd://{theirs.fileno()}")
            command.extend(["--", url])
            self.proc = subprocess.Popen(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                pass_fds=[theirs.fileno()],
            )
            self._lifeline = ours
        except OSError:
            ours.close()  # play() finds nothing alive and reports it
        finally:
            theirs.close()

    def stop(self):
        self._forget_track()
        proc = self.proc
        self.proc = None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        lifeline = self._lifeline
        self._lifeline = None
        if lifeline:
            lifeline.close()
        if self.sock and os.path.exists(self.sock):
            try:
                os.remove(self.sock)
            except OSError:
                pass

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def _forget_track(self):
        self._track_key = None
        self._track_at = 0.0
        self._track_value = ("", "")

    def track(self, station=""):
        """Who is playing, and the song, when the stream sends them."""
        if not self.alive():
            return "", ""
        now = time.monotonic()
        key = station or ""
        if self._track_key == key and now - self._track_at < 0.8:
            return self._track_value
        reply = self._reply(["get_property", "metadata"])
        metadata = reply.get("data") if reply and reply.get("error") == "success" else None
        media = ""
        title_reply = self._reply(["get_property", "media-title"])
        if title_reply and title_reply.get("error") == "success" and isinstance(title_reply.get("data"), str):
            media = title_reply["data"]
        value = parse_track(metadata, media, key)
        self._track_key = key
        self._track_at = now
        self._track_value = value
        return value

    def _ready(self, timeout, gen=None):
        """True once mpv reports an audio codec; False if it exits, times out, or is cancelled."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if gen is not None and self._was_cancelled(gen):
                return False
            if not self.alive():
                return False
            reply = self._reply(["get_property", "audio-codec-name"])
            if reply and reply.get("error") == "success" and reply.get("data"):
                return True
            time.sleep(0.1)
        return False

    def toggle(self):
        if not self.alive():
            return
        self.paused = not self.paused
        self.ipc(["set_property", "pause", self.paused])

    def set_volume(self, volume, send=True):
        self.volume = max(0, min(100, int(volume)))
        if self.volume > 0:
            self.muted = False
        if send:
            self.ipc(["set_property", "volume", 0 if self.muted else self.volume])

    def toggle_mute(self, send=True):
        self.muted = not self.muted
        if send:
            self.ipc(["set_property", "volume", 0 if self.muted else self.volume])

    def sync(self):
        """Push volume and filters to a running mpv, e.g. after changes made while tuning."""
        if not self.alive():
            return
        self.ipc(["set_property", "volume", 0 if self.muted else self.volume])
        self._apply_filters()

    def set_device(self, device, restart=True):
        self.device = _safe_device(device)
        if restart and self.alive() and self.url:
            self.restart()
        return self.device

    def restart(self):
        """Play the same stream again, still paused if it was. Returns play()'s message."""
        paused = self.paused
        message = self.play(self.url)
        if paused and not message:
            self.toggle()
        return message

    def set_balance(self, balance, send=True):
        try:
            self.balance = max(-1.0, min(1.0, round(float(balance), 2)))
        except (TypeError, ValueError):
            self.balance = 0.0
        if send:
            self._apply_filters()
        return self.balance

    def set_eq(self, eq, send=True):
        self.eq = eq if eq in EQS else "flat"
        if send:
            self._apply_filters()
        return self.eq

    def _apply_filters(self):
        if not self.alive():
            return
        filt = _filter(self.balance, self.eq)
        if filt:
            self.ipc(["af", "set", filt])
        else:
            self.ipc(["af", "clr", ""])

    def route_label(self):
        bits = []
        if self.device != "auto":
            bits.append("output")
        if self.eq != "flat":
            bits.append(self.eq)
        if abs(self.balance) >= 0.05:
            side = "L" if self.balance < 0 else "R"
            bits.append(f"{side}{int(round(abs(self.balance) * 100))}")
        return " · ".join(bits)

    def ipc(self, command):
        """Send one command; return the raw reply line, or None."""
        if not os.path.exists(self.sock):
            return None
        self._request += 1
        request_id = self._request
        payload = {"command": command, "request_id": request_id}
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(0.4)
        try:
            client.connect(self.sock)
            client.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            data = b""
            while True:
                # mpv also broadcasts events on the socket; skip to our reply.
                while b"\n" in data:
                    line, data = data.split(b"\n", 1)
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(message, dict) and message.get("request_id") == request_id:
                        return line + b"\n"
                chunk = client.recv(4096)
                if not chunk:
                    return None
                data += chunk
        except OSError:
            return None
        finally:
            client.close()

    def _reply(self, command):
        line = self.ipc(command)
        if not line:
            return None
        try:
            message = json.loads(line)
        except ValueError:
            return None
        return message if isinstance(message, dict) else None
