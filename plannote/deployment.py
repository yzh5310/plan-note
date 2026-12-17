"""Local reversible snapshots. Never delete a source database or a fusion database."""
from pathlib import Path
import hashlib
import json
import os
import shutil
import sqlite3
import zipfile
from contextlib import closing
from datetime import datetime

ROOT = Path(__file__).resolve().parent.parent
LOCAL = Path(os.environ['LOCALAPPDATA'])


def backup():
    target = LOCAL / 'PlanNoteFusionBackups' / datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    target.mkdir(parents=True)
    manifest = {'created_at': datetime.now().astimezone().isoformat(), 'files': {}}
    for name in ('CodexPlanNote', 'CrossPlanNote', 'CrossPlanNote-Fusion'):
        source = LOCAL / name / 'notes.sqlite'
        if source.exists():
            dest = target / (name + '.sqlite')
            with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as src, closing(sqlite3.connect(dest)) as dst:
                src.backup(dst)
                if dst.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise RuntimeError('数据库备份校验失败：' + name)
            manifest['files'][dest.name] = hashlib.sha256(dest.read_bytes()).hexdigest()
    with zipfile.ZipFile(target / 'programs.zip', 'w', zipfile.ZIP_DEFLATED) as z:
        for folder, name in ((ROOT, 'plannote'),):
            if not folder.exists():
                continue
            for f in folder.rglob('*'):
                if f.is_file() and not any(p in ('.git', '__pycache__') for p in f.parts):
                    z.write(f, name + '/' + f.relative_to(folder).as_posix())
    entry_dir = target / 'entries'
    entry_dir.mkdir()
    desktop = Path(os.environ['USERPROFILE']) / 'Desktop'
    startup = Path(os.environ['APPDATA']) / 'Microsoft/Windows/Start Menu/Programs/Startup'
    for folder, prefix in ((desktop, 'desktop-'), (startup, 'startup-')):
        for f in folder.glob('*便签*.lnk'):
            shutil.copy2(f, entry_dir / (prefix + f.name))
    (target / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    (LOCAL / 'PlanNoteFusionBackups' / 'latest.txt').write_text(str(target), encoding='utf-8')
    return target


def bootstrap():
    from plannote import paths
    if paths.DATA != LOCAL / 'CrossPlanNote-Fusion' or paths.DB.exists():
        return
    # A named mutex protects first-run copying, including two launchers starting together.
    import win32event
    lock = win32event.CreateMutex(None, False, 'Local\\PlanNoteFusionBootstrap')
    try:
        if win32event.WaitForSingleObject(lock, 30000) not in (0, 128):
            raise RuntimeError('融合数据初始化仍在进行，请稍后再打开')
        try:
            if paths.DB.exists():
                return
            backup()
            paths.ensure_data()
            old = LOCAL / 'CrossPlanNote' / 'notes.sqlite'
            if old.exists():
                temporary = paths.DATA / 'bootstrap.sqlite'
                with closing(sqlite3.connect(old.as_uri() + '?mode=ro', uri=True)) as src, closing(sqlite3.connect(temporary)) as dst:
                    src.backup(dst)
                temporary.replace(paths.DB)
        finally:
            win32event.ReleaseMutex(lock)
    finally:
        lock.Close()
