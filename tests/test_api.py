import io
import os
import subprocess
import sys
import tempfile
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["UPLOAD_FOLDER"] = tempfile.mkdtemp()
import jobs as jobs_module
import languageChanger as api
import mailer
import uploads as uploads_module

RESULT = {"transcript": "hello there", "translated": "bonjour", "language": "French", "video": "video.mp4",
          "translated_by": "Google Translate"}


def make_video(path, sound=True):
    audio = ["-f", "lavfi", "-i", "sine=d=2"] if sound else []
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=d=2:s=320x240", *audio, str(path)],
                   check=True)
    with open(path, "rb") as f:
        return f.read()


@pytest.fixture
def client(monkeypatch):
    """The API with no background workers, so each test decides when jobs run."""
    monkeypatch.setattr(api, "uploads", uploads_module.Uploads())
    monkeypatch.setattr(api, "jobs", jobs_module.Jobs(api.uploads, start=False))
    api.recent.clear()
    return api.app.test_client()


@pytest.fixture
def video(tmp_path):
    return make_video(tmp_path / "v.mp4")


def send(client, data, name="a.mp4", language="French", order=None, chunk=uploads_module.CHUNK_SIZE):
    """Upload bytes in chunks and return the reply to the final request."""
    start = client.post("/api/uploads", json={"filename": name, "size": len(data)}).get_json()
    for i in order or range(start["chunks"]):
        reply = client.put(f"/api/uploads/{start['upload_id']}/{i}", data=data[i * chunk:(i + 1) * chunk])
        assert reply.status_code == 200
    return client.post(f"/api/uploads/{start['upload_id']}/complete", json={"language": language})


def finish(monkeypatch, job_id):
    """Run a job with a stand-in for worker.py."""
    def translate(job):
        for name in ("video.mp4", "audio.mp3"):
            with open(os.path.join(job["folder"], name), "wb") as f:
                f.write(b"0123456789")
        return {"result": RESULT}
    monkeypatch.setattr(api.jobs, "_translate", translate)
    job = api.jobs.jobs[job_id]
    job["started"] = time.time()
    api.jobs.run(job)
    return job


def test_chunks_can_arrive_out_of_order_and_twice(client, monkeypatch, video):
    monkeypatch.setattr(uploads_module, "CHUNK_SIZE", 5000)
    count = -(-len(video) // 5000)
    reply = send(client, video, order=[*reversed(range(count)), 0], chunk=5000)
    assert reply.status_code == 200
    with open(api.jobs.jobs[reply.get_json()["job_id"]]["source"], "rb") as f:
        assert f.read() == video


def test_cut_off_chunk_is_not_accepted(client):
    start = client.post("/api/uploads", json={"filename": "a.mp4", "size": 1000}).get_json()
    url = f"/api/uploads/{start['upload_id']}"
    assert client.put(f"{url}/0", data=b"x" * 400).get_json()["code"] == "chunk_incomplete"
    assert client.post(f"{url}/complete", json={"language": "French"}).status_code == 409


def test_unusable_videos_get_a_clear_error_and_are_deleted(client, tmp_path):
    for data in (b"not a video" * 10, make_video(tmp_path / "s.mp4", sound=False)):
        reply = send(client, data)
        assert (reply.status_code, reply.get_json()["code"]) == (400, "bad_video")
    assert not api.uploads.folders and not os.listdir(uploads_module.UPLOAD_FOLDER)


@pytest.mark.parametrize("data,code", [
    ({"filename": "a.exe", "size": 10}, "bad_type"), ({"filename": "a.mp4", "size": 0}, "bad_size"),
    ({"filename": "a.mp4", "size": "10"}, "bad_size"), ({"filename": "a.mp4", "size": 11 * 1024 ** 3}, "too_large"),
    ({}, "bad_type"), ([1], "bad_type"),
])
def test_bad_uploads_are_refused(client, data, code):
    reply = client.post("/api/uploads", json=data)
    assert reply.status_code >= 400 and reply.get_json()["code"] == code


def test_unknown_language_keeps_the_upload(client, video):
    start = client.post("/api/uploads", json={"filename": "a.mp4", "size": len(video)}).get_json()
    url = f"/api/uploads/{start['upload_id']}"
    client.put(f"{url}/0", data=video)
    assert client.post(f"{url}/complete", json={"language": "Klingon"}).get_json()["code"] == "bad_language"
    assert client.post(f"{url}/complete", json={"language": "French"}).status_code == 200


def test_space_is_kept_for_the_translated_video_too(client, monkeypatch):
    monkeypatch.setattr(uploads_module, "DISK_LIMIT", 100)
    assert client.post("/api/uploads", json={"filename": "a.mp4", "size": 51}).get_json()["code"] == "busy"


def test_limits_per_person(client):
    def start(ip):
        return client.post("/api/uploads", json={"filename": "a.mp4", "size": 5}, headers={"X-Real-IP": ip})
    assert [start("1.1.1.1").status_code for _ in range(3)] == [200, 200, 429]
    codes = []
    for _ in range(11):
        reply = start("2.2.2.2")
        codes.append(reply.status_code)
        if reply.status_code == 200:
            client.delete(f"/api/uploads/{reply.get_json()['upload_id']}")
    assert codes == [200] * 10 + [429]


def test_finished_files_can_be_downloaded_until_they_expire(client, video, monkeypatch):
    job_id = client.post("/api/translate", data={"video": (io.BytesIO(video), "../../evil.mp4"),
                                                 "language": "French"}).get_json()["job_id"]
    files = f"/api/files/{job_id}"
    assert client.get(f"{files}/video").status_code == 404
    job = finish(monkeypatch, job_id)
    assert sorted(os.listdir(job["folder"])) == ["audio.mp3", "video.mp4"]      # the original is gone
    status = client.get(f"/api/status/{job_id}").get_json()
    assert status["status"] == "done" and status["result"]["has_video"] is True
    part = client.get(f"{files}/video", headers={"Range": "bytes=2-4"})
    assert (part.status_code, part.data) == (206, b"234")
    part.close()
    assert "attachment" in client.get(f"{files}/audio?download=1").headers["Content-Disposition"]
    assert client.get(f"{files}/translated").data == b"bonjour"
    assert client.get(f"{files}/source").status_code == 404
    job["finished"] -= jobs_module.JOB_TTL + 1
    api.jobs.cleanup()
    assert client.get(f"{files}/video").status_code == 404 and not api.uploads.folders


def test_a_crashed_worker_is_explained(client, video, monkeypatch, tmp_path):
    (tmp_path / "worker.py").write_text("import os; os._exit(9)")
    monkeypatch.setattr(jobs_module, "HERE", str(tmp_path))
    job = api.jobs.jobs[send(client, video).get_json()["job_id"]]
    job["started"] = time.time()
    api.jobs.run(job)
    assert job["status"] == "error" and job["error"]
    assert not api.uploads.folders


def test_email_has_links_and_keeps_the_files_longer(client, video, monkeypatch):
    sent = []
    for name, value in (("RESEND_API_KEY", "x"), ("EMAIL_FROM", "x@krish544.com"), ("PUBLIC_URL", "https://api.test")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(mailer, "_send", sent.append)
    monkeypatch.setattr(jobs_module, "EMAIL_THRESHOLD", 0)
    job_id = send(client, video).get_json()["job_id"]
    url = f"/api/jobs/{job_id}/email"
    assert client.get(f"/api/status/{job_id}").get_json()["offer_email"] is True
    assert client.post(url, json={"email": "a@b.com\nbcc: c@d.com"}).get_json()["code"] == "bad_email"
    assert client.post(url, json={"email": "me@example.com"}).status_code == 200
    job = finish(monkeypatch, job_id)
    assert len(sent) == 1 and f"https://api.test/api/files/{job_id}/video" in sent[0]["html"]
    job["finished"] -= jobs_module.JOB_TTL + 1
    api.jobs.cleanup()
    assert client.get(f"/api/status/{job_id}").status_code == 200
    assert client.post(url, json={"email": "me@example.com"}).get_json()["code"] == "job_finished"


def test_youtube_links_are_checked(client, monkeypatch):
    for url in ("https://evil.com/watch?v=jNQXAC9IVRw", "", 5, None):
        reply = client.post("/api/translate-youtube", json={"url": url, "language": "French"})
        assert reply.get_json()["code"] == "bad_url"
    monkeypatch.setattr(api.youtube, "check", lambda video_id: None)
    reply = client.post("/api/translate-youtube", json={"url": "https://youtu.be/jNQXAC9IVRw?t=3", "language": "French"})
    assert api.jobs.jobs[reply.get_json()["job_id"]]["lane"] == "youtube"


def test_errors_are_json_and_site_is_allowed(client):
    for url in ("/nope", "/api/status/nope", "/api/files/nope/video"):
        reply = client.get(url, headers={"Origin": "https://krish544.com"})
        assert reply.status_code == 404 and reply.get_json()["error"]
        assert reply.headers["Access-Control-Allow-Origin"] == "https://krish544.com"


def test_lanes_and_order(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    queue = jobs_module.Jobs(None, start=False)
    short, long, longer = (queue.add("a", "French", "", info={"duration": seconds, "size": 10 ** 8})
                           for seconds in (120, 2000, 6000))
    assert [j["id"] for j in queue._queue("fast")] == [short]
    assert [j["id"] for j in queue._queue("long")] == [long, longer]
    queue.jobs[longer]["created"] -= 3600       # waiting counts, so big videos still get a turn
    assert [j["id"] for j in queue._queue("long")] == [longer, long]
