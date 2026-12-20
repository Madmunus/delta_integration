"""Резервное копирование и восстановление системы «Дельта».

Архив содержит:
- согласованную копию базы данных SQLite;
- файлы из каталогов данных (storage/uploads/instance/files), если они есть;
- manifest.json с метаданными.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import datetime
from ftplib import FTP, FTP_TLS
from pathlib import Path
from typing import Any, Iterable

from flask import current_app

from engine.config import BASE_DIR


MANIFEST_NAME = "manifest.json"
DB_ARCHIVE_NAME = "database/delta.db"
FILE_DIR_NAMES = ("storage", "uploads", "instance", "files")


@dataclass
class BackupInfo:
    name: str
    path: Path
    size: int
    created_at: datetime


def backup_dir() -> Path:
    configured = current_app.config.get("BACKUP_DIR")
    if configured:
        path = Path(configured)
    else:
        path = Path(BASE_DIR) / "backups"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _base_dir() -> Path:
    configured = current_app.config.get("BASE_DIR")
    return Path(configured) if configured else Path(BASE_DIR)


def _sqlite_db_path() -> Path:
    uri = current_app.config.get("SQLALCHEMY_DATABASE_URI", "")
    prefix = "sqlite:///"
    if not uri.startswith(prefix):
        raise ValueError(
            "Автоматическое резервное копирование поддерживается только для SQLite. "
            f"Текущая строка подключения: {uri!r}")
    raw = uri[len(prefix):]
    if raw in ("", ":memory:"):
        raise ValueError("Резервное копирование для in-memory SQLite не поддерживается.")
    # sqlite:////abs/path (Unix) или sqlite:///C:/path / sqlite:///C:\path (Windows)
    if raw.startswith("/"):
        if len(raw) >= 3 and raw[2] == ":":
            raw = raw[1:]  # /C:/... -> C:/...
        return Path(raw)
    # Windows absolute path: C:/... or C:\...
    if len(raw) >= 2 and raw[1] == ":":
        return Path(raw)
    return (_base_dir() / raw).resolve()


def _iter_file_dirs() -> Iterable[tuple[str, Path]]:
    base = _base_dir()
    seen: set[Path] = set()
    for name in FILE_DIR_NAMES:
        path = (base / name).resolve()
        if path in seen or not path.exists() or not path.is_dir():
            continue
        # Не включаем сам каталог резервных копий.
        if path == backup_dir().resolve():
            continue
        seen.add(path)
        yield name, path


def _safe_arcname(name: str) -> str:
    name = name.replace("\\", "/").lstrip("/")
    parts = [p for p in name.split("/") if p not in ("", ".", "..")]
    return "/".join(parts)


def create_backup() -> BackupInfo:
    """Создать zip-архив с БД и файлами."""
    bdir = backup_dir()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    archive_name = f"delta-backup-{stamp}.zip"
    archive_path = bdir / archive_name
    if archive_path.exists():
        # Гарантия уникальности при быстрых повторных нажатиях.
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        archive_name = f"delta-backup-{stamp}.zip"
        archive_path = bdir / archive_name

    db_path = _sqlite_db_path()
    if not db_path.exists():
        raise FileNotFoundError(f"Файл базы данных не найден: {db_path}")

    with tempfile.TemporaryDirectory(prefix="delta-backup-") as tmp:
        tmp_dir = Path(tmp)
        db_copy = tmp_dir / "delta.db"
        _backup_sqlite(db_path, db_copy)

        manifest: dict[str, Any] = {
            "format": "delta-backup-v1",
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "database": {
                "engine": "sqlite",
                "source_path": str(db_path),
                "archive_name": DB_ARCHIVE_NAME,
            },
            "files": [],
        }

        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(db_copy, DB_ARCHIVE_NAME)
            for name, path in _iter_file_dirs():
                files_count = 0
                for file_path in sorted(path.rglob("*")):
                    if not file_path.is_file():
                        continue
                    rel = file_path.relative_to(path).as_posix()
                    arcname = f"files/{name}/{rel}"
                    zf.write(file_path, arcname)
                    files_count += 1
                manifest["files"].append({"name": name, "count": files_count})
            zf.writestr(MANIFEST_NAME, json.dumps(manifest, ensure_ascii=False, indent=2))

    stat = archive_path.stat()
    return BackupInfo(name=archive_name, path=archive_path, size=stat.st_size,
                      created_at=datetime.fromtimestamp(stat.st_mtime))


def _backup_sqlite(source: Path, target: Path) -> None:
    """Согласованная копия SQLite через backup API."""
    src = sqlite3.connect(str(source))
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()


def list_backups() -> list[BackupInfo]:
    bdir = backup_dir()
    items: list[BackupInfo] = []
    for path in bdir.glob("*.zip"):
        if not path.is_file():
            continue
        stat = path.stat()
        items.append(BackupInfo(
            name=path.name,
            path=path,
            size=stat.st_size,
            created_at=datetime.fromtimestamp(stat.st_mtime),
        ))
    items.sort(key=lambda item: item.created_at, reverse=True)
    return items


def resolve_backup(name: str) -> Path:
    """Вернуть путь к архиву внутри каталога бэкапов или ошибку."""
    safe = Path(name).name
    if safe != name or not safe.lower().endswith(".zip"):
        raise ValueError("Недопустимое имя архива.")
    path = (backup_dir() / safe).resolve()
    root = backup_dir().resolve()
    if root not in path.parents and path != root:
        raise ValueError("Недопустимый путь архива.")
    if not path.exists() or not path.is_file():
        raise FileNotFoundError("Архив не найден.")
    return path


def read_manifest(path: Path) -> dict:
    with zipfile.ZipFile(path, "r") as zf:
        try:
            raw = zf.read(MANIFEST_NAME)
        except KeyError:
            return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}


def send_backup_via_ftp(*, archive_path: Path, host: str, username: str,
                        password: str, remote_dir: str = "",
                        port: int = 21, use_tls: bool = False,
                        timeout: int = 30) -> str:
    """Отправить архив на FTP/FTPS сервер. Возвращает итоговый путь."""
    host = (host or "").strip()
    username = (username or "").strip()
    password = password or ""
    remote_dir = (remote_dir or "").strip().strip("/")
    if not host:
        raise ValueError("Укажите домен или адрес сервера.")
    if not username:
        raise ValueError("Укажите логин.")

    # Поддержка ввода host:port
    connect_host = host
    connect_port = port
    if ":" in host and host.count(":") == 1:
        left, right = host.rsplit(":", 1)
        if right.isdigit():
            connect_host = left
            connect_port = int(right)

    ftp_cls = FTP_TLS if use_tls else FTP
    ftp = ftp_cls()
    ftp.connect(connect_host, connect_port, timeout=timeout)
    try:
        ftp.login(user=username, passwd=password)
        if use_tls and isinstance(ftp, FTP_TLS):
            ftp.prot_p()
        if remote_dir:
            _ftp_ensure_dir(ftp, remote_dir)
            ftp.cwd(remote_dir)
        with archive_path.open("rb") as fh:
            ftp.storbinary(f"STOR {archive_path.name}", fh)
        current = ftp.pwd().rstrip("/")
        return f"{current}/{archive_path.name}" if current else archive_path.name
    finally:
        try:
            ftp.quit()
        except Exception:
            ftp.close()


def _ftp_ensure_dir(ftp: FTP, remote_dir: str) -> None:
    """Перейти в каталог на FTP, создавая отсутствующие части."""
    parts = [p for p in remote_dir.replace("\\", "/").split("/") if p]
    for part in parts:
        try:
            ftp.cwd(part)
        except Exception:
            ftp.mkd(part)
            ftp.cwd(part)


def restore_backup(archive_path: Path) -> dict:
    """Восстановить БД и файлы из архива.

    Возвращает статистику восстановления.
    """
    db_path = _sqlite_db_path()
    base = _base_dir()

    with tempfile.TemporaryDirectory(prefix="delta-restore-") as tmp:
        tmp_dir = Path(tmp)
        with zipfile.ZipFile(archive_path, "r") as zf:
            _safe_extract_zip(zf, tmp_dir)

        manifest = {}
        manifest_path = tmp_dir / MANIFEST_NAME
        if manifest_path.exists():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                manifest = {}

        extracted_db = tmp_dir / DB_ARCHIVE_NAME
        if not extracted_db.exists():
            # Совместимость: искать delta.db в корне архива.
            candidates = list(tmp_dir.rglob("*.db"))
            if len(candidates) == 1:
                extracted_db = candidates[0]
            else:
                raise ValueError("В архиве не найден файл базы данных.")

        # Проверка, что это SQLite.
        _validate_sqlite_file(extracted_db)

        restored_files = 0
        restored_dirs: list[str] = []
        files_root = tmp_dir / "files"
        if files_root.exists():
            for child in sorted(files_root.iterdir()):
                if not child.is_dir():
                    continue
                target_name = child.name
                if target_name not in FILE_DIR_NAMES:
                    # Не восстанавливаем неизвестные каталоги вне белого списка.
                    continue
                target = (base / target_name).resolve()
                if base.resolve() not in target.parents and target != base.resolve():
                    continue
                restored_dirs.append(target_name)
                restored_files += _replace_directory_contents(child, target)

        # Восстановление БД.
        _restore_sqlite_file(extracted_db, db_path)

    return {
        "manifest": manifest,
        "restored_dirs": restored_dirs,
        "restored_files": restored_files,
        "database": str(db_path),
    }


def _safe_extract_zip(zf: zipfile.ZipFile, target_dir: Path) -> None:
    target_root = target_dir.resolve()
    for member in zf.infolist():
        name = member.filename.replace("\\", "/")
        if not name or name.endswith("/"):
            continue
        # Нормализация и защита от zip-slip.
        normalized = _safe_arcname(name)
        if not normalized:
            continue
        dest = (target_root / normalized).resolve()
        if target_root not in dest.parents:
            raise ValueError(f"Архив содержит небезопасный путь: {member.filename!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(member, "r") as src, dest.open("wb") as out:
            shutil.copyfileobj(src, out)


def _validate_sqlite_file(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        if not row or str(row[0]).lower() != "ok":
            raise ValueError("Файл базы данных в архиве не прошёл проверку SQLite.")
    finally:
        conn.close()


def _restore_sqlite_file(source: Path, target: Path) -> None:
    """Восстановить SQLite БД на месте через SQLite backup API.

    Это безопаснее на Windows, чем замена файла: не требует эксклюзивной
    блокировки пути и работает при живых соединениях процесса.
    """
    import gc
    from engine.models import db

    target.parent.mkdir(parents=True, exist_ok=True)
    # Сбрасываем сессии SQLAlchemy, чтобы после восстановления не читать
    # устаревшие объекты из identity map.
    try:
        db.session.remove()
    except Exception:
        pass
    try:
        db.session.close()
    except Exception:
        pass

    # Копируем содержимое из бэкапа в текущий файл БД.
    src = sqlite3.connect(str(source))
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
            dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()

    # После подмены содержимого сбрасываем пул соединений.
    try:
        db.engine.dispose()
    except Exception:
        pass
    gc.collect()


def _replace_directory_contents(source: Path, target: Path) -> int:
    """Заменить содержимое каталога файлами из архива."""
    target.mkdir(parents=True, exist_ok=True)
    # Удаляем текущее содержимое каталога, затем копируем из бэкапа.
    for child in target.iterdir():
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    count = 0
    for file_path in sorted(source.rglob("*")):
        if not file_path.is_file():
            continue
        rel = file_path.relative_to(source)
        dest = target / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(file_path, dest)
        count += 1
    return count
