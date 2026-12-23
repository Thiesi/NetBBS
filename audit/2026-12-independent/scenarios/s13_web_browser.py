"""A real browser (Chromium) on the web terminal: sign in, menu, resize, paste, reload."""
from _setup import *
import pathlib
from playwright.sync_api import sync_playwright
ensure(PORT, "webwen").hangup(); out = pathlib.Path(sys.argv[5])
with sync_playwright() as p:
    b = p.chromium.launch(); pg = b.new_page(viewport={"width": 1000, "height": 700}); errs = []; pg.on("pageerror", lambda e: errs.append(str(e))); pg.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
    pg.goto(f"http://127.0.0.1:{PORT+2}/"); pg.wait_for_timeout(2500); print("title", pg.title())
    log = []; pg.on("websocket", lambda w: w.on("framereceived", lambda f: log.append(f if isinstance(f, str) else f.decode("utf-8", "replace"))))
    pg.reload(); pg.wait_for_timeout(1500)
    txt = lambda: re.sub(r"\x1b\[[0-9;?]*[A-Za-z]|\\u001b\[[0-9;?]*[A-Za-z]", "", "".join(log))
    print(txt()[-600:]); pg.screenshot(path=str(out / "web1.png"))
    def typ(s, w=900): pg.keyboard.type(s, delay=15); pg.wait_for_timeout(w)
    pg.mouse.click(400, 300); typ("webwen"); pg.keyboard.press("Enter"); pg.wait_for_timeout(700); typ(PW); pg.keyboard.press("Enter"); pg.wait_for_timeout(2500)
    for _ in range(3):
        if re.search(r"\[y/N\]|\[Y/n\]", txt()): typ("n")
    pg.keyboard.press("Enter"); pg.wait_for_timeout(1500); check("browser caller reaches the main menu", "ogoff" in txt(), txt()[-200:]); pg.screenshot(path=str(out / "web2.png"))
    pg.set_viewport_size({"width": 390, "height": 750}); pg.wait_for_timeout(2500); pg.screenshot(path=str(out / "web3.png"));
    log.clear(); pg.reload(); pg.wait_for_timeout(1500); check("a reload starts a new sign-in", "Username" in txt()); pg.screenshot(path=str(out / "web4.png"))
    print("page errors", errs[:5]); b.close()
