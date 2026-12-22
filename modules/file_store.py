"""Uploaded files: return-request photos and support-ticket attachments.

FILE_STORAGE = "disk" (default): files live in uploads/<folder>/, as before.
FILE_STORAGE = "database": files live in the stored_files table, so they survive
a host whose disk is wiped on every restart (such as Render's free plan).
"""
import io
import mimetypes
import os

from flask import abort, current_app, send_file

from database.db import execute, query_one

mimetypes.add_type("image/webp", ".webp")  # not known on every system


def _in_database():
    return current_app.config.get("FILE_STORAGE") == "database"


def _disk_path(folder, name):
    path = os.path.join(current_app.root_path, "uploads", folder)
    os.makedirs(path, exist_ok=True)
    return os.path.join(path, os.path.basename(name))


def save(folder, name, data):
    """Store ``data`` (bytes) as ``name`` in ``folder``."""
    if _in_database():
        execute("INSERT INTO stored_files (folder, name, content) VALUES (%s, %s, %s)",
                (folder, name, data))
    else:
        with open(_disk_path(folder, name), "wb") as fh:
            fh.write(data)


def send(folder, name, **kwargs):
    """A response with the stored file (send_file options in kwargs), or 404."""
    name = os.path.basename(name)
    if _in_database():
        row = query_one("SELECT content FROM stored_files WHERE folder = %s AND name = %s",
                        (folder, name))
        if row is None:
            abort(404)
        kwargs.setdefault("mimetype", mimetypes.guess_type(name)[0] or "application/octet-stream")
        return send_file(io.BytesIO(row["content"]), **kwargs)
    path = _disk_path(folder, name)
    if not os.path.isfile(path):
        abort(404)
    return send_file(path, **kwargs)
