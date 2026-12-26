"""Another machine's checkout and its store, reached with `ssh`, `tar` and `flock`."""
from __future__ import annotations

import contextlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Iterable, Iterator

from ..config import FlowError, warn
from ..store import Store

LOST = 255   # ssh's exit code when it can't connect, or the connection breaks
REPLY = "xflow-agent: "   # starts what is meant for us: a login shell may print more
SSH = ["ssh", "-oBatchMode=yes", "-oConnectTimeout=10", "-oServerAliveInterval=15", "-oServerAliveCountMax=4"]
Entry = tuple[str, str]   # (id, fp)
ASK, CLAIM, USE = 0, 1, 2   # what `states` does besides asking, on a hub: claim it if nobody has it; note its use


class Lost(FlowError):
    """The machine can't be reached, or the connection broke."""


def _one_connection() -> list[str]:
    """Options that make the commands of a run share one connection per machine."""
    d = Path("/tmp", f"xflow-ssh-{os.getuid()}")
    with contextlib.suppress(OSError):
        d.mkdir(mode=0o700, exist_ok=True)
        if d.lstat().st_uid == os.getuid() and not d.is_symlink():
            return ["-oControlMaster=auto", f"-oControlPath={d}/%C", "-oControlPersist=60"]
    return []


class Place:
    """`HOST:PATH`, `HOST` for a project at the same place below the home directory as here, the
    `PATH` (with a slash) of one on this machine, or `.` for this one."""

    strict = False    # whether a folder that is there but can't be used is an error, not only a warning
    lease = 600.0     # seconds that a claim on a hub holds unless it is renewed

    def __init__(self, spec: str, root: Path):
        host, _, path = spec.partition(":")
        self.host: str | None = host
        if host == "." or "/" in host:
            self.host, path = None, os.path.normpath(root / os.path.expanduser(spec))
        elif not path:
            path = os.path.relpath(root, Path.home().resolve())
            if path.startswith(".."):
                raise FlowError(f"{host}: this project isn't below your home directory, so say where it is there: "
                                f"{host}:/path/to/project")
        self.name, self.path, self.root = self.host or ("here" if path == str(root) else path), path.removeprefix("~/"), root
        self.base = ""      # the absolute path of its store's folder, once reached
        self.lost = False   # it couldn't be reached: not tried again
        self.lock = threading.Lock()
        self.copies = threading.Semaphore(4)   # copied at a time
        self.asking: tuple[dict[Entry, int], Future] | None = None
        self.warned = False
        self.copying: set[subprocess.Popen] = set()

    # ---- running something there -----------------------------------------------------

    def command(self, script: str, login: bool = False) -> list[str]:
        """The command that runs a shell script there, starting in the home directory. `login`: with
        what a login sets, such as the PATH."""
        if self.host is None:
            return ["sh", "-c", script]
        remote = f"exec sh -c {shlex.quote(script)}"
        return [*SSH, *_one_connection(), self.host, f'exec "$SHELL" -lc {shlex.quote(remote)}' if login else remote]

    def run(self, script: str, login: bool = False, **kw: Any) -> subprocess.CompletedProcess:
        """Run a shell script there; `Lost` if the connection fails. In a session of its own: Ctrl+C
        would end a connection that other commands share."""
        r = subprocess.run(self.command(script, login), stderr=subprocess.PIPE, start_new_session=True, **kw)
        if self.host and r.returncode == LOST:
            raise Lost(f"{self.name}: {self._last(r.stderr) or 'the connection broke'}")
        return r

    @staticmethod
    def _last(err: bytes, n: int = 1) -> str:
        return "\n  ".join(err.decode(errors="replace").strip().splitlines()[-n:])

    def reach(self) -> bool:
        """Whether it can be used, with a warning if not. Tried once."""
        with self.lock:
            if not self.base and not self.lost:
                try:
                    r = self.run(f'b=$({self._where_script()}) && echo "{REPLY}$b"', login=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
                    said = [x[len(REPLY):] for x in os.fsdecode(r.stdout).splitlines() if x.startswith(REPLY)]
                    if not said:
                        raise (FlowError if self.strict else Lost)(
                            f"{self.name}: {self._last(r.stderr) or f'exit code {r.returncode}'}")
                    self.base = said[-1]
                except Lost as e:
                    self.lost = True
                    warn(f"{e}; going on without it")
            return not self.lost

    def _where_script(self) -> str:
        """Prints the absolute path of the store's folder."""
        return (f'cd {shlex.quote(self.path)} && cd "$(pwd -P)" && b="${{CROSSFLOW_STORE:-build}}" && '
                'case "$b" in /*) echo "$b";; *) echo "$PWD/$b";; esac')

    # ---- its store ---------------------------------------------------------------------

    def ask(self, id: str, fp: str, claim: bool = False) -> str | None:
        """"here" if it has the entry, "building" (and by whom, on a hub) if it is being made, "" if not,
        None if it can't be reached. What several threads ask for at the same time goes there as one
        question. `claim`: if it is "", tell others (on a hub) that this command makes it now."""
        with self.lock:
            first = self.asking is None
            if self.asking is None:
                self.asking = {}, Future()
            entries, answer = self.asking
            entries[id, fp] = CLAIM if claim else ASK
        if first:
            time.sleep(0.05)
            with self.lock:
                self.asking = None
            try:
                answer.set_result(self.states(entries))
            except BaseException as e:
                answer.set_exception(e)
        states = answer.result()
        return None if states is None else states.get((id, fp), "")

    def states(self, entries: dict[Entry, int]) -> dict[Entry, str] | None:
        """What `ask` says about many (entry -> ASK, CLAIM or USE); those that are "" are left out."""
        if not entries:
            return {}
        try:
            r = self.run(f"cd {shlex.quote(self.base + '/store')} 2>/dev/null || exit 0\n{self._ask_script()}",
                         input="".join(f"{i} {fp} {how}\n" for (i, fp), how in entries.items()).encode(),
                         stdout=subprocess.PIPE)
        except Lost:
            return None
        if r.returncode:
            if not self.warned:
                warn(f"{self.name}: {self._last(r.stderr) or f'exit code {r.returncode}'}; going on without it")
            self.warned = True
            return None
        return {(i, fp): state for i, fp, state in (x.split(" ", 2) for x in r.stdout.decode().splitlines())}

    def _ask_script(self) -> str:
        """Reads "<id> <fp> <how>" lines and prints "<id> <fp> <state>" for those that have one."""
        return """have() { [ -e $1/$2/result.json ] && [ ! -e $1/$2/inputs-changed ] && echo $1 $2 here; }
            while read i f c; do
                have $i $f && continue
                [ -d $i/$f ] || continue
                if flock -n -s $i/.lock true </dev/null; then have $i $f; else echo $i $f building; fi
            done; true"""

    def _tar_script(self, id: str, fp: str, changed: bool) -> str:
        """Writes the entry as a tar file; fails if it isn't complete, or was replaced meanwhile. gc waits
        for it, and so does a rebuild, unless that has begun (it may be waiting itself). `changed`: also
        one whose inputs changed while it was built."""
        return f"""[ -e ../../.lock ] && exec 8<../../.lock && flock -s 8
            [ -e .lock ] && exec 9<.lock && flock -n -s 9
            [ -e {fp}/result.json ] {"" if changed else f"&& [ ! -e {fp}/inputs-changed ]"} || exit 1
            was=$(cksum < {fp}/meta.json) && tar -c {fp} && [ -e {fp}/result.json ] && [ "$(cksum < {fp}/meta.json)" = "$was" ]"""

    def _pack(self, id: str, fp: str, changed: bool = False) -> str:
        """The whole script that does that."""
        return f"cd {shlex.quote(f'{self.base}/store/{id}')} || exit 1\n{self._tar_script(id, fp, changed)}"

    def fetch(self, store: Store, id: str, fp: str) -> bool:
        """Copy the entry (id, fp) into `store`; False if it isn't there any more, `Lost` if the
        connection breaks."""
        with self.copies, store.lock(id), tempfile.TemporaryDirectory(prefix=".fetch-", dir=store.dir / id) as tmp:
            new = Path(tmp, "x")   # a level further down than entries are
            new.mkdir()
            with self._copying(self.command(self._pack(id, fp)), stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as p:
                got = subprocess.run(["tar", "-x", "-C", new], stdin=p.stdout, stderr=subprocess.PIPE)
            if self.host and p.returncode == LOST:
                raise Lost(f"{self.name}: the connection broke")
            if p.returncode:
                return False
            if got.returncode or not (new / fp / "result.json").exists():
                raise FlowError(f"couldn't unpack {id[:12]} from {self.name}: {self._last(got.stderr)}")
            os.rename(new / fp, store.prepare(id, fp))
            store.use(id, fp)
            return True

    def send(self, source: Place, id: str, fp: str, names: Iterable[Entry] = ()) -> None:
        """Copy the entry (id, fp) from `source` to here. One that is here already stays as it is. It is
        unpacked first, and put in its place only once both ends say that all of it was copied.
        `names`: the entries its files name, sent before."""
        d, new = shlex.quote(f"{self.base}/store/{id}"), f".fetch-{uuid.uuid4().hex}"
        pack, begin = source._pack(id, fp, changed=True), f"umask 002; mkdir -p {d}/{new} || exit 1\n"
        unpack = f"cd {d} && exec 8>>../../.lock && flock -s 8 && tar -x -C {new}"
        with self.copies:
            if source.host == self.host:   # it doesn't have to pass here
                r = self.run(f"{begin}{{ ( {pack}\n) && : > {d}/{new}/.sent; }} | ( {unpack} ) && [ -e {d}/{new}/.sent ]",
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
                sent = 0
            else:
                with self._copying(source.command(pack), stdin=subprocess.DEVNULL) as p:
                    r = self.run(begin + unpack, stdin=p.stdout, stdout=subprocess.DEVNULL)
                sent = p.returncode
            if not (r.returncode or sent):
                r = self.run(f"""umask 002; cd {d} && exec 8>>../../.lock 9>>.lock && flock -s 8 && flock 9 || exit 1
                    if [ ! -e {fp}/result.json ]; then
                        {self._keep_script(f"{new}/{fp}", fp, names)}
                        rm -rf {fp} && mv {new}/{fp} {fp} || exit 1
                    fi
                    {self._kept_script(id, fp)}
                    rm -rf {new}""", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        if r.returncode or sent:
            with contextlib.suppress(FlowError):
                self.run(f"rm -rf {d}/{new}", stdin=subprocess.DEVNULL)
            raise FlowError(f"couldn't copy {id[:12]} to {self.name}: {self._last(r.stderr) or r.returncode or sent}")

    def _keep_script(self, new: str, fp: str, names: Iterable[Entry]) -> str:
        """What else to do with an entry, unpacked at `new`, before it is put in its place."""
        return ":"

    def _kept_script(self, id: str, fp: str) -> str:
        """What else to do once it is there."""
        return ":"

    @contextlib.contextmanager
    def _copying(self, cmd: list[str], **kw: Any) -> Iterator[subprocess.Popen]:
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, start_new_session=True, **kw) as p:
            self.copying.add(p)
            try:
                yield p
            finally:
                self.copying.discard(p)

    def stop(self) -> None:
        """End the copies that go on."""
        for p in list(self.copying):
            p.terminate()

    # ---- xflow there -------------------------------------------------------------------

    def _agent(self, what: str) -> str:
        """The script that starts the agent there: in the project, with the same venv as here, and
        within $XFLOW_SHELL, such as `nix develop ~/flake --command`."""
        venv = os.path.relpath(sys.prefix, self.root) if sys.prefix != sys.base_prefix else ""
        return (f"cd {shlex.quote(self.path)} && exec {os.environ.get('XFLOW_SHELL', '')} "
                f"{shlex.quote(f'{venv}/bin/python' if venv else 'python3')} -m pycrossflow.share.agent {what}")

    def agent(self, what: str, request: dict[str, Any]) -> Any:
        """The reply of the agent there to `request`."""
        r = self.run(self._agent(what), login=True, input=json.dumps(request).encode(), stdout=subprocess.PIPE)
        for x in r.stdout.decode(errors="replace").splitlines():
            if x.startswith(REPLY):
                return json.loads(x[len(REPLY):])
        raise FlowError(f"{self.name}: xflow doesn't work there: " + (self._last(r.stderr, 5) or f"exit code {r.returncode}"))

    def follow(self, request: dict[str, Any]) -> subprocess.Popen:
        """The agent there with a run: its reply, the run's output, and what became of it."""
        p = subprocess.Popen(self.command(self._agent("run"), login=True), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        with contextlib.suppress(BrokenPipeError):
            assert p.stdin
            p.stdin.write(json.dumps(request).encode())
            p.stdin.close()
        return p
