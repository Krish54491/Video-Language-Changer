"""The job queue. Each video is translated by its own worker.py process.

Short videos, long videos and YouTube links have separate lanes, so a long
video never holds up a short one. Jobs live in memory, so run one copy only.
"""
import json
import os
import subprocess
import sys
import threading
import time
import traceback
import uuid

import mailer
from uploads import MAX_UPLOAD

HERE = os.path.dirname(os.path.abspath(__file__))
WORKERS = {"fast": int(os.getenv("FAST_WORKERS", "2")), "long": int(os.getenv("LONG_WORKERS", "1")), "youtube": 1}
JOB_TTL = 3600              # seconds - delete finished files after 1 hour
EMAILED_TTL = 24 * 3600     # seconds - or after a day, if they were emailed
EMAIL_THRESHOLD = 30        # seconds - offer an email when the wait is longer than this
MAX_DURATION = int(os.getenv("MAX_VIDEO_MINUTES", "120")) * 60
SHORT_CLIP = 30             # seconds - so short that the better speech model is still quick
AGING = 0.5                 # each second spent waiting makes a job look this much shorter
UNFINISHED = ("queued", "processing")
# What can be downloaded from a finished job: kind -> label
FILES = {"video": "Translated video", "audio": "Translated audio",
         "translated": "Translated transcript", "transcript": "Original transcript"}


def estimate(info, speed=1.0):
    """Pick a lane and guess the processing time in seconds. Measured with 2 vCPUs."""
    files = 4 * info["size"] / 1024 ** 3        # reading the sound, then writing the new video
    if os.getenv("GROQ_API_KEY"):
        fast = long = (8 + files + 0.02 * info["duration"]) * speed
    else:
        fast = (9 + files + 0.07 * info["duration"]) * speed
        long = (10 + files + 0.11 * info["duration"]) * speed
    return ("fast", fast) if fast <= EMAIL_THRESHOLD else ("long", long)


class Jobs:
    def __init__(self, uploads, start=True):
        self.uploads = uploads
        self.jobs = {}
        self.changed = threading.Condition()
        self.speed = 1.0        # how this server compares with the estimates; learned from finished jobs
        if start:
            for lane, count in WORKERS.items():
                for _ in range(count):
                    threading.Thread(target=self._work, args=(lane,), daemon=True).start()

    # ---------- adding and reading jobs ----------

    def add(self, ip, language, folder, source=None, info=None, video_id=None):
        lane, seconds = ("youtube", 60) if video_id else estimate(info, self.speed)
        job = {"id": uuid.uuid4().hex, "ip": ip, "lane": lane, "estimate": seconds, "language": language,
               "folder": folder, "source": source, "info": info, "video_id": video_id, "status": "queued",
               "stage": "Waiting in line", "created": time.time(), "started": None, "finished": None,
               "email": None, "result": None, "error": None}
        with self.changed:
            self.jobs[job["id"]] = job
            self.changed.notify_all()
        return job["id"]

    @staticmethod
    def _rank(job, now):
        """Shortest first, but waiting lowers the number so long jobs still get a turn."""
        return job["estimate"] - AGING * (now - job["created"])

    def _queue(self, lane):
        now = time.time()
        return sorted((j for j in self.jobs.values() if j["lane"] == lane and j["status"] == "queued"),
                      key=lambda j: self._rank(j, now))

    def _wait(self, job):
        """Seconds until this job should be done."""
        now = time.time()
        if job["status"] == "processing":
            return max(job["estimate"] - (now - job["started"]), 1)
        queue = self._queue(job["lane"])
        ahead = sum(j["estimate"] for j in queue[:queue.index(job)])
        running = [j for j in self.jobs.values() if j["lane"] == job["lane"] and j["status"] == "processing"]
        if len(running) + queue.index(job) >= WORKERS[job["lane"]]:
            ahead += sum(max(j["estimate"] - (now - j["started"]), 1) for j in running)
        return ahead / WORKERS[job["lane"]] + job["estimate"]

    def status(self, job_id):
        """What the website is allowed to see, or None if the job doesn't exist."""
        with self.changed:
            job = self.jobs.get(job_id)
            if job is None:
                return None
            data = {"job_id": job_id, "status": job["status"], "stage": job["stage"], "queue_position": 0}
            if job["status"] in UNFINISHED:
                wait = self._wait(job)
                data["estimated_seconds"] = round(wait)
                # Also offered when a job that looked short turns out to be slow.
                slow = max(wait, time.time() - job["created"]) > EMAIL_THRESHOLD
                data["offer_email"] = slow and not job["email"] and mailer.is_set_up()
                data["email_set"] = bool(job["email"])
                if job["status"] == "queued":
                    data["queue_position"] = self._queue(job["lane"]).index(job) + 1
            elif job["status"] == "done":
                data["result"] = {**job["result"], "has_video": bool(job["result"]["video"])}
                del data["result"]["video"]
            else:
                data["error"] = job["error"]
            return data

    def result(self, job_id):
        """The finished job, or None."""
        with self.changed:
            job = self.jobs.get(job_id)
            return job if job and job["status"] == "done" else None

    def set_email(self, job_id, address):
        """False if the job is gone or already finished."""
        with self.changed:
            job = self.jobs.get(job_id)
            if job is None or job["status"] not in UNFINISHED:
                return False
            job["email"] = address
            return True

    def unfinished(self, ip):
        with self.changed:
            return sum(1 for j in self.jobs.values() if j["ip"] == ip and j["status"] in UNFINISHED)

    def cleanup(self):
        with self.changed:
            old = [j for j in self.jobs.values()
                   if j["finished"] and time.time() - j["finished"] > (EMAILED_TTL if j["email"] else JOB_TTL)]
            for job in old:
                del self.jobs[job["id"]]
        for job in old:
            self.uploads.release(job["folder"])

    # ---------- doing the work ----------

    def _work(self, lane):
        while True:
            with self.changed:
                while not (queue := self._queue(lane)):
                    self.changed.wait()
                job = queue[0]
                job.update(status="processing", stage="Starting", started=time.time())
            try:
                self.run(job)
            except Exception:       # a lane must never die, or its queue would stop for good
                traceback.print_exc()

    def _on_message(self, job, message):
        """Keep up with what the worker says it's doing. Returns the outcome once there is one."""
        with self.changed:
            if "stage" in message:
                job["stage"] = message["stage"]
            elif "info" in message and job["video_id"]:     # now we know how long the YouTube video is
                job["info"] = message["info"]
                job["estimate"] = time.time() - job["started"] + estimate(job["info"], self.speed)[1]
        return message if "result" in message or "error" in message else None

    def _translate(self, job):
        """Run worker.py for this job. Returns {"result": ...} or {"error": ...}."""
        task = {"folder": job["folder"], "source": job["source"], "video_id": job["video_id"],
                "language": job["language"], "max_duration": MAX_DURATION, "max_size": MAX_UPLOAD,
                "accurate": job["lane"] == "long" or bool(job["info"] and job["info"]["duration"] <= SHORT_CLIP)}
        command = [sys.executable, os.path.join(HERE, "worker.py")]
        if os.name == "posix":
            command = ["nice", "-n", "10", *command]    # keep the website's requests quick while it works
        worker = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        limit = job["estimate"] * 5 + 600
        timer = threading.Timer(limit, worker.kill)
        timer.daemon = True
        timer.start()
        outcome = None
        try:
            with worker:
                worker.stdin.write(json.dumps(task))
                worker.stdin.close()
                for line in worker.stdout:
                    outcome = self._on_message(job, json.loads(line)) or outcome
        finally:
            timer.cancel()
            if worker.poll() is None:
                worker.kill()
        if outcome is None:
            print(f"[{job['id']}] the worker stopped early with code {worker.returncode}")
            slow = time.time() - job["started"] >= limit
            return {"error": "This video took too long to translate. Please try a shorter one." if slow else
                    "The server ran out of room while translating this video. Please try again, or use a shorter one."}
        return outcome

    def run(self, job):
        print(f"[{job['id']}] started in the {job['lane']} lane, estimate {job['estimate']:.0f}s")
        try:
            outcome = self._translate(job)
        except Exception:
            traceback.print_exc()
            outcome = {"error": "Something went wrong on our side while translating this video. Please try again."}
        error = outcome.get("error")
        if error:
            self.uploads.release(job["folder"])
        else:
            for name in os.listdir(job["folder"]):      # the original isn't needed anymore
                if name.startswith("source"):
                    os.remove(os.path.join(job["folder"], name))
            self.uploads.settle(job["folder"])
        with self.changed:
            job.update(status="error" if error else "done", stage="Finished", result=outcome.get("result"),
                       error=error, finished=time.time())
            email = job["email"]
            took = job["finished"] - job["started"]
            if job["source"] and not error:
                ratio = min(max(took / job["estimate"], 0.5), 2)
                self.speed = min(max(self.speed * (0.8 + 0.2 * ratio), 0.5), 4)
        print(f"[{job['id']}] {job['status']} in {took:.1f}s")
        if email:
            try:
                if error:
                    mailer.send_failure(email, error)
                else:
                    files = [(label, f"/api/files/{job['id']}/{kind}?download=1") for kind, label in FILES.items()
                             if kind != "video" or job["result"]["video"]]
                    mailer.send_files(email, job["language"], files, EMAILED_TTL // 3600)
            except Exception as e:
                print(f"[{job['id']}] email failed: {type(e).__name__}")
