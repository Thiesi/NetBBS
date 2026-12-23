"""Drive a real console program (python -m netbbs.admin) through ConPTY (Windows)."""
import re, threading, time, queue
import pyte, winpty


class Console:
    def __init__(self, argv, cwd, cols=80, rows=24):
        self.screen = pyte.Screen(cols, rows); self.stream = pyte.Stream(self.screen)
        self.text, self.queue = "", queue.Queue()
        self.process = winpty.PtyProcess.spawn(argv, cwd=str(cwd), dimensions=(rows, cols))
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            while True:
                self.queue.put(self.process.read(65536))
        except EOFError:
            self.queue.put(None)

    def pump(self, timeout=10, quiet=0.5):
        last = end = time.time(); end += timeout
        while time.time() < end and time.time() - last < quiet:
            try:
                data = self.queue.get(timeout=0.05)
            except queue.Empty:
                continue
            if data is None:
                return self.show()
            self.text += data; self.stream.feed(data); last = time.time()
        return self.show()

    def send(self, text, quiet=0.5):
        self.process.write(text); time.sleep(0.15)
        return self.pump(quiet=quiet)

    def wait(self, pattern, timeout=40):
        end = time.time() + timeout
        while time.time() < end:
            if re.search(pattern, self.pump(1, 0.3)):
                return self.show()
            if not self.process.isalive():
                break
        raise AssertionError(f"never saw {pattern!r}:\n{self.show()}")

    def show(self):
        return "\n".join(l.rstrip() for l in self.screen.display).rstrip()
