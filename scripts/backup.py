"""Create a local private snapshot before deployment. Stop scheduling first."""
import json
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path


def snapshot(root):
    dest = root / "data/backups" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    dest.mkdir(parents=True, exist_ok=False)
    db = root / "data/qq.db"
    if db.exists():
        source = sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True)
        target = sqlite3.connect(dest / "qq.db")
        try:
            source.backup(target)
            if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError("数据库备份校验失败")
        finally:
            source.close()
            target.close()
    for path in (root / "plugins").glob(".*_state.json"):
        shutil.copy2(path, dest / path.name)
    (dest/"manifest.json").write_text(json.dumps({"time":datetime.now().isoformat(),
        "database":"data/qq.db","files":sorted(p.name for p in dest.iterdir())}), "utf8")
    return dest


if __name__ == "__main__":
    print(snapshot(Path(__file__).resolve().parents[1]))
