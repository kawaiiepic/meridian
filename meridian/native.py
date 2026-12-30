"""Helper programs of extensions ("native messaging"), found and started the way
Firefox does it: a small file the program's installer left behind names the program
and the extensions that may use it. Messages are JSON after a 32-bit length."""
import json
import os
import re
import struct
import sys
from pathlib import Path

from gi.repository import Gio, GLib

MAX_MESSAGE = 1024 * 1024       # from a program, as in Firefox
GRACE = 3                       # seconds to finish by itself, and again after SIGTERM
FAILED = "An unexpected error occurred"


def folders():
    config = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return [Path.home() / ".mozilla/native-messaging-hosts", Path(config) / "mozilla/native-messaging-hosts",
            Path("/usr/lib/mozilla/native-messaging-hosts"), Path("/usr/lib64/mozilla/native-messaging-hosts")]


def find(name, extension_id):
    """(program, its file) if this extension may use it, else None."""
    if not isinstance(name, str) or not re.fullmatch(r"\w+(\.\w+)*", name):
        return None
    for folder in folders():
        file = folder / f"{name}.json"
        try:
            d = json.loads(file.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict) or d.get("name") != name or d.get("type") != "stdio":
            continue
        path, allowed = d.get("path"), d.get("allowed_extensions")
        if isinstance(path, str) and os.path.isabs(path) and isinstance(allowed, list) and extension_id in allowed:
            return path, str(file)
    return None


class Program:
    """One running helper. on_message(value) for each message; on_exit(error) once,
    unless close() was called first."""
    def __init__(self, name, extension_id, on_message, on_exit):
        found = find(name, extension_id)
        if not found:
            raise LookupError(f"No such native application {name}")
        self.name, self.on_message, self.on_exit = name, on_message, on_exit
        self.closed, self.outbox, self.writing, self.buffer = False, [], False, b""
        launcher = Gio.SubprocessLauncher.new(Gio.SubprocessFlags.STDIN_PIPE | Gio.SubprocessFlags.STDOUT_PIPE)
        launcher.set_cwd(os.path.dirname(found[0]))
        try:
            self.process = launcher.spawnv([found[0], found[1], extension_id])
        except GLib.Error as e:
            print(f"{name}: {e.message}", file=sys.stderr)
            raise LookupError(FAILED) from None
        self.process.wait_async(None, self._ended)
        self._read()

    def send(self, value):
        raw = json.dumps(value).encode()
        self.outbox.append(struct.pack("=I", len(raw)) + raw)
        self._write()

    def _write(self):
        if self.writing or not self.outbox:
            return
        self.writing = True
        self.process.get_stdin_pipe().write_bytes_async(GLib.Bytes.new(self.outbox[0]), GLib.PRIORITY_DEFAULT, None,
                                                        self._written)

    def _written(self, pipe, res):
        self.writing = False
        try:
            n = pipe.write_bytes_finish(res)
        except GLib.Error:      # it has gone; reading notices too
            self.outbox.clear()
        else:
            self.outbox[0] = self.outbox[0][n:]
            if not self.outbox[0]:
                del self.outbox[0]
        if self.outbox:
            self._write()
        elif self.closed:
            self._hang_up()

    def _read(self):
        self.process.get_stdout_pipe().read_bytes_async(65536, GLib.PRIORITY_DEFAULT, None, self._got)

    def _got(self, pipe, res):
        try:
            raw = pipe.read_bytes_finish(res).get_data()
        except GLib.Error:
            raw = b""
        if self.closed:
            return
        if not raw:
            return self._fail(FAILED)
        self.buffer += raw
        while not self.closed and len(self.buffer) >= 4:
            size = struct.unpack("=I", self.buffer[:4])[0]
            if size > MAX_MESSAGE:
                return self._fail(f"Native application tried to send a message of {size} bytes, "
                                  f"which exceeds the limit of {MAX_MESSAGE} bytes.")
            if len(self.buffer) < 4 + size:
                break
            part, self.buffer = self.buffer[4:4 + size], self.buffer[4 + size:]
            try:
                value = json.loads(part)
            except ValueError:
                return self._fail(FAILED)
            self.on_message(value)
        if not self.closed:
            self._read()

    def _fail(self, error):
        if not self.closed:
            self.close()
            self.on_exit(error)

    def _ended(self, process, res):
        try:
            process.wait_finish(res)
        except GLib.Error:
            pass
        self.process_done = True

    process_done = False

    def close(self):
        """Lets it finish by itself, then insists. Only the program is stopped, not what
        it started: a helper may leave something behind that clears the clipboard."""
        if self.closed:
            return
        self.closed = True
        if not self.outbox:
            self._hang_up()
        GLib.timeout_add_seconds(GRACE, self._insist, 15)

    def _hang_up(self):
        self.process.get_stdin_pipe().close_async(GLib.PRIORITY_DEFAULT, None, lambda *_: None)

    def _insist(self, sig):
        if not self.process_done:
            if sig == 15:
                self.process.send_signal(15)
                GLib.timeout_add_seconds(GRACE, self._insist, 9)
            else:
                self.process.force_exit()
        return False

    def kill(self):
        """Meridian is quitting or the extension is going: no time to wait."""
        self.closed = True
        self.outbox.clear()
        if not self.process_done:
            self.process.send_signal(15)
