"""Job state, event log and progress reporting shared by the runner and the web server."""

import threading
import time
import uuid


class Job:
    """One programming session at a time. Events are append-only and replayable over SSE."""

    MAX_EVENTS = 20000

    def __init__(self):
        self.cv = threading.Condition()
        self.events: list[dict] = []
        self.base = 0
        self.thread: threading.Thread | None = None
        self._abort = False
        self._prompts: dict[str, list] = {}

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def emit(self, type: str, **data):
        with self.cv:
            self.events.append({"seq": self.base + len(self.events), "ts": time.time(), "type": type, **data})
            if len(self.events) > self.MAX_EVENTS:
                drop = len(self.events) - self.MAX_EVENTS
                del self.events[:drop]
                self.base += drop
            self.cv.notify_all()

    def since(self, seq: int, timeout: float = 15.0) -> list[dict]:
        with self.cv:
            self.cv.wait_for(lambda: self.base + len(self.events) > seq, timeout)
            return self.events[max(seq, self.base) - self.base :]

    def start(self, fn, cfg: dict):
        with self.cv:
            if self.running:
                raise RuntimeError("a job is already running")
            self._abort = False
            self.base += len(self.events)
            self.events = []
        self.thread = threading.Thread(target=self._run, args=(fn, cfg), daemon=True)
        self.thread.start()

    def _run(self, fn, cfg):
        self.emit("start", cfg=cfg)
        self.emit("state", state="running")
        try:
            fn(self, cfg)
        except BaseException as e:  # last resort, runner handles the expected ones
            self.emit("log", level="error", text=f"Unhandled error: {e}")
        finally:
            self.emit("state", state="idle")

    def abort(self):
        self._abort = True
        with self.cv:
            for ev_ans in self._prompts.values():
                ev_ans[1] = False
                ev_ans[0].set()

    @property
    def aborted(self) -> bool:
        return self._abort

    def check(self):
        if self._abort:
            raise InterruptedError("aborted by user")

    def ask(self, text: str) -> bool:
        """Blocking yes/no dialog in the browser."""
        pid = uuid.uuid4().hex[:8]
        slot = [threading.Event(), False]
        self._prompts[pid] = slot
        self.emit("prompt", pid=pid, text=text)
        self.emit("state", state="waiting")
        try:
            while not slot[0].wait(0.25):
                self.check()
            self.check()
        finally:
            self._prompts.pop(pid, None)
            self.emit("prompt_done", pid=pid, answer=slot[1])
            self.emit("state", state="running")
        return slot[1]

    def answer(self, pid: str, value: bool) -> bool:
        slot = self._prompts.get(pid)
        if not slot:
            return False
        slot[1] = bool(value)
        slot[0].set()
        return True


class Reporter:
    """Drop-in replacement for the tqdm total bar used by the bootloader code."""

    def __init__(self, job: Job):
        self.job = job
        self.done = 0
        self.total = 0
        self._t: dict[str, float] = {}
        self._w: list[tuple[int, float]] = []  # recent (bytes, seconds) of write commands

    def _due(self, key: str, gap: float = 0.1) -> bool:
        now = time.monotonic()
        if now - self._t.get(key, 0.0) >= gap:
            self._t[key] = now
            return True
        return False

    def begin(self, total: int):
        self.done, self.total = 0, total
        self.flush()

    def flush(self):
        self.job.emit("progress", done=self.done, total=self.total)

    def update(self, n: int = 1):
        self.job.check()
        self.done += n
        if self._due("p"):
            self.flush()

    def wrote(self, nbytes: int, seconds: float):
        """Pure write speed: bytes per second spent inside write commands (no erase/verify/overhead)."""
        self._w = (self._w + [(nbytes, seconds)])[-40:]
        if self._due("w", 0.25):
            self.job.emit("wspeed", bps=sum(n for n, _ in self._w) / max(sum(t for _, t in self._w), 1e-6))

    def write(self, msg: str, level: str = "info"):
        text = msg.strip()
        if text:
            text = text[0].upper() + text[1:]
        self.job.emit("log", level=level, text=text)

    def set_postfix(self, **kw):
        self.job.emit("postfix", **kw)

    def stage(self, target_id: int, text: str):
        self.job.emit("stage", id=target_id, text=text)

    def sector(self, target_id: int, sector: int, state: str, done: int = 0, total: int = 0, force: bool = True):
        if force or self._due(f"sec{sector}"):
            self.job.emit("sector", id=target_id, sector=sector, state=state, done=done, total=total)

    def refresh(self):
        pass

    def sub(self, desc: str, total: int):
        return _Sub(self, desc, total)


class _Sub:
    def __init__(self, rep: Reporter, desc: str, total: int):
        self.rep, self.desc, self.total, self.done = rep, desc, total, 0

    def _emit(self):
        self.rep.job.emit("sub", desc=self.desc, done=self.done, total=self.total)

    def __enter__(self):
        self._emit()
        return self

    def update(self, n: int = 1):
        self.rep.job.check()
        self.done += n
        if self.rep._due("sub"):
            self._emit()

    def __exit__(self, exc_type, exc_value, traceback):
        del exc_type, exc_value, traceback
        self.rep.job.emit("sub", desc="", done=0, total=0)
        return False
