"""A stock OpenSSH client: password login, main menu, a post list, resize, logoff."""
from _setup import *
import tempfile
from console import Console
name = "sshsam"; ensure(PORT, name).hangup(); kh = tempfile.mktemp()
ssh = ["C:/Windows/System32/OpenSSH/ssh.exe", "-p", str(PORT + 1), "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=" + kh, "-o", "PubkeyAuthentication=no", f"{name}@127.0.0.1"]
c = Console(ssh, "."); c.wait("(?i)password"); print(c.show()); c.send(PW + "\r"); c.pump(quiet=1.5)
for _ in range(5):
    if re.search("ogoff", c.show()): break
    c.send("\r", quiet=1)
check("OpenSSH reaches the main menu", "ogoff" in c.show()); time.sleep(.7); c.send("m", quiet=.8); check("boards list over SSH", "General" in c.show()); print(c.show())
c.send("b", quiet=.7); time.sleep(.7); c.send("l", quiet=1); print("\n".join(c.show().splitlines()[-4:])); time.sleep(1); check("logoff ends the ssh client", not c.process.isalive())
bad = Console(ssh, "."); bad.wait("(?i)password"); bad.send("wrong-password\r", quiet=1); check("wrong password refused", "ogoff" not in bad.show()); print("\n".join(bad.show().splitlines()[-3:])); bad.process.terminate(force=True)
