"""Atomic file replacement helpers.

Generated JSON and detail pages are served while they are being rebuilt.  A
plain ``open(path, "w")`` exposes a truncated file for the duration of the
write; writing to a sibling temp file and renaming makes readers see either the
old body or the new one.
"""
import json
import os
import stat
import tempfile


def atomic_write(path, text, encoding="utf-8"):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    # mkstemp() creates 0600. These files are written by the worker (longyi-roamer)
    # and read by the web process (longyi), so make the replacement readable and
    # keep any extra bits the previous file had.
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode) | 0o444
    except OSError:
        mode = 0o644
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        try:
            st = os.stat(path)
            try:
                os.chown(tmp, st.st_uid, st.st_gid)
            except OSError:
                pass
        except OSError:
            pass
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_json(path, obj, **kwargs):
    atomic_write(path, json.dumps(obj, ensure_ascii=False, **kwargs))
