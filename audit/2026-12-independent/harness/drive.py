"""Keep caller/console/node objects alive between shell commands (loopback only).

    python drive.py serve            # in the background
    python drive.py 'PYTHON CODE'    # runs in the shared namespace, prints output
"""
import contextlib, io, os, pathlib, socketserver, sys, threading, traceback, socket

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
PORT = int(os.environ.get("AUDIT_DRIVE_PORT", "47999"))
LOCK = threading.Lock()


def serve():
    space = {}
    exec("import time, re, sqlite3, os, pathlib, json\nfrom caller import Caller\nfrom node import Node\n"
         "from console import Console\n"
         "def rule(s): print(s); print('-'*80)\n", space)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            code = self.rfile.read().decode("utf-8")
            out = io.StringIO()
            with LOCK, contextlib.redirect_stdout(out):
                try:
                    exec(compile(code, "<drive>", "exec"), space)
                except BaseException:
                    out.write(traceback.format_exc())
            self.wfile.write(out.getvalue().encode("utf-8", "replace"))

    socketserver.TCPServer.allow_reuse_address = False
    socketserver.TCPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    if sys.argv[1] == "serve":
        serve()
    code = sys.argv[1] if sys.argv[1] != "-" else sys.stdin.buffer.read().decode("utf-8")
    with socket.create_connection(("127.0.0.1", PORT)) as s:
        s.sendall(code.encode("utf-8")); s.shutdown(socket.SHUT_WR)
        data = b""
        while chunk := s.recv(65536):
            data += chunk
    sys.stdout.buffer.write(data)
