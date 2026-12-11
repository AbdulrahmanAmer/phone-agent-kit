"""Background jobs in the Ubuntu sandbox that keep running after a call ends.

Each job runs in its own detached process. When it ends, the phone shows a notification
(name and exit code only), and a summary lands in /root/phone/.phone/jobs/ so the next
Claude session, through Remote Control or the connector, starts with the result.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import signal
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from . import sandboxfs, system
from .config import JOBS, SANDBOX, distro_login, private_dir

type State = Literal["running", "done", "failed", "stopped"]


@dataclass
class Job:
    id: str
    name: str
    command: str
    started: float
    state: State = "running"
    exit_code: int | None = None
    ended: float | None = None
    pid: int | None = None
    seen: bool = False

    @property
    def dir(self) -> Path:
        return JOBS / self.id

    @property
    def log(self) -> Path:
        return self.dir / "output.log"

    def save(self) -> None:
        tmp = self.dir / "job.tmp"
        tmp.write_text(json.dumps(asdict(self)))
        tmp.replace(self.dir / "job.json")

    @property
    def took(self) -> str:
        secs = int((self.ended or time.time()) - self.started)
        return f"{secs // 3600}h {secs // 60 % 60}m" if secs >= 3600 else f"{secs // 60}m {secs % 60}s"

    def line(self) -> str:
        code = "" if self.exit_code is None else f", exit {self.exit_code}"
        return f"{self.id} {self.name}: {self.state}{code}, {self.took}"


def get(jid: str) -> Job | None:
    if not jid.isalnum():
        return None
    try:
        job = Job(**json.loads((JOBS / jid / "job.json").read_text()))
    except (FileNotFoundError, json.JSONDecodeError, TypeError):
        return None
    if job.state == "running" and job.pid and not _alive(job.pid):
        job.state, job.ended = "failed", time.time()  # the runner itself died (reboot, killed)
        job.save()
    return job


def all_jobs() -> list[Job]:
    jobs = (get(p.name) for p in JOBS.iterdir()) if JOBS.is_dir() else ()
    return sorted((j for j in jobs if j), key=lambda j: j.started, reverse=True)


def start(name: str, command: str) -> Job:
    job = Job(id=time.strftime("%m%d") + secrets.token_hex(2), name=name, command=command, started=time.time())
    private_dir(job.dir)
    job.save()
    proc = subprocess.Popen([sys.executable, "-m", "phonekit", "job-run", job.id],
                            start_new_session=True, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent)})
    job.pid = proc.pid
    job.save()
    return job


def run(jid: str) -> int:
    """Body of the detached runner process."""
    job = get(jid)
    if job is None:
        return 2
    with job.log.open("wb") as out:
        proc = subprocess.Popen(distro_login(job.command), stdout=out, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL)
        job.pid = os.getpid()
        job.save()
        code = proc.wait()
    job = get(jid) or job
    if job.state != "stopped":
        job.state = "done" if code == 0 else "failed"
    job.exit_code, job.ended = code, time.time()
    job.save()
    _report(job)
    return 0


def stop(jid: str) -> Job | None:
    job = get(jid)
    if job and job.state == "running" and job.pid:
        job.state = "stopped"
        job.save()
        with contextlib.suppress(ProcessLookupError):
            os.killpg(job.pid, signal.SIGTERM)
    return job


def tail(job: Job, lines: int) -> str:
    try:
        return "\n".join(job.log.read_text(errors="replace").splitlines()[-lines:])
    except FileNotFoundError:
        return ""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _report(job: Job) -> None:
    summary = (f"# Job {job.id}: {job.name}\n\n- State: {job.state} (exit {job.exit_code})\n"
               f"- Took: {job.took}\n- Command: `{job.command}`\n\n## Last lines\n\n```\n{tail(job, 25)}\n```\n")
    try:
        sandboxfs.write(f"{SANDBOX}/.phone/jobs", f"{job.id}.md", summary)
        sandboxfs.write(f"{SANDBOX}/.phone", "last-job.md", summary)
    except OSError:
        pass
    word = "finished" if job.state == "done" else job.state
    system.notify(f"pk-job-{job.id}", f"Phone job {word}: {job.name}",
                  f"Exit {job.exit_code} after {job.took}. Tap to open Claude Duet.", open_duet=True)
