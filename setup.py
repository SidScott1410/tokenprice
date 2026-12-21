"""Bundle the price snapshot into the wheel.

The feed lives at the repo root in prices/ (CI commits it hourly and the raw
GitHub URL serves it), which sits outside the tokenprice package. This build
step copies the top-level snapshot files into tokenprice/_snapshot so that
`pip install git+https://github.com/SidScott1410/tokenprice.git` works offline.
History (prices/history/) is left out to keep the wheel small.
"""
import shutil
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py

HERE = Path(__file__).resolve().parent
SNAPSHOT_FILES = ["latest.json", "litellm.json", "markup.json", "spread.json", "summary.json"]


class build_py_with_snapshot(build_py):
    def run(self):
        super().run()
        src = HERE / "prices"
        if not (src / "latest.json").exists():
            raise SystemExit("prices/latest.json missing: cannot bundle the offline snapshot")
        dest = Path(self.build_lib) / "tokenprice" / "_snapshot"
        dest.mkdir(parents=True, exist_ok=True)
        for name in SNAPSHOT_FILES:
            if (src / name).exists():
                shutil.copy2(src / name, dest / name)


setup(cmdclass={"build_py": build_py_with_snapshot})
