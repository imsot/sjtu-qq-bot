"""Run only project code and test fixtures. Never load live user configuration."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def main():
    repo = Path(__file__).resolve().parents[1]
    env = {k:v for k,v in os.environ.items() if k.upper() in {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "APPDATA", "LOCALAPPDATA",
        "USERPROFILE", "TEMP", "TMP", "HOME", "COMSPEC", "LANG", "TZ"}}
    env["PYTHONUTF8"] = "1"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for pattern in ("bot/*.py", "plugins/*.py", "plugins/*.user.js", "selftest*.py",
                        "tests/test_*.py", "scripts/watchdog.py"):
            for src in repo.glob(pattern):
                dst = root / src.relative_to(repo)
                dst.parent.mkdir(exist_ok=True)
                shutil.copyfile(src, dst)
        files = sorted(root.glob("selftest*.py")) + sorted(root.glob("tests/test_*.py"))
        for test in files:
            print(f"Running {test.name}", flush=True)
            subprocess.run([sys.executable, "-B", str(test)], cwd=root, check=True, timeout=90, env=env)
        print(f"PASS {len(files)} suites")


if __name__ == "__main__":
    main()
