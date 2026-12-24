"""Play a Voidrunner board or a War Dialer season for the website's captures.

    python scripts/website_play_door_world.py voidrunner --repo ../Voidrunner build/world-voidrunner
    python scripts/website_play_door_world.py war_dialer --repo ../WarDialer build/world-war_dialer

A new career photographs as empty states, and the galleries' fixtures are one
fight or one season boundary deep. This plays instead: several callers, for
weeks of the game's own time, by calling the game's own functions with simple
players. No row and no save field is written that playing did not write; the
one thing given is the clock, so that the last day played is today (or, for
Voidrunner, the day the gallery pins).

Voidrunner's players are the pilots in that repository's
`tools/career_sim.py`. War Dialer's are the ones below, after the policies in
its `scripts/war_dialer_balance.py`.

`--cliffhanger` stops at the moment a caller would want to come back to. For
Voidrunner the photographed pilot flies on until a raider attacks, and the
career is left there, as a dropped connection leaves it. For War Dialer the
caller has not called since yesterday, so what the others did in the meantime
is waiting unread.

The result is a state directory for `website_capture_door_screen.py --state`.
"""

from __future__ import annotations

import argparse
import datetime
import importlib.util
import pathlib
import random
import shutil
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
BUNDLED = ROOT / "src/netbbs/doors/bundled"

#: The day the Voidrunner gallery pins for the dispatch, the jumps and the Regatta.
PINNED_DAY = datetime.date(2026, 11, 22)
#: user id, callsign, kind of pilot, days flown in the career, days in the Regatta.
PILOTS = ((1, "nova", "careful", 62, 14), (2, "Kilobaud", "trader", 90, 21),
          (3, "Nightline", "contractor", 48, 9), (4, "Marrow", "explorer", 75, 17),
          (5, "tin whistle", "smuggler", 30, 0))
#: user id, handle, hour of the daily visit, days missed in every seven.
CREWS = ((1, "nova", 19, ()), (2, "Kilobaud", 7, ()), (3, "Nightline", 23, (2, 5)),
         (4, "Marrow", 12, (1, 3, 6)), (5, "tin whistle", 16, (0, 2, 4)))
#: Turns the caller being photographed has used today.
TURNS_TODAY = 6


class Attacked(Exception):
    """The pilot being photographed has a fight on the screen."""


def load(path: pathlib.Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def fly_into_a_fight(pilot, days: int) -> None:
    def attacked(_text, _offered):
        raise Attacked

    pilot.fight = attacked
    try:
        pilot.fly(pilot.world.save.turn + days)
    except Attacked:
        return
    raise SystemExit(f"no raider in {days} more days; try another --seed")


def play_voidrunner(repo: pathlib.Path, state: pathlib.Path, seed: int, cliffhanger: bool) -> None:
    sim = load(repo / "tools/career_sim.py", "career_sim")
    saves = state / "saves"
    month = f"{PINNED_DAY:%Y-%m}"
    # The caller being photographed goes last: the others' records are the board
    # they come back to.
    for user_id, handle, kind, days, regatta_days in sorted(PILOTS, reverse=True):
        for regatta in (False, True):
            length = regatta_days if regatta else days
            if not length:
                continue
            vr = sim.load_door(str(BUNDLED / "voidrunner.py"))
            pilot = sim.Pilot(vr, kind, seed + user_id, factions=True)
            world, target = pilot.world, saves
            if regatta:
                target = vr.regatta_dir(saves, month)
                world.reset(vr.new_regatta_career(world.save, month))
            world.save.pilot.handle = handle
            world.dispatch_clock = lambda: (PINNED_DAY.toordinal()
                                            - max(0, length - world.save.turn) // sim.JUMPS_PER_REAL_DAY)
            target.mkdir(parents=True, exist_ok=True)
            result = pilot.fly(length)
            vr.persist(world, target, user_id)
            if cliffhanger and user_id == PILOTS[0][0] and not regatta:
                # Saved as the door saves: at each commit, and not at the end.
                world._checkpoint = lambda current: vr.persist(current, target, user_id)
                fly_into_a_fight(pilot, 60)
            print(f"{handle:12} {'regatta' if regatta else 'career':8} day {world.save.turn:3}  "
                  f"{world.save.pilot.credits:>7}cr  {world.save.ship.hull_class:10} {result['outcome']}")


def take_turn(wd, conn, player, turn: int, now, rng) -> None:
    """One turn, the way a caller who reads the odds might spend it."""
    leads = [lead for lead in wd.read_leads(conn, player.user_id, now)
             if wd.success_chance(player.crew, lead.difficulty) >= .5]
    open_ring = [e for e in wd.list_exchanges(conn, player.user_id)
                 if e.controller_user_id != player.user_id
                 and wd.success_chance(player.crew, wd.exchange_defense(e)) >= .5
                 and player.cash >= wd.capture_cost(e)]
    if player.heat > wd.HEAT_BUST_THRESHOLD - 15:
        wd.resolve_trade_warez(conn, player, now, rng)  # a trade cools the lines
    elif player.rig < len(wd.RIGS) - 1 and player.cash >= wd.RIGS[player.rig + 1][1] + 150:
        wd.resolve_crew_purchase(conn, player, now, wd.CrewChoice("rig"))
    elif not player.specialty and player.cash >= 300:
        wd.resolve_crew_purchase(conn, player, now, wd.CrewChoice(("phreakers", "fixers", "lookouts")[player.user_id % 3]))
    elif turn % 5 == 1 and open_ring and player.crew >= 4:
        wd.resolve_root_exchange(conn, player, min(open_ring, key=wd.exchange_defense).id, now, rng)
    elif turn % 7 == 3 and (targets := wd.list_raid_targets(conn, player, now)):
        wd.resolve_raid(conn, player, targets[0].user_id, now, rng)
    elif turn % 6 == 5 and player.crew >= 3:
        fits = [index for index, job in enumerate(wd.JOBS) if wd.success_chance(player.crew, job[1]) >= .45]
        wd.resolve_job(conn, player, now, rng, choice=wd.JobChoice(max(fits, default=0), 0))
    elif leads and turn % 5 != 4:
        wd.resolve_lead(conn, player, max(leads, key=lambda lead: wd.lead_terms(lead)[4]), now, rng)
        if wd.dig_terms(player) and player.heat + wd.DIG_HEAT <= wd.HEAT_BUST_THRESHOLD:
            wd.resolve_dig(conn, player, now, rng)
        if player.line_banked:
            wd.resolve_hang_up(conn, player, now)
    elif player.cash >= wd.recruit_cost(player) and turn % 2:
        wd.resolve_recruit(conn, player, now)
    else:
        wd.resolve_dial(conn, player, now, rng)


def play_war_dialer(_repo: pathlib.Path, state: pathlib.Path, seed: int, cliffhanger: bool) -> None:
    wd = load(BUNDLED / "war_dialer.py", "war_dialer_world")
    now = wd.now_utc()
    # One whole season behind them and seventeen days of this one.
    start = now - wd.SEASON - 17 * wd.DAY - datetime.timedelta(hours=6)
    rng = random.Random(seed)
    conn = wd.connect(state / "war-dialer.db")
    try:
        wd.ensure_schema(conn)
        wd.get_or_create_season_anchor(conn, start)
        wd.ensure_exchanges_seeded(conn, 1, start)
        visits, last = [], wd.SEASON.days + 17
        for day in range(last + 1):
            midnight = start + day * wd.DAY
            for user_id, handle, hour, missed in CREWS:
                if day < last and day % 7 in missed:
                    continue
                at = midnight.replace(hour=hour, minute=rng.randrange(40))
                if at < start:
                    at += wd.DAY
                if day == last and user_id == CREWS[0][0]:
                    continue
                if at < now - datetime.timedelta(hours=1):
                    visits.append((at, user_id, handle, wd.TURNS_PER_DAY))
        # The last visit is the one being photographed, a few minutes old. The
        # turns refill a day after the first of them, so the one before it has
        # to be further back than that.
        me = CREWS[0]
        visits = [v for v in visits if v[1] != me[0] or v[0] < now - datetime.timedelta(hours=25)]
        if not cliffhanger:
            visits.append((now - datetime.timedelta(minutes=5), me[0], me[1], TURNS_TODAY))
        for at, user_id, handle, turns in sorted(visits):
            wd.load_or_create_player(conn, user_id, handle, at, wd.current_world_season(conn, at))
            wd.mark_events_seen(conn, user_id, [e.id for e in wd.unseen_events(conn, user_id)], at)
            for turn in range(turns):
                when = at + datetime.timedelta(seconds=40 * turn)
                player = wd.refresh_player(conn, user_id, when)
                if player.turns_used >= wd.TURNS_PER_DAY:
                    break
                try:
                    take_turn(wd, conn, player, turn, when, rng)
                except wd.ActionRejected as refused:
                    print(f"{handle}: {refused}")
        for user_id, handle, *_rest in CREWS:
            player = wd.refresh_player(conn, user_id, now)
            held = sum(e.controller_user_id == user_id for e in wd.list_exchanges(conn))
            book = len(wd.read_leads(conn, user_id, now))
            print(f"{handle:12} season {player.season_number}  rank {wd.rank_score(player):5}  ${player.cash:<6} "
                  f"crew {player.crew:2}  rig {player.rig}  holds {held}  book {book}  heat {player.heat:.0f}  "
                  f"turns {player.turns_used}")
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("door", choices=("voidrunner", "war_dialer"))
    parser.add_argument("state", type=pathlib.Path, help="the directory to make")
    parser.add_argument("--repo", type=pathlib.Path, required=True,
                        help="the game's own repository, at the tag NetBBS bundles")
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--cliffhanger", action="store_true",
                        help="stop in a fight, or with a day's news unread (see above)")
    args = parser.parse_args()
    if (args.repo / f"{args.door}.py").read_bytes() != (BUNDLED / f"{args.door}.py").read_bytes():
        raise SystemExit(f"{args.repo} is not at the {args.door} NetBBS bundles; "
                         f"check it out at the tag in VENDORED.json")
    if args.state.exists():
        raise SystemExit(f"{args.state} exists; name a new directory or remove it first")
    args.state.mkdir(parents=True)
    try:
        {"voidrunner": play_voidrunner, "war_dialer": play_war_dialer}[args.door](
            args.repo, args.state, args.seed, args.cliffhanger)
    except BaseException:
        shutil.rmtree(args.state, ignore_errors=True)
        raise


if __name__ == "__main__":
    main()
