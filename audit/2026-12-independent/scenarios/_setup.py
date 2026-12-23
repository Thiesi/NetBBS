import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "harness"))
from ui import *  # noqa
PORT = int(sys.argv[1]); DB = sys.argv[2]; use_db(PORT, DB)
SYSOP, SYSOP_PW = sys.argv[3], sys.argv[4]
