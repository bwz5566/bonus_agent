"""Durable single-file writes and verified group publication."""
from contextlib import ExitStack, contextmanager
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import time


_BACKOFF = (0.05, 0.1, 0.2, 0.4)


def _retry(operation, *args, delays=None, retry_on=(5, 32, 33)):
    if delays is None:
        delays = iter(_BACKOFF)
    while True:
        try:
            return operation(*args)
        except OSError as exc:
            if getattr(exc, "winerror", None) not in retry_on:
                raise
            delay = next(delays, None)
            if delay is None:
                raise
            time.sleep(delay)


def _read_error_code(path):
    """The Windows CRT can map both a sharing violation and denied access to errno 13.

    Repeat only the normal read-open under the current account, never read
    bytes from this probe or request additional privileges. A successful probe
    cannot establish the cause of an earlier failure.
    """
    from ctypes import WinDLL, get_last_error
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPVOID
    kernel = WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = (LPCWSTR, DWORD, DWORD, LPVOID, DWORD, DWORD, HANDLE)
    open_file.restype = HANDLE
    close = kernel.CloseHandle
    close.argtypes = (HANDLE,)
    close.restype = BOOL
    # GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, OPEN_EXISTING
    handle = open_file(os.fspath(path), 0x80000000, 3, None, 3, 0, None)
    if handle == HANDLE(-1).value:
        return get_last_error()
    close(handle)
    return None


def output_reader():
    """Bound the combined lock delay of an entire delivery, including large sets."""
    delays = iter(_BACKOFF)

    def read(operation, path):
        def attempt():
            try:
                return operation(path)
            except PermissionError as exc:
                if os.name == "nt" and getattr(exc, "winerror", None) is None:
                    try:
                        code = _read_error_code(path)
                    except (ValueError, OSError, AttributeError):
                        code = None
                    if code in (5, 32, 33):
                        exc.winerror = code
                raise
        return _retry(attempt, delays=delays, retry_on=(32, 33))

    return read


def read_state_text(path):
    """Retry a confirmed sharing conflict on the read alone, never the RPC."""
    return output_reader()(lambda file: file.read_text(encoding="utf-8"), path)


def storage_denial(error):
    """Distinguish OS file errors from an explicit application permission check."""
    return isinstance(error, PermissionError) and (
        error.errno is not None or error.filename is not None or getattr(error, "winerror", None) is not None
    )


def _replace(source, target):
    _retry(os.replace, source, target)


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


_PENDING = (".basis_candidate_", ".result_candidate_", ".results-", ".bonus-publish-", ".bonus-rollback-", ".bonus-archive-")


def is_pending_artifact(relative):
    """Private working files must never become Web download targets."""
    return any(p.lower().startswith(_PENDING) or p.lower().endswith(".tmp") for p in Path(relative).parts)


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def _probe_existing(path):
    with path.open("rb") as stream:
        stream.read(1)


@contextmanager
def _candidate(source, target, read):
    """Keep private generation isolated until the files are ready for promotion.

    A same-volume rename on Windows carries the ACL of the private staging
    directory. Create a sibling just like any other output, without editing
    ACLs or asking for additional permissions.
    """
    if os.name != "nt":
        yield source, read(_digest, source)
        return

    fd, filename = tempfile.mkstemp(prefix=".bonus-publish-", suffix=".tmp", dir=target.parent)
    sibling = Path(filename)
    try:
        expected = hashlib.sha256()
        with os.fdopen(fd, "wb") as dest, read(lambda p: p.open("rb"), source) as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                expected.update(block)
                dest.write(block)
            dest.flush()
            os.fsync(dest.fileno())
        yield sibling, expected.digest()
    finally:
        sibling.unlink(missing_ok=True)


def _preserve_destination(source, target, backup):
    """Use Windows ReplaceFile without ignoring ACL or stream merge failures."""
    from ctypes import WinDLL, WinError, get_last_error
    from ctypes.wintypes import BOOL, DWORD, LPCWSTR, LPVOID
    replace = WinDLL("kernel32", use_last_error=True).ReplaceFileW
    replace.argtypes = (LPCWSTR, LPCWSTR, LPCWSTR, DWORD, LPVOID, LPVOID)
    replace.restype = BOOL
    if not replace(os.fspath(target), os.fspath(source), os.fspath(backup) if backup else None, 0, None, None):
        raise WinError(get_last_error())


def _promote(source, target, backup):
    if os.name != "nt":
        if backup is not None:
            shutil.copy2(target, backup)
        _replace(source, target)
    elif backup is None:
        # Windows rename refuses to overwrite a file that appeared after
        # preflight. The sibling already has the output directory's ACL.
        _retry(os.rename, source, target)
    else:
        # Preserve file-specific protection on an existing target. The
        # original file becomes the backup, with its original permissions.
        _retry(_preserve_destination, source, target, backup)


def publish_staged(staging, target_dir, artifacts, verify, *, verified=None):
    """Publish a validated group under the caller's exclusive case lock.

    Keep backups separate from the candidates. Verify the promoted bytes
    before returning a generation for registration in the case record. Keep
    the verified identities until registration so a later read cannot bless
    a file that was changed after publication.
    """
    staging, target_dir = Path(staging), Path(target_dir)
    sources = {k: Path(p) for k, p in artifacts.items()}
    targets = {k: target_dir / p.name for k, p in sources.items()}
    if (not sources or staging.resolve() == target_dir.resolve()
            or len(set(targets.values())) != len(sources)
            or any(p.parent != staging or p.is_symlink() or not p.is_file() for p in sources.values())
            or any(p.is_symlink() or (p.exists() and not p.is_file()) for p in targets.values())):
        raise ValueError("候选报表不完整、重名或不在独立的发布目录。")
    read = output_reader()
    existing = set()
    for key, path in targets.items():
        if path.exists():
            try:
                read(_probe_existing, path)
            except PermissionError as exc:
                hint = ("请关闭占用文件的程序后重试。" if getattr(exc, "winerror", None) in (32, 33)
                        else "请检查核算服务对这个文件的读取权限。")
                raise PermissionError(f"无法读取旧版《{path.name}》，本组文件均未替换。{hint}") from exc
            existing.add(key)
    verify()
    with ExitStack() as cleanup:
        prepared = {k: cleanup.enter_context(_candidate(src, targets[k], read)) for k, src in sources.items()}
        # Do not place recovery copies under the caller's TemporaryDirectory.
        # If rollback itself fails they must survive its cleanup.
        folder = Path(tempfile.mkdtemp(prefix=".bonus-rollback-", dir=target_dir)) if existing else None
        backups = {k: folder / targets[k].name for k in existing}
        promoted = []
        keep = False
        try:
            for key, (candidate, _) in prepared.items():
                try:
                    _promote(candidate, targets[key], backups.get(key))
                except OSError as exc:
                    # ReplaceFileW error 1177 can move the original to its
                    # backup without moving the replacement into place.
                    if (getattr(exc, "winerror", None) == 1177 and key in backups
                            and backups[key].is_file() and not targets[key].exists()):
                        promoted.append(key)
                    raise
                promoted.append(key)
            verify()
            for key, (_, expected) in prepared.items():
                if read(_digest, targets[key]) != expected:
                    raise ValueError(f"《{targets[key].name}》发布后的内容与已核对文件不一致。")
        except BaseException as failure:
            failed = []
            for key in reversed(promoted):
                try:
                    if key in backups:
                        _replace(backups[key], targets[key])
                    else:
                        targets[key].unlink(missing_ok=True)
                except OSError:
                    failed.append(targets[key].name)
            if failed:
                keep = True
                note = f"请保留并核对恢复目录 {folder.name}。" if folder else ""
                raise OSError("恢复上版文件未完成，请勿使用本轮报表。" + note + "涉及文件 " + "、".join(failed)) from failure
            raise
        finally:
            if folder is not None and not keep:
                for backup in backups.values():
                    backup.unlink(missing_ok=True)
                folder.rmdir()
    if verified is not None:
        verified.update({key: (targets[key].name, digest.hex()) for key, (_, digest) in prepared.items()})
    return targets
