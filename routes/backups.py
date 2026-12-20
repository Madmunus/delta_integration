"""Резервное копирование и восстановление (только администратор)."""
from __future__ import annotations

from flask import (Blueprint, abort, current_app, flash, redirect,
                   render_template, request, send_file, url_for)
from flask_login import current_user, login_required

from engine.audit import log_action
from engine.backups import (backup_dir, create_backup, list_backups, read_manifest,
                            resolve_backup, restore_backup,
                            send_backup_via_ftp)

bp = Blueprint("backups", __name__)

BACKUP_CREATE = "backup.create"
BACKUP_DOWNLOAD = "backup.download"
BACKUP_SEND = "backup.send"
BACKUP_RESTORE = "backup.restore"
BACKUP_DELETE = "backup.delete"
BACKUP_UPLOAD = "backup.upload"


def _admin_required():
    if not current_user.is_admin:
        abort(403)


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if value < 1024 or unit == "ГБ":
            if unit == "Б":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} Б"


def _backup_payload(items):
    result = []
    for item in items:
        manifest = read_manifest(item.path)
        db_info = manifest.get("database") or {}
        files_info = manifest.get("files") or []
        files_count = sum(int(entry.get("count", 0) or 0) for entry in files_info
                          if isinstance(entry, dict))
        result.append({
            "name": item.name,
            "size": item.size,
            "size_human": _human_size(item.size),
            "created_at": item.created_at,
            "manifest": manifest,
            "db_engine": db_info.get("engine", "sqlite"),
            "files_count": files_count,
        })
    return result


@bp.route("/backups")
@login_required
def index():
    _admin_required()
    items = _backup_payload(list_backups())
    return render_template("backups/index.html", backups=items, active_nav='backups')


@bp.route("/backups/create", methods=["POST"])
@login_required
def create():
    _admin_required()
    try:
        info = create_backup()
    except Exception as exc:
        current_app.logger.exception("Ошибка создания резервной копии")
        flash(f"Не удалось создать резервную копию: {exc}", "danger")
    else:
        log_action(BACKUP_CREATE, f"Создан архив {info.name}")
        flash(f"Резервная копия создана: {info.name}", "success")
    return redirect(url_for("backups.index"))


@bp.route("/backups/download/<path:name>")
@login_required
def download(name):
    _admin_required()
    try:
        path = resolve_backup(name)
    except Exception:
        abort(404)
    log_action(BACKUP_DOWNLOAD, f"Скачан архив {path.name}")
    return send_file(path, as_attachment=True, download_name=path.name)


@bp.route("/backups/send", methods=["POST"])
@login_required
def send():
    _admin_required()
    name = (request.form.get("backup_name") or "").strip()
    host = (request.form.get("host") or "").strip()
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    remote_dir = (request.form.get("remote_dir") or "").strip()
    use_tls = request.form.get("use_tls") == "1"
    port_raw = (request.form.get("port") or "21").strip()
    try:
        port = int(port_raw)
    except ValueError:
        port = 21

    try:
        archive = resolve_backup(name)
        remote = send_backup_via_ftp(
            archive_path=archive,
            host=host,
            username=username,
            password=password,
            remote_dir=remote_dir,
            port=port,
            use_tls=use_tls,
        )
    except Exception as exc:
        current_app.logger.warning("Ошибка отправки резервной копии: %s", exc)
        flash(f"Не удалось отправить архив: {exc}", "danger")
    else:
        log_action(BACKUP_SEND, f"Архив {archive.name} отправлен на {host}")
        flash(f"Архив отправлен на сервер: {remote}", "success")
    return redirect(url_for("backups.index"))


@bp.route("/backups/restore", methods=["POST"])
@login_required
def restore():
    _admin_required()
    name = (request.form.get("backup_name") or "").strip()
    confirm = (request.form.get("confirm") or "").strip()
    if confirm != name:
        flash("Подтверждение не совпадает с именем архива. Восстановление отменено.",
              "warning")
        return redirect(url_for("backups.index"))

    try:
        archive = resolve_backup(name)
        result = restore_backup(archive)
    except Exception as exc:
        current_app.logger.exception("Ошибка восстановления из резервной копии")
        flash(f"Не удалось восстановить систему: {exc}", "danger")
    else:
        log_action(BACKUP_RESTORE,
                   f"Восстановление из {archive.name}; "
                   f"файлов: {result['restored_files']}")
        flash(
            "Система восстановлена из резервной копии "
            f"«{archive.name}». Файлов восстановлено: {result['restored_files']}. "
            "Рекомендуется перезапустить приложение.",
            "success")
    return redirect(url_for("backups.index"))


@bp.route("/backups/delete", methods=["POST"])
@login_required
def delete():
    _admin_required()
    name = (request.form.get("backup_name") or "").strip()
    try:
        path = resolve_backup(name)
        path.unlink()
    except Exception as exc:
        flash(f"Не удалось удалить архив: {exc}", "danger")
    else:
        log_action(BACKUP_DELETE, f"Удалён архив {name}")
        flash(f"Архив удалён: {name}", "success")
    return redirect(url_for("backups.index"))


@bp.route("/backups/upload", methods=["POST"])
@login_required
def upload():
    _admin_required()
    file = request.files.get("backup_file")
    if not file or not file.filename:
        flash("Выберите zip-архив резервной копии для загрузки.", "warning")
        return redirect(url_for("backups.index"))

    from werkzeug.utils import secure_filename

    original = file.filename or ""
    safe_name = secure_filename(original)
    if not safe_name.lower().endswith(".zip"):
        # Если имя потерялось при нормализации, сохраним с безопасным именем.
        if original.lower().endswith(".zip"):
            from datetime import datetime
            safe_name = f"uploaded-backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
        else:
            flash("Можно загружать только файлы .zip.", "danger")
            return redirect(url_for("backups.index"))

    dest_dir = backup_dir()
    dest = dest_dir / safe_name
    if dest.exists():
        stem = dest.stem
        suffix = dest.suffix
        counter = 1
        while dest.exists():
            dest = dest_dir / f"{stem}-{counter}{suffix}"
            counter += 1

    try:
        file.save(dest)
        # Минимальная проверка: это zip-архив.
        import zipfile
        with zipfile.ZipFile(dest, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                raise ValueError(f"Архив повреждён (файл: {bad})")
    except Exception as exc:
        try:
            if dest.exists():
                dest.unlink()
        except Exception:
            pass
        flash(f"Не удалось загрузить архив: {exc}", "danger")
        return redirect(url_for("backups.index"))

    log_action(BACKUP_UPLOAD, f"Загружен архив {dest.name}")
    flash(f"Архив загружен: {dest.name}", "success")
    return redirect(url_for("backups.index"))
