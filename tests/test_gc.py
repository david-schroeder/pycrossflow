"""gc while the store is in use (SPEC 6): it touches nothing a run or an action works with."""
import threading
from pathlib import Path

import pytest

from pycrossflow import Artifact, Flow, FlowError
from pycrossflow.cli import main
from pycrossflow.store import Store


class Dep(Artifact):
    f: Path


class Top(Artifact):
    f: Path


def project(root: Path, during=lambda: None):
    """Top is built from Dep, and calls `during` halfway through its build."""
    flow = Flow()
    flow.root = root

    @flow.rule(Dep)
    def dep(c):
        src = c.file("src.txt")

        def run(out):
            (out / "f").write_text(src.read_text())
            return Dep(f=out / "f")
        return run

    @flow.rule(Top)
    def top(c):
        d = c.need(Dep)

        def run(out):
            during()
            (out / "f").write_text(d.f.read_text() + "top")
            return Top(f=out / "f")
        return run

    @flow.action
    def look(c):
        d = c.need(Dep)

        def run(work):
            (work / "x").write_text("x")
            during()
            return d.f.read_text() + (work / "x").read_text()
        return run
    return flow


def two_versions_of_dep(root: Path) -> None:
    """Dep built as "new", its latest build, and before that as "old", which the sources are again."""
    for text in ("old", "new", "old"):
        (root / "src.txt").write_text(text)
        project(root).get(Dep)


def refused(root: Path) -> None:
    with pytest.raises(FlowError, match="in use"):
        Store(root).gc()


def test_gc_leaves_a_running_build_and_what_it_reads_alone(tmp_path):
    two_versions_of_dep(tmp_path)
    top = project(tmp_path, during=lambda: refused(tmp_path)).get(Top)
    assert top.f.read_text() == "oldtop"
    kept, removed = Store(tmp_path).gc()            # afterwards it runs, and keeps what Top was made from
    assert (kept, removed) == (3, 0) and top.f.read_text() == "oldtop"


def test_gc_leaves_a_running_action_alone(tmp_path):
    two_versions_of_dep(tmp_path)
    assert project(tmp_path, during=lambda: refused(tmp_path)).do("look") == "oldx"


def test_gc_runs_again_after_a_failure(tmp_path):
    (tmp_path / "src.txt").write_text("x")

    def boom():
        raise RuntimeError("no")
    with pytest.raises(FlowError):
        project(tmp_path, during=boom).get(Top)
    with pytest.raises(RuntimeError):
        project(tmp_path, during=boom).do("look")
    assert Store(tmp_path).gc() == (1, 0) and not (tmp_path / "build/failed").exists()


def test_a_run_waits_for_gc(tmp_path):
    (tmp_path / "src.txt").write_text("x")
    done = threading.Event()
    with Store(tmp_path).in_use(by_gc=True):
        t = threading.Thread(target=lambda: (project(tmp_path).get(Top), done.set()))
        t.start()
        assert not done.wait(.3)
    assert done.wait(5)
    t.join()


def test_dry_runs_and_stores_that_cannot_be_written(tmp_path):
    (tmp_path / "src.txt").write_text("x")
    project(tmp_path).plan(Top)
    assert not (tmp_path / "build").exists()        # planning writes nothing
    (tmp_path / "build").write_text("")             # no directory: nothing can be locked in it
    with Store(tmp_path).in_use():
        pass


def test_gc_in_use_is_an_error_message(tmp_path, monkeypatch, capsys):
    (tmp_path / "crossflow.py").write_text("from pycrossflow import Flow\nflow = Flow()\n")
    monkeypatch.chdir(tmp_path)
    with Store(tmp_path).in_use():
        assert main(["gc"]) == 2
    assert "error: the store" in capsys.readouterr().err
    assert main(["gc"]) == 0
