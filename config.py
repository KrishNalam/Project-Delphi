"""Loads .env secrets and profile.yaml. Everything else imports from here."""
import os
from pathlib import Path

import yaml

CODE = Path(__file__).parent
# Everything personal (.env, profile.yaml, answers.json, applied.csv, delphi.db, jobs/, applications/) is read and
# written here. The tests point DELPHI_DATA at an empty folder, so they never touch the real files.
ROOT = Path(os.environ.get("DELPHI_DATA") or CODE)
FROM_DOTENV = set()  # names set from .env: kept from the applying agent, which doesn't need our keys

for line in (ROOT / ".env").read_text().splitlines() if (ROOT / ".env").exists() else []:
    key, sep, value = line.partition("=")
    if sep and not key.strip().startswith("#") and key.strip() not in os.environ:
        os.environ[key.strip()] = value.strip().strip("\"'")
        FROM_DOTENV.add(key.strip())

PROFILE = yaml.safe_load((ROOT / "profile.yaml").read_text()) or {} if (ROOT / "profile.yaml").exists() else {}
if PROFILE.get("resume_text_file"):  # one resume, kept elsewhere: ranking and forms both read it as it is now
    PROFILE["resume_text"] = Path(PROFILE["resume_text_file"]).expanduser().read_text()


def env(key, default=None):
    return os.environ.get(key) or default
