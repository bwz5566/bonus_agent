"""Durable replacement: an interrupted write cannot truncate the previous snapshot."""
import os
import tempfile
import time
import shutil
from pathlib import Path


def _replace(source,target):
    for delay in (0.05,0.1,0.2,0.4,None):
        try:os.replace(source,target);return
        except OSError as exc:
            if delay is None or getattr(exc,'winerror',None) not in (5,32,33):raise
            time.sleep(delay)


def write_text(path: Path, text: str):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=path.name+'.',suffix='.tmp',dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8',newline='\n') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        # Windows readers and file scanners can temporarily deny rename/delete
        # sharing. Keep the completed temp file and retry only that replacement.
        _replace(temp,path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def publish_staged(staging, target_dir, artifacts, verify):
    """Promote a complete, locally checked generation of result artifacts.

    The caller holds the case lock. Keep previous official bytes until all
    candidates are ready; roll back the promoted paths if a version/source
    gate or filesystem replacement fails. The staging dir is case-local.
    """
    staging=Path(staging);target_dir=Path(target_dir)
    sources={k:Path(p) for k,p in artifacts.items()}
    if any(p.parent!=staging or not p.is_file() for p in sources.values()) or len({p.name for p in sources.values()})!=len(sources):
        raise ValueError('候选报表不完整或不在当前发布目录')
    targets={k:target_dir/p.name for k,p in sources.items()}
    backups={};promoted=[]
    for key,target in targets.items():
        if target.exists():
            backup=staging/(target.name+'.previous')
            shutil.copyfile(target,backup);backups[key]=backup
    verify()
    try:
        for key,source in sources.items():
            _replace(source,targets[key]);promoted.append(key)
        verify()
    except BaseException:
        for key in reversed(promoted):
            if key in backups:_replace(backups[key],targets[key])
            else:targets[key].unlink(missing_ok=True)
        raise
    return targets
