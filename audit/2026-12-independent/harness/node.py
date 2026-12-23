"""Create, start and stop disposable audit nodes."""
import os, pathlib, subprocess, sys, time, socket, signal

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[2]
PY = str(ROOT / ".venv" / "Scripts" / "python.exe") if os.name == "nt" else sys.executable
GUARD = str(HERE / "guard.py")

TOML = """[node]
identity_dir = "{d}/netbbs_identity"
name = "{name}"
[database]
path = "{d}/netbbs.db"
[ssh]
enabled = {ssh}
host = "127.0.0.1"
port = {p2}
[telnet]
enabled = true
host = "127.0.0.1"
port = {p1}
[web]
enabled = true
host = "127.0.0.1"
port = {p3}
public_url = "http://127.0.0.1:{p3}"
[link]
enabled = {link}
{extra}
"""


class Node:
    def __init__(self, directory, base_port, name="audit", ssh=True, link=False, extra="", python=None):
        self.dir = pathlib.Path(directory); self.dir.mkdir(parents=True, exist_ok=True)
        self.telnet, self.ssh, self.web = base_port, base_port + 1, base_port + 2
        self.db = self.dir / "netbbs.db"; self.toml = self.dir / "netbbs.toml"; self.python = python or PY
        self.toml.write_text(TOML.format(d=self.dir.as_posix(), name=name, ssh=str(ssh).lower(), p1=self.telnet,
                             p2=self.ssh, p3=self.web, link=str(link).lower(), extra=extra), "utf-8")
        self.process = None

    def start(self, timeout=60, env=None):
        self.log = open(self.dir / "console.log", "ab")
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        self.process = subprocess.Popen([self.python, GUARD, "netbbs", "--config", str(self.toml)], cwd=self.dir,
                                        stdout=self.log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                        creationflags=flags, env={**os.environ, **(env or {})})
        (self.dir / "audit.pid").write_text(str(self.process.pid))
        end = time.time() + timeout
        while time.time() < end:
            if self.process.poll() is not None:
                raise RuntimeError((self.dir / "console.log").read_text("utf-8", "replace")[-3000:])
            try:
                socket.create_connection(("127.0.0.1", self.telnet), 0.3).close(); return self
            except OSError:
                time.sleep(0.1)
        raise TimeoutError("node did not open Telnet")

    def stop(self, timeout=90):
        """Graceful: Ctrl-Break on Windows, SIGTERM elsewhere."""
        if self.process and self.process.poll() is None:
            self.process.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM)
            try:
                return self.process.wait(timeout)
            except subprocess.TimeoutExpired:
                self.kill(); return "timeout-killed"

    def kill(self):
        if self.process and self.process.poll() is None:
            if os.name == "nt":  # the venv launcher runs the interpreter as a child
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.process.pid)], capture_output=True)
            else:
                self.process.kill()
            self.process.wait(20)
