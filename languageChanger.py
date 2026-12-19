"""AI Video Translator API. Run locally with: python languageChanger.py

This process stays on all the time, so it only imports small libraries. The heavy
work happens in worker.py, which jobs.py starts for each video.
"""
import os
import threading
import time
from collections import defaultdict, deque

from dotenv import load_dotenv

load_dotenv()   # before the other modules, which read their settings when imported

from flask import Flask, Response, jsonify, request, send_file
from flask_cors import CORS
from werkzeug.exceptions import HTTPException

import mailer
import media
import youtube
from jobs import MAX_DURATION, Jobs
from languages import LANGUAGES
from uploads import CHUNK_SIZE, GB, UploadError, Uploads, check_name

VIDEOS_PER_HOUR = int(os.getenv("VIDEOS_PER_HOUR", "10"))
MAX_UNFINISHED = int(os.getenv("MAX_UNFINISHED_PER_USER", "2"))
YOUTUBE_SPACE = GB      # set aside for a download, since its size isn't known yet
ORIGINS = os.getenv("ALLOWED_ORIGINS",
                    "https://krish544.com,https://www.krish544.com,http://localhost:5173,http://localhost:8788")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = CHUNK_SIZE + 1024 * 1024
CORS(app, resources={r"/*": {"origins": ORIGINS.split(",")}}, allow_headers=["Content-Type"],
     methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"], max_age=3600)

uploads = Uploads()
jobs = Jobs(uploads)


# ---------- limits ----------

recent = defaultdict(deque)     # ip -> times of its videos in the last hour
limit_lock = threading.Lock()


def client_ip():
    # Railway's proxy sets X-Real-IP, so the socket address would be the proxy's.
    return request.headers.get("X-Real-IP") or request.remote_addr or "unknown"


def check_limits(ip):
    """Count one new video against this visitor, or raise if they've had enough."""
    with limit_lock:
        times = recent[ip]
        while times and time.time() - times[0] > 3600:
            times.popleft()
        if jobs.unfinished(ip) + uploads.count(ip) >= MAX_UNFINISHED:
            raise UploadError("too_many_jobs", f"You already have {MAX_UNFINISHED} videos in progress. "
                                               "Please wait for one to finish.", 429)
        if len(times) >= VIDEOS_PER_HOUR:
            minutes = int((3600 - (time.time() - times[0])) // 60) + 1
            raise UploadError("rate_limited", f"You've reached the limit of {VIDEOS_PER_HOUR} videos an hour. "
                                              f"Try again in {minutes} minutes.", 429)
        times.append(time.time())


# ---------- errors: always JSON, always a plain message ----------

def failure(code, message, status):
    return jsonify({"success": False, "code": code, "error": message}), status


@app.errorhandler(UploadError)
def on_upload_error(e):
    return failure(e.code, str(e), e.status)


@app.errorhandler(media.MediaError)
def on_media_error(e):
    return failure("bad_video", str(e), 400)


@app.errorhandler(HTTPException)
def on_http_error(e):
    messages = {404: "That address doesn't exist.", 405: "That isn't allowed here.",
                413: "That's too big to send in one request. Use a chunked upload."}
    return failure(f"http_{e.code}", messages.get(e.code, "The request couldn't be understood."), e.code)


@app.errorhandler(Exception)
def on_unexpected_error(e):
    app.logger.exception("Unexpected error")
    return failure("server_error", "Something went wrong on our side. Please try again.", 500)


# ---------- uploads ----------

def body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def check_language(language):
    if not isinstance(language, str) or language not in LANGUAGES:
        raise UploadError("bad_language", "Please choose a language from the list.")
    return language


def submit(folder, path, language):
    """Check a finished upload and put it in the queue."""
    try:
        info = media.probe(path)
        if info["duration"] > MAX_DURATION:
            raise media.MediaError(f"That video is too long. The limit is {MAX_DURATION // 60} minutes.")
    except Exception:
        uploads.release(folder)
        raise
    return queued(jobs.add(client_ip(), language, folder, source=path, info=info))


def queued(job_id):
    return jsonify({"success": True, **jobs.status(job_id)})


@app.post("/api/uploads")
def start_upload():
    """{filename, size} -> {upload_id, chunk_size, chunks}"""
    ip = client_ip()
    check_name(body().get("filename"))      # a wrong file type shouldn't use up a turn
    check_limits(ip)
    upload = uploads.start(body().get("filename"), body().get("size"), ip)
    return jsonify({"success": True, "upload_id": upload["id"], "chunk_size": CHUNK_SIZE, "chunks": upload["chunks"]})


@app.put("/api/uploads/<upload_id>/<int:index>")
def upload_chunk(upload_id, index):
    return jsonify({"success": True, "received": uploads.write_chunk(upload_id, index, request.stream)})


@app.post("/api/uploads/<upload_id>/complete")
def complete_upload(upload_id):
    """{language} -> a job"""
    language = check_language(body().get("language"))
    return submit(*uploads.finish(upload_id), language)


@app.delete("/api/uploads/<upload_id>")
def cancel_upload(upload_id):
    uploads.cancel(upload_id)
    return jsonify({"success": True})


@app.post("/api/translate")
def translate_single_request():
    """The whole video in one request, up to 1 GB: form fields "video" and "language" -> a job"""
    request.max_content_length = GB
    video = request.files.get("video")
    if video is None or not video.filename:
        raise UploadError("no_file", "Please choose a video file.")
    extension = check_name(video.filename)
    language = check_language(request.form.get("language", "English"))
    check_limits(client_ip())
    video.stream.seek(0, os.SEEK_END)
    size = video.stream.tell()
    video.stream.seek(0)
    folder = uploads.reserve(size)
    path = os.path.join(folder, f"source.{extension}")
    try:
        video.save(path)
    except Exception:
        uploads.release(folder)
        raise
    return submit(folder, path, language)


@app.post("/api/translate-youtube")
def translate_youtube():
    """{url, language} -> a job"""
    video_id = youtube.youtube_id(body().get("url"))
    if video_id is None:
        raise UploadError("bad_url", "That doesn't look like a YouTube video link.")
    language = check_language(body().get("language"))
    youtube.check(video_id)
    check_limits(client_ip())
    return queued(jobs.add(client_ip(), language, uploads.reserve(YOUTUBE_SPACE), video_id=video_id))


# ---------- jobs ----------

@app.get("/api/status/<job_id>")
def job_status(job_id):
    status = jobs.status(job_id)
    if status is None:
        raise UploadError("job_not_found", "This translation is no longer on the server. Please submit the video again.", 404)
    return jsonify(status)


@app.post("/api/jobs/<job_id>/email")
def set_email(job_id):
    """{email}. Links to the files are sent there when the job finishes."""
    address = body().get("email")
    if not mailer.is_set_up():
        raise UploadError("email_off", "Email isn't set up on this server. Keep this page open instead.", 503)
    if not mailer.valid_email(address):
        raise UploadError("bad_email", "That doesn't look like an email address.")
    if not jobs.set_email(job_id, address):
        raise UploadError("job_finished", "This translation has already finished.", 409)
    return jsonify({"success": True})


@app.get("/api/files/<job_id>/<kind>")
def download(job_id, kind):
    """kind: video, audio, translated or transcript. Add ?download=1 to save it instead of playing it."""
    job = jobs.result(job_id)
    if job is None:
        raise UploadError("job_not_found", "This translation is no longer on the server. Please submit the video again.", 404)
    result, save = job["result"], "download" in request.args
    if kind in ("transcript", "translated"):
        return Response(result[kind], mimetype="text/plain",
                        headers={"Content-Disposition": f"attachment; filename={kind}.txt"})
    name = {"video": result["video"], "audio": "audio.mp3"}.get(kind)
    if not name:
        raise UploadError("no_file", "That file doesn't exist for this video.", 404)
    return send_file(os.path.join(job["folder"], name), as_attachment=save, download_name=f"translated_{name}",
                     conditional=True)      # lets players skip around without downloading everything


@app.get("/api/status")
def root():
    return jsonify({"status": "API running"})


@app.get("/")
def home():
    return ('<!doctype html><title>AI Video Translator</title><h1>AI Video Translator</h1>'
            '<p>This is the API. Use the translator at <a href="https://krish544.com">krish544.com</a>.</p>')


def background():
    """Tidy up every minute."""
    while True:
        time.sleep(60)
        try:
            uploads.cleanup()
            jobs.cleanup()
            with limit_lock:
                for ip in [ip for ip, times in recent.items() if not times or time.time() - times[-1] > 3600]:
                    del recent[ip]
        except Exception:
            app.logger.exception("Tidying up failed")


threading.Thread(target=background, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8080")), threaded=True)
