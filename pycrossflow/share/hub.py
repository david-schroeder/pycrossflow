"""A folder where several people's commands put finished heavy results, and say what they are
building. Any machine will do that has `sh`, `tar` and `flock`; nothing of pycrossflow runs there."""
from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path
from typing import Iterable

from ..config import FlowError, H
from .place import Entry, Place

FORMAT = "1"   # of the folder's layout: that of a store, and next to the entry <id>/<fp>
#   <id>/.claim-<fp>   "<until> <key> <who> <where>": who is building it, until when that holds
#   <id>/.names-<fp>   the entries that its files name, one "<id>/<fp>" a line; its date is that of the last use

# `use ID FP` notes that an entry was used, and with it all that it names; `used` writes that down
USE = """u=
    use() { [ ! -e $1/.names-$2 ] || { u="$u $1/.names-$2"; while IFS=/ read i f; do use $i $f; done < $1/.names-$2; }; }
    used() { [ -z "$u" ] || touch -c $u 2>/dev/null; }
"""


class Hub(Place):
    """`HOST:PATH`, or a `PATH` on this machine (a mounted share, say). `by` is the name shown to
    others who wait for what this command builds."""

    strict = True

    def __init__(self, spec: str, root: Path, by: str):
        if ":" not in spec and "/" not in spec:
            raise FlowError(f"--hub {spec}: which folder there? {spec}:/path/to/hub")
        super().__init__(spec, root)
        self.by = "".join(by.split())
        # a claim is one process's; that of a detached run (process 0) is everybody's in this checkout
        self.checkout = H(self.by, str(root))[:12]
        self.key = f"{self.checkout}-{os.getpid()}"
        self.where = "-"   # where this command builds

    def _where_script(self) -> str:
        """Finds the store: an empty folder becomes one, any other has to be one."""
        return f"""cd {shlex.quote(self.path)} || exit 1
            if [ ! -e format ]; then   # somebody else may be doing the same just now
                [ -z "$(ls -A | grep -vx -e store -e 'format.*')" ] || {{ echo "{self.path} isn't empty, and isn't a hub" >&2; exit 1; }}
                umask 002; mkdir -p store && echo {FORMAT} > format.$$ && mv -f format.$$ format
            fi
            [ "$(cat format)" = {FORMAT} ] || {{ echo "the hub has format $(cat format), not {FORMAT}" >&2; exit 1; }}
            pwd -P"""

    # ---- claims ------------------------------------------------------------------------

    def _claims(self, script: str, seconds: float = 0, key: str = "") -> str:
        """A script that reads or changes claims, with $all: the lines on stdin. One at a time does,
        which has read its stdin before: a client that vanished would keep the others waiting.
        `state ID FP` tells about an entry that is there or that others are building, `claim ID FP`
        claims it for the next `seconds`."""
        return f"""all=$(cat); umask 002; exec 8>>../.lock 9>>../.claims && flock -s 8 && flock 9 || exit 1
            now=$(date +%s)
            state() {{
                if [ -e $1/$2/result.json ]; then echo $1 $2 here
                elif [ -e $1/.claim-$2 ] && read end key who < $1/.claim-$2 && [ $end -gt $now ] &&
                    [ $key != {self.key} ] && [ $key != {self.checkout}-0 ]; then echo $1 $2 building $key $who
                else return 1; fi
            }}
            claim() {{
                mkdir -p $1 && echo $((now + {int(seconds)})) {key or self.key} {shlex.quote(self.by)} {shlex.quote(self.where)} \\
                    > $1/.claim.tmp && mv -f $1/.claim.tmp $1/.claim-$2
            }}
            {script}"""

    def _ask_script(self) -> str:
        return self._claims(USE + """echo "$all" | {
                while read i f how; do
                    if state $i $f; then [ $how != 2 ] || use $i $f
                    elif [ $how = 1 ]; then claim $i $f || exit 1; fi
                done; used; true
            }""", self.lease)

    def _do(self, script: str, entries: Iterable[Entry], seconds: float = 0, key: str = "") -> list[str]:
        """Run a script on claims for `entries`; the lines it prints."""
        r = self.run(f"cd {shlex.quote(self.base + '/store')} || exit 1\n{self._claims(script, seconds, key)}",
                     input="".join(f"{i} {fp}\n" for i, fp in entries).encode(), stdout=subprocess.PIPE)
        if r.returncode:
            raise FlowError(f"{self.name}: {self._last(r.stderr) or f'exit code {r.returncode}'}")
        return r.stdout.decode().splitlines()

    def claim(self, entries: Iterable[Entry], seconds: float, detached: bool = False) -> dict[Entry, str]:
        """Tell others for the next `seconds` that this command builds `entries`. All or none: if some are
        there, or others are building them, the states of those. So nobody waits while holding claims."""
        out = self._do("""no=$(echo "$all" | while read i f; do state $i $f; done)
            if [ -n "$no" ]; then echo "$no"; else echo "$all" | while read i f; do claim $i $f || exit 1; done; fi""",
                       entries, seconds, f"{self.checkout}-0" if detached else "")
        return {(i, fp): state for i, fp, state in (x.split(" ", 2) for x in out)}

    def renew(self, entries: Iterable[Entry], seconds: float) -> None:
        """Make claims hold for the next `seconds`."""
        self._do('echo "$all" | while read i f; do [ -e $i/$f/result.json ] || claim $i $f; done', entries, seconds)

    def release(self, entries: Iterable[Entry], key: str = "", wait: bool = True) -> None:
        """Take claims back: this command's, or those with the `key`. Without `wait`, it is done after a while."""
        script = f"""echo "$all" | while read i f; do
                [ -e $i/.claim-$f ] && read end key who < $i/.claim-$f && [ $key = {key or self.key} ] && rm -f $i/.claim-$f
            done; true"""
        if wait:
            self._do(script, entries)
            return
        p = subprocess.Popen(self.command(f"cd {shlex.quote(self.base + '/store')} || exit 1\n{self._claims(script)}"),
                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        assert p.stdin
        p.stdin.write("".join(f"{i} {fp}\n" for i, fp in entries).encode())
        p.stdin.close()

    def abandoned(self, key: str) -> bool:
        """Whether a claim is that of a command in this checkout that is gone (killed, say)."""
        checkout, _, pid = key.partition("-")
        if checkout != self.checkout:
            return False
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return True
        except OSError:
            pass
        return False

    # ---- entries -----------------------------------------------------------------------

    def _tar_script(self, id: str, fp: str, changed: bool) -> str:
        return f"{USE}(cd .. && use {id} {fp} && used)\n" + super()._tar_script(id, fp, changed)

    def _keep_script(self, new: str, fp: str, names: Iterable[Entry]) -> str:
        """Others of the group may use it, and remove it later."""
        listed = "".join(f"{i}/{f}\\n" for i, f in sorted(names))
        return f"chmod -R g+rwX {new} && printf '{listed}' > .names-{fp} || exit 1"

    def _kept_script(self, id: str, fp: str) -> str:
        """The claim has served its purpose."""
        return f"rm -f .claim-{fp}; {USE}(cd .. && use {id} {fp}; used)"

    def clean(self, days: float) -> str:
        """Remove what nobody has put there or fetched for that many days."""
        r = self.run(f"""umask 002; cd {shlex.quote(self.base)} && exec 8>>.lock 9>>.claims || exit 1
            n=0; until flock -n 8; do n=$((n + 1)); [ $n -lt 600 ] || {{ echo "it is in use" >&2; exit 1; }}; sleep 1; done
            flock 9 && cd store && now=$(date +%s) && n=0 || exit 1
            rm -rf $(find . -mindepth 2 -maxdepth 2 -name '.fetch-*' -mmin +1440) 2>/dev/null   # copies that broke off
            for x in $(find . -mindepth 2 -maxdepth 2 -name '.names-*' -mmin +{int(days * 1440)}); do
                rm -rf ${{x%/*}}/${{x##*/.names-}} && rm -f $x && n=$((n + 1))
            done
            for c in $(find . -mindepth 2 -maxdepth 2 -name '.claim-*'); do
                read end key who < $c; [ $end -gt $now ] || rm -f $c
            done
            for i in *; do [ ! -d $i ] || [ -n "$(ls -A $i | grep -vFx .lock)" ] || rm -rf ./$i; done
            echo "kept $(find . -mindepth 3 -maxdepth 3 -name result.json | wc -l) entries ($(du -sh . | cut -f1)), removed $n\"""",
                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        if r.returncode:
            raise FlowError(f"{self.name}: {self._last(r.stderr) or f'exit code {r.returncode}'}")
        return r.stdout.decode().strip()
