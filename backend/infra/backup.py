"""Online snapshots and offline restores. Run python -m backend.infra.backup --help."""
import argparse
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone
from hashlib import file_digest, sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile
from threading import BoundedSemaphore
from uuid import uuid4
import zipfile
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile
from zlib import error as DeflateError

from .db import Database, SCHEMA_VERSION, close_databases_under
from .filestore import FileStore

DATABASE = "reimburse.sqlite3"
MANIFEST = "backup_manifest.json"
AREAS = ("originals", "derived", "ocr_staging")
DIGEST = re.compile(r"[0-9a-f]{64}")
CHUNK = 1024 * 1024
MAX_ARCHIVE = 512 * CHUNK
MAX_MEMBERS = 8192
MAX_MEMBER = 256 * CHUNK
MAX_EXPANDED = 1024 * CHUNK
MAX_MANIFEST = 4 * CHUNK
MAX_DIRECTORY = 2 * CHUNK
_VERIFY_SLOT = BoundedSemaphore(1)


@contextmanager
def workspace_lease(root, *, exclusive=False):
    """A sibling lock survives rename. A running API/backup holds a shared lease."""
    root = Path(root).resolve()
    root.parent.mkdir(parents=True, exist_ok=True)
    with (root.parent / ("." + root.name + ".lock")).open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import ctypes as c
                from ctypes import wintypes as w
                import msvcrt
                class Overlapped(c.Structure):
                    _fields_ = [("internal", c.c_size_t), ("high", c.c_size_t), ("offset", w.DWORD),
                                ("offset_high", w.DWORD), ("event", w.HANDLE)]
                acquire = c.WinDLL("kernel32", use_last_error=True).LockFileEx
                acquire.argtypes = [w.HANDLE, w.DWORD, w.DWORD, w.DWORD, w.DWORD, c.POINTER(Overlapped)]
                flags = 1 | (2 if exclusive else 0)  # FAIL_IMMEDIATELY, EXCLUSIVE_LOCK
                if not acquire(msvcrt.get_osfhandle(lock.fileno()), flags, 0, 1, 0, c.byref(Overlapped())):
                    raise c.WinError(c.get_last_error())
            else:
                import fcntl
                mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
                fcntl.flock(lock, mode | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("数据目录正在使用，请先退出报销台或等待备份结束") from None
        yield


def _readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=20)


def _hash(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _check_integrity(db):
    db.execute("PRAGMA trusted_schema=OFF")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("SQLite 完整性校验失败")


def _index(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    _check_version(version)
    if version >= 18:
        db.execute("SELECT expense_id,sha256 FROM ignored_candidates LIMIT 0")
        db.execute("SELECT transaction_id FROM attachments LIMIT 0")
    if version >= 16:
        # Progress and payout history live entirely in the SQLite snapshot.
        db.execute("""SELECT progress,legacy_sealed,sealed,submitted_amount_cents,submitted_at,
                   reimbursed_at,state_version,amount_version FROM expenses LIMIT 0""")
        db.execute("""SELECT idempotency_key,received_amount_cents,matched_items_json,
                   difference_cents,created_at FROM payout_reconciliations LIMIT 0""")
    files = {}
    queries = ("SELECT sha256 FROM sources",
               "SELECT DISTINCT copy_hash FROM attachments WHERE copy_hash IS NOT NULL",
               "SELECT DISTINCT ocr_copy_hash FROM recognition_jobs WHERE ocr_copy_hash IS NOT NULL "
               "AND status IN ('queued','running')")
    for area, query in zip(AREAS, queries):
        for (digest,) in db.execute(query):
            if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
                raise ValueError("SQLite 包含无效的文件哈希")
            files[f"{area}/{digest[:2]}/{digest}"] = digest
    return version, files


def _check_version(version):
    if type(version) is not int or not 0 <= version <= SCHEMA_VERSION:
        raise ValueError(f"不支持的 schema_version（本程序最高支持 {SCHEMA_VERSION}）")


def _counts(files):
    return {area: sum(path.startswith(area + "/") for path in files) for area in AREAS}


def backup_filename():
    return datetime.now().strftime("backup-%Y%m%d-%H%M%S.zip")


def create_backup(data_dir, destination=None):
    with active_workspace(data_dir):
        return _create_backup(data_dir, destination)


def _create_backup(data_dir, destination):
    root = Path(data_dir).resolve()
    dest = Path(destination) if destination else root / "backups" / backup_filename()
    if not (root / DATABASE).is_file():
        raise ValueError("找不到报销数据库")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp)
        snap = stage / DATABASE
        # All publications and GC use BEGIN IMMEDIATE. Pin the referenced inodes
        # before releasing that lock; ZIP compression never stalls incoming writes.
        with closing(_readonly(root / DATABASE)) as live:
            with Database(root / DATABASE, pool_size=0).transaction(write=True):
                live.execute("BEGIN")
                live.execute("PRAGMA trusted_schema=OFF")
                version, files = _index(live)
                for member, digest in files.items():
                    src = FileStore.path(root / member.split("/")[0], digest)
                    pinned = stage / member
                    pinned.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        os.link(src, pinned)
                    except OSError:
                        shutil.copyfile(src, pinned)
            # The read transaction sees the same WAL snapshot after writers resume.
            with closing(sqlite3.connect(snap)) as db:
                live.backup(db)
                _check_integrity(db)
        manifest = {"format_version": 1, "schema_version": version,
                    "created_at": datetime.now(timezone.utc).isoformat(), "sqlite_sha256": _hash(snap),
                    "files": files, "counts": _counts(files), "excluded": ["settings.json"]}
        manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode()
        sizes = [len(manifest_bytes), snap.stat().st_size, *((stage / name).stat().st_size for name in files)]
        if (len(sizes) > MAX_MEMBERS or max(sizes) > MAX_MEMBER or sum(sizes) > MAX_EXPANDED
                or len(manifest_bytes) > MAX_MANIFEST):
            raise ValueError("材料库超过备份大小或成员数量上限")
        archive = stage / "snapshot.zip"
        with ZipFile(archive, "w", ZIP_DEFLATED, compresslevel=3) as out:
            out.write(snap, DATABASE)
            for member, digest in files.items():
                with (stage / member).open("rb") as source, out.open(member, "w", force_zip64=True) as target:
                    if _copy_hash(source, target) != digest:
                        raise ValueError(f"材料 SHA-256 不匹配：{member}")
            out.writestr(MANIFEST, manifest_bytes)
        if archive.stat().st_size > MAX_ARCHIVE:
            raise ValueError("备份 ZIP 超过压缩包大小上限")
        # Exclusive publication prevents accidental replacement of a good backup.
        if os.name == "nt":
            os.rename(archive, dest)
        else:
            os.link(archive, dest)
    return dest


def _copy_hash(source, target, limit=None):
    digest = sha256()
    copied = 0
    while chunk := source.read(CHUNK):
        copied += len(chunk)
        if limit is not None and copied > limit:
            raise ValueError("解压数据超过成员字节预算")
        digest.update(chunk)
        target.write(chunk)
    return digest.hexdigest()


def _unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("清单存在重复字段")
        obj[key] = value
    return obj


def _unpack(archive, stage):
    if isinstance(archive, bytes):
        if len(archive) > MAX_ARCHIVE:
            raise ValueError("备份 ZIP 超过压缩包大小上限")
        opened = BytesIO(archive)
    elif hasattr(archive, "seek"):
        opened = nullcontext(archive)
    else:
        opened = Path(archive).open("rb")
    with opened as stream:
        if stream.seek(0, os.SEEK_END) > MAX_ARCHIVE:
            raise ValueError("备份 ZIP 超过压缩包大小上限")
        # Bound central-directory memory before ZipFile materializes ZipInfo objects.
        end = zipfile._EndRecData(stream)
        if not end:
            raise BadZipFile("备份 ZIP 目录无效")
        if end[zipfile._ECD_ENTRIES_TOTAL] > MAX_MEMBERS or end[zipfile._ECD_SIZE] > MAX_DIRECTORY:
            raise ValueError("备份 ZIP 成员数或中央目录大小超过上限")
        return _extract(stream, stage)


def _extract(stream, stage):
    with ZipFile(stream) as z:
        infos = z.infolist()
        if len(infos) > MAX_MEMBERS or sum(i.file_size for i in infos) > MAX_EXPANDED:
            raise ValueError("备份成员数或解压总量超出预算")
        names = set()
        for info in infos:
            name = info.orig_filename
            if info.file_size > MAX_MEMBER:
                raise ValueError(f"备份成员超出大小预算：{name}")
            if name in names or name != info.filename or stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError(f"重复或非法 ZIP 成员：{name}")
            if info.compress_type not in (0, ZIP_DEFLATED) or info.flag_bits & 1:
                raise ValueError(f"不支持此备份成员的压缩或加密方式：{name}")
            names.add(name)
            if name not in {MANIFEST, DATABASE}:
                parts = name.split("/")
                if (len(parts) != 3 or parts[0] not in AREAS or not DIGEST.fullmatch(parts[2])
                        or parts[1] != parts[2][:2]):
                    raise ValueError(f"非法备份路径：{name}")
        if not {MANIFEST, DATABASE} <= names or z.getinfo(MANIFEST).file_size > MAX_MANIFEST:
            raise ValueError("备份缺少数据库或有效清单")
        manifest = json.loads(z.read(MANIFEST), object_pairs_hook=_unique)
        if not isinstance(manifest, dict) or manifest.get("format_version") != 1:
            raise ValueError("备份格式版本无效")
        _check_version(manifest.get("schema_version"))
        files = manifest.get("files")
        if not isinstance(files, dict) or set(files) != names - {MANIFEST, DATABASE}:
            raise ValueError("ZIP 文件与清单不一致")
        if (manifest.get("counts") != _counts(files) or manifest.get("excluded") != ["settings.json"]
                or not isinstance(manifest.get("created_at"), str)):
            raise ValueError("清单统计或元数据不一致")
        datetime.fromisoformat(manifest["created_at"])
        if sum(i.file_size for i in z.infolist()) > shutil.disk_usage(stage).free:
            raise ValueError("验证备份所需的临时空间不足")
        for name, expected in {DATABASE: manifest.get("sqlite_sha256"), **files}.items():
            if name != DATABASE and name.split("/")[-1] != expected:
                raise ValueError(f"清单 SHA-256 不匹配：{name}")
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                with z.open(name) as source, path.open("xb") as output:
                    actual = _copy_hash(source, output, z.getinfo(name).file_size)
            except (BadZipFile, DeflateError):
                raise ValueError(f"ZIP 成员解压或 CRC 校验失败：{name}") from None
            if actual != expected:
                raise ValueError(f"SHA-256 不匹配：{name}")
    with closing(_readonly(stage / DATABASE)) as db:
        _check_version(db.execute("PRAGMA user_version").fetchone()[0])
        _check_integrity(db)
        version, indexed = _index(db)
    if indexed != files or manifest.get("schema_version") != version:
        raise ValueError("数据库引用或 schema_version 与清单不一致")
    return {"ok": True, "schema_version": version, "counts": _counts(files), "errors": []}


def verify_backup(zip_bytes_or_path):
    if not _VERIFY_SLOT.acquire(blocking=False):
        return {"ok": False, "errors": ["已有备份正在校验，请稍后重试"]}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            return _unpack(zip_bytes_or_path, Path(tmp))
    except (OSError, ValueError, TypeError, BadZipFile, DeflateError, RuntimeError, sqlite3.Error, EOFError) as exc:
        return {"ok": False, "errors": [str(exc)]}
    finally:
        _VERIFY_SLOT.release()


def _marker(target):
    return target.with_name("." + target.name + ".restore.json")


def _previous_dirs(target):
    return [p for p in target.parent.glob(target.name + ".previous-*")
            if re.fullmatch(re.escape(target.name) + r"\.previous-[0-9a-f]{32}", p.name)]


def _needs_recovery(target):
    return _marker(target).exists() or (not target.exists() and bool(_previous_dirs(target)))


def _write_marker(path, journal):
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            temp = Path(tmp.name)
            tmp.write(json.dumps(journal).encode())
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(temp, path)
    finally:
        if temp:
            temp.unlink(missing_ok=True)


def _verified_tree(root, expected):
    try:
        if root.resolve() != root or _hash(root / DATABASE) != expected:
            return False
        with closing(_readonly(root / DATABASE)) as db:
            _check_integrity(db)
            _, files = _index(db)
        return all((root / name).resolve() == root / name and _hash(root / name) == digest
                   for name, digest in files.items())
    except (OSError, ValueError, sqlite3.Error):
        return False


def _recover_locked(target):
    marker = _marker(target)
    if not marker.exists():
        if not target.exists() and (previous := _previous_dirs(target)):
            if len(previous) != 1 or not (previous[0] / DATABASE).is_file() or previous[0].resolve() != previous[0]:
                raise ValueError("活动目录缺失，无法唯一确定回滚库，请指定备份恢复")
            os.rename(previous[0], target)
        return
    journal = json.loads(marker.read_bytes())
    tx = journal.get("transaction", "")
    if not isinstance(tx, str) or not re.fullmatch("[0-9a-f]{32}", tx):
        raise ValueError("恢复事务标记无效")
    stage = target.with_name("." + target.name + ".stage-" + tx)
    old = target.with_name(target.name + ".previous-" + tx)
    expected = journal.get("sqlite_sha256", "")
    if (journal.get("staging") != stage.name or journal.get("previous") not in (None, old.name)
            or not isinstance(expected, str) or not DIGEST.fullmatch(expected)
            or any(path.resolve() != path for path in (stage, old))):
        raise ValueError("恢复事务路径或摘要无效")
    if not stage.exists() and target.exists() and _verified_tree(target, expected):
        marker.unlink()
        return
    if _verified_tree(stage, expected):
        if target.exists():
            if old.exists() or journal["previous"] is None:
                raise ValueError("活动目录与未完成恢复事务冲突，已保留所有数据")
            os.rename(target, old)
        os.rename(stage, target)
    elif old.is_dir() and (old / DATABASE).is_file():
        if target.exists():
            os.rename(target, target.with_name("." + target.name + ".incomplete-" + tx))
        os.rename(old, target)
    elif not (target / DATABASE).is_file() or journal["previous"] is None:
        raise ValueError("恢复暂存库不完整，且无可用回滚库；已停止初始化")
    marker.unlink()


@contextmanager
def active_workspace(data_dir):
    """Hand a recovered directory to a reader under the same shared lease as its use."""
    target = Path(data_dir).resolve()
    while True:
        with workspace_lease(target):
            if not _needs_recovery(target):
                yield
                return
        with workspace_lease(target, exclusive=True):
            close_databases_under(target)
            _recover_locked(target)


def restore_backup(zip_path, target_data_dir):
    target = Path(target_data_dir).resolve()
    if target == target.parent:
        raise ValueError("恢复目标必须是报销数据目录")
    with workspace_lease(target, exclusive=True):
        close_databases_under(target)
        _recover_locked(target)
        if target.exists() and any(target.iterdir()) and not (target / DATABASE).is_file():
            raise ValueError("目标为非空且无法识别的报销数据目录")
        tx = uuid4().hex
        stage = target.with_name("." + target.name + ".stage-" + tx)
        old = target.with_name(target.name + ".previous-" + tx) if target.exists() else None
        marker = _marker(target)
        stage.mkdir()
        try:
            report = _unpack(zip_path, stage)
            _write_marker(marker, {"transaction": tx, "staging": stage.name, "previous": old.name if old else None,
                                   "sqlite_sha256": _hash(stage / DATABASE)})
            if old:
                os.rename(target, old)
            try:
                os.rename(stage, target)
            except OSError:
                if old:
                    os.rename(old, target)
                marker.unlink()
                raise
            marker.unlink()
        finally:
            if not marker.exists() and stage.exists():
                shutil.rmtree(stage)
    return {**report, "previous_dir": str(old) if old else None}


def main():
    parser = argparse.ArgumentParser(description="报销数据库与材料库一致性备份")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create", help="在线创建备份")
    create.add_argument("data_dir", type=Path)
    create.add_argument("destination", type=Path, nargs="?")
    verify = sub.add_parser("verify", help="校验备份")
    verify.add_argument("archive", type=Path)
    restore = sub.add_parser("restore", help="退出报销台后恢复；保留旧目录")
    restore.add_argument("archive", type=Path)
    restore.add_argument("target_data_dir", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "create":
            print(create_backup(args.data_dir, args.destination))
            return 0
        report = (verify_backup(args.archive) if args.command == "verify"
                  else restore_backup(args.archive, args.target_data_dir))
    except (ValueError, OSError, RuntimeError, BadZipFile, DeflateError, sqlite3.Error, EOFError) as exc:
        report = {"ok": False, "errors": [str(exc)]}
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
