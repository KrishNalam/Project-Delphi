"""Delphi's two parts from the command line.

    .venv/bin/python jobs.py find     # search, rank, add new jobs to jobs/opportunities.md (find.py)
    .venv/bin/python jobs.py apply    # apply to the jobs on that list (autoapply.py)
    .venv/bin/python jobs.py go       # find, then apply

Applying submits without asking you: an agent looks at each filled form before it's sent. Only one apply run goes at a
time; a second start says so and ends.
"""
import logging
import sys

from config import PROFILE


def main(command):
    if command not in ("find", "apply", "go"):
        sys.exit(__doc__)
    # Without these two lists, a company you don't want would be treated like any other.
    if missing := [key for key in ("never_apply", "apply_yourself") if PROFILE.get(key) is None]:
        sys.exit(f"profile.yaml needs {' and '.join(missing)}: a list of companies, or [] for none.")
    if command in ("find", "go"):
        import find
        find.run()
    if command in ("apply", "go"):
        import autoapply
        return autoapply.run()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(main(sys.argv[1] if len(sys.argv) == 2 else ""))
