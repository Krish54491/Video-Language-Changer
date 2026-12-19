"""Chunked uploads. Each chunk is written straight to its place in the file,
so chunks can arrive in any order and be sent again if one fails.

Every video gets its own folder, which also holds the translated files until they expire.
"""
import math
import os
import shutil
import threading
import time
import uuid

UPLOAD_FOLDER = os.path.abspath(os.getenv("UPLOAD_FOLDER", "uploads"))
ALLOWED_EXTENSIONS = {"mp4", "avi", "mov", "mkv", "webm"}
GB = 1024 ** 3
MAX_UPLOAD = int(float(os.getenv("MAX_UPLOAD_GB", "10")) * GB)
DISK_LIMIT = int(float(os.getenv("DISK_LIMIT_GB", "80")) * GB)
CHUNK_SIZE = 16 * 1024 * 1024
STALE_AFTER = 30 * 60   # seconds without a new chunk
PREFIX = "video_"


class UploadError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code, self.status = code, status


def delete_folder(path, retries=5, delay=0.5):
    """Delete a folder with retries to handle Windows file locking."""
    for _ in range(retries):
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            return
        time.sleep(delay)


def folder_size(path):
    total = 0
    try:
        for entry in os.scandir(path):
            total += entry.stat().st_size
    except OSError:
        pass    # it was deleted while we were looking
    return total


def check_name(name):
    extension = name.rsplit(".", 1)[-1].lower() if isinstance(name, str) and "." in name else ""
    if extension not in ALLOWED_EXTENSIONS:
        raise UploadError("bad_type", "That file type isn't supported. Use MP4, MOV, MKV, AVI or WebM.")
    return extension


class Uploads:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = {}        # uploads still receiving chunks
        self.folders = {}       # folder -> bytes reserved, until it's deleted
        os.makedirs(UPLOAD_FOLDER, exist_ok=True)
        for name in os.listdir(UPLOAD_FOLDER):      # left over from a crash or restart
            if name.startswith(PREFIX):
                delete_folder(os.path.join(UPLOAD_FOLDER, name))

    def reserve(self, size):
        """Claim disk space for a video and its translation, and return a folder for them."""
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise UploadError("bad_size", "That file is empty.")
        if size > MAX_UPLOAD:
            raise UploadError("too_large", f"That video is too big. The limit is {MAX_UPLOAD / GB:g} GB.", 413)
        needed = size * 2       # the translated video is about as big as the original
        path = os.path.join(UPLOAD_FOLDER, PREFIX + uuid.uuid4().hex)
        with self.lock:
            reserved = sum(self.folders.values())
            still_coming = max(reserved - sum(folder_size(p) for p in self.folders), 0)
            if reserved + needed > DISK_LIMIT or still_coming + needed > shutil.disk_usage(UPLOAD_FOLDER).free - GB:
                raise UploadError("busy", "The server is full right now. Please try again in a few minutes.", 503)
            os.mkdir(path)
            self.folders[path] = needed
        return path

    def settle(self, folder):
        """The work is done, so only keep the space the files really use."""
        with self.lock:
            if folder in self.folders:
                self.folders[folder] = folder_size(folder)

    def release(self, folder):
        delete_folder(folder)
        with self.lock:
            self.folders.pop(folder, None)

    def start(self, name, size, ip):
        extension = check_name(name)
        folder = self.reserve(size)
        path = os.path.join(folder, f"source.{extension}")
        open(path, "wb").close()
        upload = {"id": uuid.uuid4().hex, "folder": folder, "path": path, "size": size, "ip": ip, "received": set(),
                  "chunks": math.ceil(size / CHUNK_SIZE), "touched": time.time()}
        with self.lock:
            self.active[upload["id"]] = upload
        return upload

    def get(self, upload_id):
        with self.lock:
            upload = self.active.get(upload_id)
            if upload is None:
                raise UploadError("upload_not_found", "This upload has expired. Please start again.", 404)
            upload["touched"] = time.time()
            return upload

    def write_chunk(self, upload_id, index, stream):
        upload = self.get(upload_id)
        if not 0 <= index < upload["chunks"]:
            raise UploadError("bad_chunk", "The upload got mixed up. Please start again.")
        start = index * CHUNK_SIZE
        left = min(CHUNK_SIZE, upload["size"] - start)
        with open(upload["path"], "r+b") as file:
            file.seek(start)
            while left > 0:
                block = stream.read(min(1024 * 1024, left))
                if not block:
                    raise UploadError("chunk_incomplete", "Part of the upload was cut off. Please retry it.")
                file.write(block)
                left -= len(block)
        with self.lock:
            upload["received"].add(index)
            upload["touched"] = time.time()
            return len(upload["received"])

    def finish(self, upload_id):
        """Hand over the finished upload's (folder, path) and forget the upload."""
        upload = self.get(upload_id)
        with self.lock:
            missing = sorted(set(range(upload["chunks"])) - upload["received"])
            if missing:
                raise UploadError("upload_incomplete", f"{len(missing)} parts of the upload are missing.", 409)
            if self.active.pop(upload_id, None) is None:
                raise UploadError("upload_not_found", "This upload was already submitted.", 404)
        return upload["folder"], upload["path"]

    def cancel(self, upload_id):
        with self.lock:
            upload = self.active.pop(upload_id, None)
        if upload:
            self.release(upload["folder"])

    def count(self, ip):
        with self.lock:
            return sum(1 for u in self.active.values() if u["ip"] == ip)

    def cleanup(self):
        with self.lock:
            stale = [i for i, u in self.active.items() if time.time() - u["touched"] > STALE_AFTER]
        for upload_id in stale:
            self.cancel(upload_id)
