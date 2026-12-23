"""Second call: what is new, Find, preferences kept, history; first visit vs. return."""
from _setup import *
x = ensure(PORT, "backbea"); board(x, "General"); menu(x); x.send("p", quiet=.7); print(x.show()); menu(x); x.hangup()
w = ensure(PORT, "newsnat"); board(w, "General"); w.send("p", quiet=.5); compose(w, "Fresh headline", "quokka news"); w.send("p", quiet=.8); time.sleep(1)
x = login(PORT, "backbea"); print(x.show()); x.send("n", quiet=1); print(x.show()); check("New scan lists the new post", x.has("Fresh headline|General")); menu(x)
x.send("/", quiet=.5); x.line("quokka", quiet=1); print(tail(x, 10)); check("Find finds the post", x.has("Fresh headline"))
menu(x); x.send("h", quiet=.7); print(tail(x, 10))
