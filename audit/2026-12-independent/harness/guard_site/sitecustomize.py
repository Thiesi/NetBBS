"""PYTHONPATH entry: applies guard.py's lookup guard to every child interpreter."""
import pathlib, runpy
runpy.run_path(str(pathlib.Path(__file__).resolve().parents[1] / "guard.py"), run_name="audit_guard")
