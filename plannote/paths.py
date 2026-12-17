"""路径与常量。所有数据只写到 DATA，绝不覆盖旧版 %LOCALAPPDATA%\\CodexPlanNote 数据。"""
import hashlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("CROSS_PLAN_NOTE_DATA", Path(os.environ["LOCALAPPDATA"]) / "CrossPlanNote-Fusion"))
DB = DATA / "notes.sqlite"
CONFIG = ROOT / "config.toml"          # 本地配置（含 DeepSeek Key），已 gitignore；模板见 config.example.toml
PYTHON = str(Path(sys.executable).with_name("python.exe"))
PYTHONW = str(Path(sys.executable).with_name("pythonw.exe"))

# 与旧版（端口 48761、Local\\CodexPlanNoteTitleButton）错开，保证可并存
PORT = 48791
BUTTON_MUTEX = "Local\\PlanNoteFusionButton"
DAEMON_MUTEX = "Local\\PlanNoteFusionDaemon"
WINDOW_TITLE = "方案便签"

# The launcher sets both variables before importing any application module.
PREVIEW = os.environ.get("CROSS_PLAN_NOTE_PREVIEW") == "1"
if PREVIEW:
    PORT = 48781
    suffix = "HandoffPreview-" + hashlib.sha256(os.path.normcase(str(DATA.resolve())).encode()).hexdigest()[:24]
    BUTTON_MUTEX += suffix
    DAEMON_MUTEX += suffix
    WINDOW_TITLE += " · 交接预览"
    if "CROSS_PLAN_NOTE_DATA" not in os.environ or DATA.resolve() == (
        Path(os.environ["LOCALAPPDATA"]) / "CrossPlanNote"
    ).resolve():
        raise RuntimeError("交接预览需要独立数据目录")

FORBIDDEN = (Path(os.environ["LOCALAPPDATA"]) / "CodexPlanNote",)


def ensure_data() -> Path:
    resolved_data = DATA.resolve(strict=False)
    for bad in FORBIDDEN:
        resolved_bad = bad.resolve(strict=False)
        if resolved_data == resolved_bad or resolved_bad in resolved_data.parents:
            raise RuntimeError("数据目录不能指向旧版方案便签目录")
    DATA.mkdir(parents=True, exist_ok=True)
    return DATA
