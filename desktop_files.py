"""Local files and profile exports for the desktop panel."""

import os
from pathlib import Path
import shutil
import stat
import tempfile

import restore_backup


def regular(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and not (
        getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0))


def copy_private(source, destination):
    if not regular(source):
        raise ValueError('Выберите обычный локальный файл.')
    if source.resolve() == destination.resolve() and regular(destination):
        return
    if os.path.lexists(destination):
        raise FileExistsError(f'Файл уже существует: {destination}')
    with tempfile.TemporaryDirectory(prefix='.coldwire-export-', dir=destination.parent) as tmp:
        folder = Path(tmp)
        restore_backup.restrict_directory(folder)
        staging = folder / 'export'
        with source.open('rb') as original, staging.open('xb') as copy:
            staging.chmod(0o600)
            shutil.copyfileobj(original, copy)
            copy.flush()
            os.fsync(copy.fileno())
        if os.name == 'nt':
            staging.rename(destination)
        else:
            os.link(staging, destination)


def issue_and_export(create, stored, destination):
    if stored.absolute() != destination.absolute() and os.path.lexists(destination):
        raise FileExistsError(f'Файл уже существует: {destination}')
    if not destination.parent.is_dir():
        raise FileNotFoundError(f'Папка не существует: {destination.parent}')
    create()
    try:
        copy_private(stored, destination)
    except (OSError, ValueError) as error:
        return None, (f'Устройство зарегистрировано. Профиль остался в {stored}. '
                      f'Скопируйте его из «Файлы и копии». Причина: {error}')
    return destination, f'Профиль сохранён: {destination}'
