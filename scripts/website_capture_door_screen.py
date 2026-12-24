"""Capture one screen of a bundled door for the website gallery.

The other `website_capture_*` scripts drive NetBBS itself in-process. A door
cannot be driven that way: it is a subprocess with its own terminal, and the
rule the gallery exists to enforce is that a door is *typed at* one key at a
time rather than piped into. So this reuses `door_gallery`'s machinery --
the same cached fixture, the same walk keys, the same `capture` -- and
writes the raw ANSI of one walk instead of a page of panels.

Two things it inherits that matter for a screenshot:

* **The career has wear on it.** A fresh career draws every gauge full or
  empty, which is the least informative state a gauge can be in. The
  Voidrunner walk here names the `played` fixture: a career with a fight
  behind it, so the hull, the hold and the record all show something.
* **The walk is the gallery's own.** A screen the website shows is a screen
  the presentation review already covers, named by the same label, so the
  two cannot drift apart without one of them failing.

    python scripts/website_capture_door_screen.py voidrunner "Command Deck" \
        web/shots/raw-voidrunner.txt

`--list` names the walks a door offers.

A game's own repository keeps a newer gallery than NetBBS does, with walks for
the screens its later releases added. `--gallery` uses that one instead: check
the repository out at the tag NetBBS bundles and pass its
`tools/door_gallery.py`. It is refused unless the game file beside it is the
bundled one, byte for byte. `--handle` and `--node` name the caller and the
board on the screen; a fixture is built and cached for each pair. `--state`
starts the walk from a world `website_play_door_world.py` played instead.
"""
from __future__ import annotations

import argparse
import atexit
import hashlib
import importlib.util
import pathlib
import re
import shutil
import sys
import tempfile

SCRIPTS = pathlib.Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

import door_gallery as gallery  # noqa: E402


#: What `website_play_door_world.py` leaves in a state directory, by door.
WORLD_FILES = {"voidrunner": "saves/*.json", "war_dialer": "war-dialer.db"}


def use_gallery(path: pathlib.Path, door_name: str) -> None:
    """Take the walks and fixtures from a game repository's own gallery."""
    global gallery
    path = path.resolve()
    ours = ROOT / "src/netbbs/doors/bundled" / f"{door_name}.py"
    theirs = path.parent.parent / f"{door_name}.py"
    if not theirs.exists() or theirs.read_bytes() != ours.read_bytes():
        raise SystemExit(f"{theirs} is not the bundled {door_name}.py; "
                         f"check that repository out at the tag in VENDORED.json")
    sys.path.insert(0, str(path.parent))  # it imports its own ansi_to_html
    spec = importlib.util.spec_from_file_location("game_door_gallery", path)
    gallery = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = gallery
    spec.loader.exec_module(gallery)


def name_caller(handle: str | None, node: str | None) -> str:
    """Put these names in every drop file; returns a tag for the fixture cache.

    A world keeps the handle it was created with, so a fixture built for one
    caller cannot be shown to another."""
    names = {key: value for key, value in (("handle", handle), ("node_name", node)) if value}
    if names:
        drop_file = gallery.drop_file
        gallery.drop_file = lambda work, width, height, extra: drop_file(work, width, height, {**names, **extra})
    return hashlib.sha256(repr((gallery.__file__, names)).encode()).hexdigest()[:12] if (
        names or gallery.__name__ != "door_gallery") else ""


def fixtures_for(door_name: str) -> set[str]:
    """Every fixture this door actually has: the default, the ones its walks
    name, and the ones something knows how to build."""
    return ({"base"}
            | {walk[2] for walk in gallery.WALKS[door_name] if len(walk) > 2}
            | {name for door, name in gallery.FIXTURE_BUILDERS if door == door_name})


def capture_walk(door_name: str, label: str, width: int, height: int,
                 page: int, preset: str, fresh: bool, fixture_override=None,
                 setup_keys: str = "", expect: str | None = None, cache_tag: str = "",
                 played: pathlib.Path | None = None) -> str:
    door = ROOT / "src/netbbs/doors/bundled" / f"{door_name}.py"
    if not door.exists():
        raise SystemExit(f"no such bundled door: {door}")

    walks = {walk[0]: (walk + ("base",))[:3] for walk in gallery.WALKS[door_name]}
    if label not in walks:
        raise SystemExit(f"{door_name} has no walk {label!r}; "
                         f"try --list")
    _label, keys, fixture_name = walks[label]
    # A walk's own fixture is the cheapest one that reaches its screen, which
    # for the deck is a career with nothing on it yet. A screenshot wants the
    # opposite: gauges that are partly full, a hold with something in it, a
    # record with a fight behind it.
    if fixture_override:
        # A name nobody builds is not an error to `base_fixture`: it falls
        # back to `_onboard` and hands back a pristine career, so `--fixture
        # playde` would quietly publish the empty-state screen this option
        # exists to avoid -- the failure `base_fixture`'s own docstring
        # records, where every panel drew the registration screen and the
        # gallery still looked like it had built. Name them instead.
        known = fixtures_for(door_name)
        if fixture_override not in known:
            raise SystemExit(f"{door_name} has no fixture {fixture_override!r}; "
                             f"known: {', '.join(sorted(known))}")
        fixture_name = fixture_override

    extra = gallery.PRESETS[door_name][preset]
    if played:
        # This door's own world: handed the other game's, a door quietly starts
        # a fresh one, and its first screen passes for the played one.
        if not any(played.glob(WORLD_FILES[door_name])):
            raise SystemExit(f"{played} holds no {door_name} world")
        fixture = played
    else:
        cache = ROOT / "build" / "gallery" / cache_tag
        cache.mkdir(parents=True, exist_ok=True)
        fixture = gallery.base_fixture(door_name, door, cache, fresh, fixture_name)

    work = pathlib.Path(tempfile.mkdtemp(prefix="website-door-"))
    atexit.register(shutil.rmtree, work, ignore_errors=True)
    try:
        state = work / "state"
        if label in getattr(gallery, "FRESH", {}).get(door_name, ()):
            state.mkdir(parents=True)
            gallery.blank_world(door, state)
        else:
            shutil.copytree(fixture, state)
        info_extra = gallery.apply_preset(state, extra)
        prepare = gallery.PREPARED.get(door_name, {}).get(label)
        setup = gallery.SETUP.get(door_name, {}).get(label)
        if played:
            # What the gallery does to its thin fixture first, a played world
            # does not need: War Dialer's would close the season again.
            prepare = setup = None
        if prepare:
            prepare(door, state)
        if setup_keys:
            # Played in a launch of its own, whose screens are thrown away:
            # this is how a world gets wear the cached fixture does not have,
            # by playing the door rather than by writing its tables.
            setup = (setup or b"") + setup_keys.encode()
        if setup:
            gallery.capture(door, state, setup, 80, 24, info_extra)
        pages = gallery.capture(door, state, keys, width, height, info_extra)
    finally:
        gallery.remove(work)

    if not 1 <= page <= len(pages):
        raise SystemExit(f"{label} ends on {len(pages)} page(s); asked for {page}")
    screen = pages[page - 1]

    # The gallery's own check, for the same reason it has one: a panel that is
    # not the screen its caption names reads as a review of a screen nobody
    # looked at, and a *published* one reads as a product that does not exist.
    # `--fixture` and `--setup` both change where the walk starts from, so the
    # walk can end somewhere else entirely -- `Command Deck --fixture combat`
    # stops on the combat screen and would otherwise be published under the
    # deck's caption.
    mark = gallery.SHOWS.get(door_name, {}).get(label)
    wanted = expect or (gallery.shown(mark, preset) if mark is not None else None)
    if wanted is None and (fixture_override or setup_keys or played):
        # `SHOWS` covers War Dialer and not Voidrunner, so for half the walks
        # there is nothing to check against. Rather than let that half go
        # unchecked, say so: a changed start with no marker is refused.
        raise SystemExit(f"{label} has no marker in door_gallery.SHOWS, so a "
                         f"changed --fixture/--setup/--state cannot be checked; pass "
                         f"--expect with something the screen says")
    painted = gallery.painted(screen, width, height)
    if wanted is not None and wanted not in painted:
        raise SystemExit(f"{label} did not end on its own screen: "
                         f"no {wanted!r} on the page captured")
    if not painted.strip():
        raise SystemExit(f"{label} ended on a blank screen")
    return screen


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("door", choices=sorted(gallery.WALKS))
    parser.add_argument("walk", nargs="?", help="the walk's label in door_gallery.WALKS")
    parser.add_argument("output", nargs="?", type=pathlib.Path,
                        help="raw ANSI capture to write")
    parser.add_argument("--list", action="store_true", help="name the door's walks")
    parser.add_argument("--width", type=int, default=80)
    parser.add_argument("--height", type=int, default=24)
    parser.add_argument("--page", type=int, default=1,
                        help="which page, for a walk that ends on a card stack")
    parser.add_argument("--preset", default="auto")
    parser.add_argument("--fixture",
                        help="play the walk against another of the door's fixtures")
    parser.add_argument("--setup", default="",
                        help="keys played first, in a launch whose screens are discarded")
    parser.add_argument("--expect",
                        help="text the captured screen must say; required with "
                             "--fixture or --setup when the walk has no SHOWS marker")
    parser.add_argument("--gallery", type=pathlib.Path,
                        help="use this game repository's tools/door_gallery.py")
    parser.add_argument("--state", type=pathlib.Path,
                        help="start from this world, not a fixture; it is copied, never changed")
    parser.add_argument("--handle", help="the caller's name on the screen")
    parser.add_argument("--node", help="the board's name on the screen")
    parser.add_argument("--fresh", action="store_true",
                        help="rebuild the cached fixture first")
    args = parser.parse_args()

    if args.gallery:
        use_gallery(args.gallery, args.door)
    if args.state and args.door not in WORLD_FILES:
        parser.error(f"--state takes a world of {' or '.join(WORLD_FILES)}")
    if args.state and args.fixture:
        parser.error("--state and --fixture both say where the walk starts")
    cache_tag = name_caller(args.handle, args.node)
    if args.list:
        for walk in gallery.WALKS[args.door]:
            print(walk[0])
        return
    if not args.walk or not args.output:
        parser.error("a walk and an output path are required")

    screen = capture_walk(args.door, args.walk, args.width, args.height,
                          args.page, args.preset, args.fresh, args.fixture,
                          args.setup, args.expect, cache_tag, args.state)
    # Bytes, not text: `write_text` turns the door's CR LF into CR CR LF on
    # Windows, which renders as a blank line between every terminal row.
    #
    # The door's own stdout is already in text mode when it runs on Windows,
    # so a row it ends with CR LF reaches this pipe as CR CR LF -- a Windows
    # build artifact, not what a caller's terminal is sent. One CR per row,
    # so the committed capture is the same bytes wherever it was taken.
    body = re.sub("\r+\n", "\r\n", screen)
    args.output.write_bytes(body.encode("utf-8"))
    print(f"wrote {args.output} ({body.count(chr(10)) + 1} rows)")


if __name__ == "__main__":
    main()
