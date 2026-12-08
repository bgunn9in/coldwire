"""Serialize changes to a workspace across the console and desktop panel."""

from contextlib import contextmanager
from functools import wraps
from hashlib import sha256
import os
import stat


@contextmanager
def locked(folder):
    folder = folder.resolve()
    folder.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    name = sha256(os.fsencode(os.path.normcase(folder))).hexdigest()[:20]
    path = folder.parent / f'.coldwire-{name}.lock'
    flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
    try:
        info = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('The operator lock path is not a regular file')
    with os.fdopen(os.open(path, flags, 0o600), 'r+b', buffering=0) as stream:
        try:
            if os.name == 'nt':
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError('Another COLDWIRE operation is using this operator folder') from error
        yield


def workspace_operation(operation):
    @wraps(operation)
    def run(args):
        with locked(args.folder):
            return operation(args)
    return run
