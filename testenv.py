"""Import this first in every test: Delphi then runs on an empty temporary folder with a made-up person, so no test can
read or write your real database, answers, resume or applied.csv."""
import atexit
import os
import shutil
import tempfile
from pathlib import Path

DATA = Path(tempfile.mkdtemp(prefix="delphi-test-"))
atexit.register(shutil.rmtree, DATA, ignore_errors=True)
for name in [n for n in os.environ if n.startswith(("DELPHI_", "TELEGRAM_", "WORKDAY_", "VNC_", "AGENTSURF_"))
             or n in ("RESUME_PDF", "HEADLESS", "ANTHROPIC_API_KEY", "COVER_LETTER", "CONFIRM_BEFORE_SUBMIT")]:
    del os.environ[name]
os.environ["DELPHI_DATA"] = str(DATA)
# No test reaches the real tools either: these don't exist unless a test puts a stand-in there.
os.environ["AGENTSURF_BIN"], os.environ["YGG_BIN"] = str(DATA / "bin/agentsurf"), str(DATA / "bin/ygg")
(DATA / "resume.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
(DATA / "resume.txt").write_text("Ada Lovelace. Python backend developer.")
(DATA / "profile.yaml").write_text(f"""
first_name: Ada
last_name: Lovelace
email: ada@example.com
city: Toronto, ON, Canada
resume_pdf: {DATA}/resume.pdf
resume_text_file: {DATA}/resume.txt
resume_text: an older resume
never_apply: [Initech]
apply_yourself: [Hooli, Massive Dynamic]
apply_notes: Ada's own notes.
""")
