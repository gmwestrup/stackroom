"""Stackroom - background jobs: one at a time, with progress and Stop."""
import collections
import queue
import threading
import time
import traceback

from scan import Cancelled


class Job:
    def __init__(self, jid, name, fn):
        self.id, self.name, self.fn = jid, name, fn
        self.state, self.msg, self.done, self.total = "waiting", "Waiting", 0, 0
        self.stop = False
        self.logs = collections.deque(maxlen=200)
        self.started = self.ended = 0

    def start(self, total, msg):
        self.total, self.done, self.msg = total, 0, msg

    def step(self, n=1):
        self.done += n
        self.check()

    def say(self, msg):
        self.msg = msg

    def log(self, *a):
        self.logs.append(" ".join(map(str, a)).strip())

    def check(self):
        if self.stop:
            raise Cancelled()

    def public(self):
        el = (self.ended or time.time()) - self.started if self.started else 0
        eta = el / self.done * (self.total - self.done) if self.state == "running" and self.done and el > 5 else 0
        return {"id": self.id, "name": self.name, "state": self.state, "msg": self.msg, "done": self.done,
                "total": self.total, "eta": round(eta), "logs": list(self.logs)[-40:]}


class Runner:
    def __init__(self):
        self.q, self.jobs, self.n = queue.Queue(), collections.OrderedDict(), 0
        self.lock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True).start()

    def add(self, name, fn):
        with self.lock:
            for j in self.jobs.values():          # same job already waiting or running
                if j.name == name and j.state in ("waiting", "running"):
                    return j
            self.n += 1
            j = self.jobs[self.n] = Job(self.n, name, fn)
            for k in list(self.jobs):
                if len(self.jobs) <= 30:
                    break
                if self.jobs[k].state not in ("waiting", "running"):
                    del self.jobs[k]
        self.q.put(j)
        return j

    def busy(self):
        return any(j.state in ("waiting", "running") for j in list(self.jobs.values()))

    def _loop(self):
        while True:
            j = self.q.get()
            if j.stop:
                j.state, j.msg = "stopped", "Stopped"
                continue
            j.state, j.started = "running", time.time()
            try:
                res = j.fn(j)
                j.state, j.msg = "done", res or "Done"
            except Cancelled:
                j.state, j.msg = "stopped", "Stopped. Finished work was kept."
            except Exception as e:
                j.state, j.msg = "failed", str(e) or type(e).__name__
                j.log(traceback.format_exc())
                traceback.print_exc()
            j.ended = time.time()
