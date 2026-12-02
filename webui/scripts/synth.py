"""Write a synthetic demo snapshot with a large graph, for checking the UI's speed.

    python scripts/synth.py 3000 dist-big/demo.json [--deep]

The graph mimics a CPU design-space sweep: per CPU configuration a filelist, a simulator and
bitstreams with timing reports; per benchmark build an elf; a cycle count per (simulator, elf);
a report per benchmark. The node shapes match `/api/state` (ids, deps, point, uses, statuses).
`describe` is taken from demo/demo.json.

With --deep the graph is instead about as many ranks deep as it is wide, each node reading two
of the previous rank: the worst case for drawing, since zoomed out every node is on screen.
"""
import hashlib
import itertools
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent


def main(target: int, out: Path, deep: bool = False) -> None:
    rng = random.Random(1)
    nodes: list[dict] = []

    def node(kind: str, rule: str, point: dict, uses: dict, deps: list[str]) -> str:
        nid = hashlib.sha1(json.dumps([kind, point], sort_keys=True).encode()).hexdigest()[:20]
        status = rng.choices(["fresh", "stale", "missing", "failed", "blocked", "pending"],
                             [70, 8, 15, 2, 3, 2])[0]
        nodes.append({"id": nid, "kind": kind, "rule": rule, "point": point, "deps": deps,
                      "status": status, "action": "use" if status == "fresh" else "build",
                      "reason": "", "sticky": kind == "bitstream", "stored": status != "missing",
                      "uses": uses})
        return nid

    if deep:
        width = max(2, round(target ** 0.5))
        prev: list[str] = []
        for r in range(max(1, target // width)):
            cur = []
            for i in range(width):
                deps = rng.sample(prev, min(2, len(prev)))
                cur.append(node(f"stage{r % 7}", f"stage{r % 7}", {"step": r, "lane": i},
                                {"step": [r], "lane": [i]}, deps))
            prev = cur
        return write(nodes, out)

    # pick the sweep's size so the node count lands near `target`
    cpus = ["turvo32", "picorv32", "ibex", "cv32e40p", "serv", "vexrisc"]
    icaches = [0, 1024, 2048, 4096, 8192, 16384]
    flags = ["-O2", "-O3", "-Os"]
    targets, seeds = ["nexys_video", "arty_a7", "genesys2"], [0, 1, 2]
    for n_cpu, n_ic, n_bench in itertools.product(range(2, 7), range(2, 7), range(4, 400)):
        configs = n_cpu * n_ic
        elfs = n_bench * len(flags)
        total = configs * (2 + 2 * len(targets) * len(seeds)) + elfs + configs * elfs + n_bench
        if total >= target:
            break
    benches = [f"bench{i:03d}" for i in range(n_bench)]

    elf_ids = {}
    for b, f in itertools.product(benches, flags):
        elf_ids[b, f] = node("elf", "compile", {"sw.bench": b, "sw.flags": f},
                             {"sw.bench": [b], "sw.flags": [f], "sw.isa": ["rv32imc"]}, [])
    by_bench: dict[str, list[str]] = {b: [] for b in benches}
    for c, ic in itertools.product(cpus[:n_cpu], icaches[:n_ic]):
        base = {"cpu": [c], "cpu.icache": [ic], "cpu.top": [f"{c}_top"]}
        point = {"cpu": c, "cpu.icache": ic}
        fl = node("filelist", "collect_rtl", point, base, [])
        sim = node("simulator", "verilate", point, {**base, "exec": ["verilator"]}, [fl])
        for t, s in itertools.product(targets, seeds):
            bit = node("bitstream", "implement", {**point, "target": t, "impl.seed": s},
                       {**base, "target": [t], "impl.seed": [s]}, [fl])
            node("timing", "report_timing", {**point, "target": t, "impl.seed": s},
                 {**base, "target": [t], "impl.seed": [s]}, [bit])
        for (b, f), elf in elf_ids.items():
            by_bench[b].append(node("cycles", "run_bench", {**point, "sw.bench": b, "sw.flags": f},
                                    {**base, "exec": ["verilator"], "sw.bench": [b], "sw.flags": [f],
                                     "sw.isa": ["rv32imc"]}, [sim, elf]))
    for b in benches:
        node("report", "summarize", {"sw.bench": b}, {"sw.bench": [b]}, by_bench[b])
    write(nodes, out)


def write(nodes: list[dict], out: Path) -> None:
    demo = json.loads((HERE / "demo" / "demo.json").read_text())
    demo["state"]["nodes"] = nodes
    demo["state"]["requests"] = []
    demo["state"]["project"]["name"] = f"synthetic ({len(nodes)} artifacts)"
    demo["nodes"], demo["logs"] = {}, {}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(demo))
    edges = sum(len(n["deps"]) for n in nodes)
    print(f"{out}: {len(nodes)} nodes, {edges} edges, {out.stat().st_size // 1024} KB")


if __name__ == "__main__":
    main(int(sys.argv[1]), Path(sys.argv[2]), "--deep" in sys.argv[3:])
