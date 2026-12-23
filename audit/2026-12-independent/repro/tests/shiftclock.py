"""pytest plugin: shift the wall clock by a constant so 'now' is SHIFT_TO at start. Load with -p shiftclock (before netbbs)."""
import os, time, datetime as D
_t, _ns, _gm, _lt, _sf = time.time, time.time_ns, time.gmtime, time.localtime, time.strftime
_target = D.datetime.fromisoformat(os.environ["SHIFT_TO"]).replace(tzinfo=D.timezone.utc)
# fixed anchor day so every xdist worker agrees
_base = os.environ.setdefault("SHIFT_BASE", repr(_t()))
OFF = _target.timestamp() - float(_base)
RD, RDT = D.date, D.datetime
class MD(type):
    def __instancecheck__(c, o): return isinstance(o, RD)
    def __subclasscheck__(c, s): return issubclass(s, RD)
class MDT(type):
    def __instancecheck__(c, o): return isinstance(o, RDT)
    def __subclasscheck__(c, s): return issubclass(s, RDT)
class datetime(RDT, metaclass=MDT):
    @classmethod
    def now(c, tz=None): return c.fromtimestamp(_t() + OFF, tz)
    @classmethod
    def utcnow(c): return c.fromtimestamp(_t() + OFF, D.timezone.utc).replace(tzinfo=None)
    @classmethod
    def today(c): return c.fromtimestamp(_t() + OFF)
class date(RD, metaclass=MD):
    @classmethod
    def today(c): return c.fromtimestamp(_t() + OFF)
D.datetime, D.date = datetime, date
time.time = lambda: _t() + OFF
time.time_ns = lambda: _ns() + int(OFF * 1e9)
time.gmtime = lambda s=None: _gm(_t() + OFF if s is None else s)
time.localtime = lambda s=None: _lt(_t() + OFF if s is None else s)
time.strftime = lambda f, t=None: _sf(f, time.localtime() if t is None else t)
