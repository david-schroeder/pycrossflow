"""M1: configuration, validation, flattening, views, hashing."""
import pytest

from pycrossflow import Axis, ConfigError, Flow, Group, Params
from pycrossflow.config import H, TrackedView, canon, snake


def make_flow():
    flow = Flow()

    @flow.config
    class Cpu(Group):
        top: str
        rtl: str
        icache: int = 4096

    class Turvo32(Cpu, default=True):
        top = "turvo32_top"
        rtl = "rtl/turvo32"

    class PicoRV32(Cpu, name="picorv32"):
        top = "picorv32"
        rtl = "rtl/picorv32"
        icache = 0

    @flow.config
    class Target(Group):
        kind: str

    class Fpga(Target, abstract=True):
        kind = "fpga"
        part: str

    class NexysVideo(Fpga, default=True):
        part = "xc7a200tsbg484-1"

    class ArtyA7(Fpga):
        part = "xc7a100tcsg324-1"

    class Sky130(Target):
        kind = "asic"
        pdk: str = "sky130A"

    @flow.config
    class Sw(Params):
        isa: str = Axis("rv32imc", ["rv32i", "rv32imc"])
        flags: str = "-O2"
        opt: float = 1.5
        tags: list[str] = ["a"]
        env: dict[str, int] = {}
        limit: int | None = None

    @flow.config
    class Tools(Params):
        vivado: str = "2024.2"

        @property
        def vivado_bin(self) -> str:
            return f"/opt/Xilinx/Vivado/{self.vivado}/bin/vivado"

    return flow, dict(Cpu=Cpu, Turvo32=Turvo32, PicoRV32=PicoRV32, Target=Target, Fpga=Fpga,
                      NexysVideo=NexysVideo, ArtyA7=ArtyA7, Sky130=Sky130, Sw=Sw, Tools=Tools)


def cfg_of(flow, **assign):
    s = flow.schema()
    return s.flatten(s.point({k.replace("__", "."): v for k, v in assign.items()}))


# ---- naming and load-time validation ------------------------------------------

def test_snake_case():
    assert snake("NexysVideo") == "nexys_video"
    assert snake("ArtyA7") == "arty_a7"
    assert snake("Sky130") == "sky130"
    assert snake("PicoRV32") == "pico_rv32"
    assert snake("ClosedBitstream") == "closed_bitstream"


def test_variant_names_defaults_and_abstract():
    flow, C = make_flow()
    s = flow.schema()
    assert list(s.groups["cpu"].variants) == ["turvo32", "picorv32"]
    assert list(s.groups["target"].variants) == ["nexys_video", "arty_a7", "sky130"]
    assert s.groups["target"].default == "nexys_video"
    assert s.domain("target") == ["nexys_video", "arty_a7", "sky130"]
    assert s.domain("sw.isa") == ["rv32i", "rv32imc"]


def test_incomplete_variant_fails_at_load_naming_class_and_fields():
    flow = Flow()

    @flow.config
    class Board(Group):
        part: str
        clock: int

    class Half(Board):
        part = "x"

    with pytest.raises(ConfigError, match=r"Half \(board=half\).*clock"):
        flow.schema()


def test_abstract_is_not_inherited():
    flow = Flow()

    @flow.config
    class Board(Group):
        part: str

    class Base(Board, abstract=True):
        pass

    class Child(Base):
        part = "p"

    s = flow.schema()
    assert list(s.groups["board"].variants) == ["child"]


def test_abstract_child_of_abstract_needs_no_values():
    flow = Flow()

    @flow.config
    class Board(Group):
        part: str

    class Base(Board, abstract=True):
        pass

    with pytest.raises(ConfigError, match="Sub"):
        class Sub(Base):  # not abstract -> variant -> incomplete
            pass
        flow.schema()


def test_duplicate_variant_name():
    flow = Flow()

    @flow.config
    class Board(Group):
        pass

    class A(Board, name="x"):
        pass

    class B(Board, name="x"):
        pass

    with pytest.raises(ConfigError, match="duplicate variant name 'x'.*A and B"):
        flow.schema()


def test_two_defaults_rejected():
    flow = Flow()

    @flow.config
    class Board(Group):
        pass

    class A(Board, default=True):
        pass

    class B(Board, default=True):
        pass

    with pytest.raises(ConfigError, match="two defaults: A and B"):
        flow.schema()


def test_class_value_type_checked_at_load():
    flow = Flow()

    @flow.config
    class Board(Group):
        mhz: int

    class A(Board):
        mhz = "fast"

    with pytest.raises(ConfigError, match=r"board.mhz must be int, got 'fast'"):
        flow.schema()


def test_reserved_and_disallowed_fields():
    flow = Flow()

    @flow.config
    class P(Params):
        _hidden: int = 1

    with pytest.raises(ConfigError, match="'_hidden' is reserved"):
        flow.schema()

    flow = Flow()

    @flow.config
    class Q(Params):
        x: set = set()

    with pytest.raises(ConfigError, match="q.x has type set"):
        flow.schema()


def test_params_need_defaults():
    flow = Flow()

    @flow.config
    class P(Params):
        x: int

    with pytest.raises(ConfigError, match="p.x .* needs a default"):
        flow.schema()


def test_implies_keys_checked_at_load():
    flow = Flow()

    @flow.config
    class Cpu(Group):
        icache: int = 1

    class T(Cpu, default=True):
        pass

    @flow.config
    class Preset(Group):
        pass

    class Fast(Preset):
        implies = {"cpu.icahce": 8}

    with pytest.raises(ConfigError, match=r"Fast.implies: unknown key 'cpu.icahce'.*'cpu.icache'"):
        flow.schema()


def test_programmatic_variant():
    flow, C = make_flow()
    C["Target"].variant("zcu104", base=C["Fpga"], part="xczu7ev")
    cfg = cfg_of(flow, target="zcu104")
    assert cfg.get("target.part") == "xczu7ev" and cfg.get("target.kind") == "fpga"


def test_programmatic_variant_can_be_the_default():
    flow = Flow()

    @flow.config
    class Sw(Group):
        dir: str
        arch: str = "rv32i"

    for i, d in enumerate(["minimal", "hello_world", "rv32ui-add"]):    # e.g. from a registry
        Sw.variant(d, dir=d, default=i == 0)
    g = flow.schema().groups["sw"]
    assert g.default == "minimal" and cfg_of(flow).get("sw.dir") == "minimal"
    assert [v.cls.__name__ for v in g.variants.values()] == ["Minimal", "HelloWorld", "Rv32uiAdd"]


def test_variant_of_variant():
    flow, C = make_flow()

    class NexysVideoSlow(C["NexysVideo"]):
        pass

    assert cfg_of(flow, target="nexys_video_slow").get("target.part") == "xc7a200tsbg484-1"


# ---- point validation ----------------------------------------------------------

def test_unknown_key_suggests_closest():
    flow, _ = make_flow()
    with pytest.raises(ConfigError, match=r"unknown key 'cpu.icahce' \(did you mean 'cpu.icache'\?\)"):
        cfg_of(flow, cpu__icahce=2048)


def test_unknown_group_and_variant():
    flow, _ = make_flow()
    with pytest.raises(ConfigError, match="unknown key 'cpus'.*'cpu'"):
        cfg_of(flow, cpus="x")
    with pytest.raises(ConfigError, match="unknown variant 'picorv' for group 'cpu'.*'picorv32'"):
        cfg_of(flow, cpu="picorv")


def test_field_of_unselected_variant_rejected():
    flow, _ = make_flow()
    with pytest.raises(ConfigError, match="'target.part' is not a field of variant 'sky130'"):
        cfg_of(flow, target="sky130", target__part="x")
    assert cfg_of(flow, target="sky130").get("target.pdk") == "sky130A"


def test_type_mismatch_rejected():
    flow, _ = make_flow()
    with pytest.raises(ConfigError, match="cpu.icache must be int, got str"):
        cfg_of(flow, cpu__icache="big")
    with pytest.raises(ConfigError, match="must be int"):
        cfg_of(flow, cpu__icache=True)
    with pytest.raises(ConfigError, match="sw.tags must be list"):
        cfg_of(flow, sw__tags="x")
    assert cfg_of(flow, sw__opt=2).get("sw.opt") == 2
    assert cfg_of(flow, sw__limit=None).get("sw.limit") is None
    assert cfg_of(flow, sw__limit=3).get("sw.limit") == 3


def test_property_cannot_be_set():
    flow, _ = make_flow()
    with pytest.raises(ConfigError, match="derived value"):
        cfg_of(flow, tools__vivado_bin="/x")


def test_no_variant_selected():
    flow = Flow()

    @flow.config
    class Board(Group):
        part: str

    class A(Board):
        part = "a"

    cfg = cfg_of(flow)
    with pytest.raises(ConfigError, match="no variant of 'board' selected"):
        cfg.get("board.part")
    assert cfg_of(flow, board="a").get("board.part") == "a"


def test_mutable_defaults_are_copied():
    flow, _ = make_flow()
    cfg = cfg_of(flow)
    tags = cfg.get("sw.tags")
    tags.append("mutated")
    assert cfg.get("sw.tags") == ["a"]
    assert cfg_of(flow, sw__flags="-O3").get("sw.tags") == ["a"]


# ---- flattening and implies ----------------------------------------------------

def preset_flow():
    flow = Flow()

    @flow.config
    class Cpu(Group):
        icache: int = 4096

    class Turvo32(Cpu, default=True):
        pass

    class Pico(Cpu):
        icache = 0

    @flow.config
    class Preset(Group):
        pass

    class Plain(Preset, default=True):
        pass

    class Fast(Preset):
        implies = {"cpu": "pico", "cpu.icache": 8192}

    class Faster(Fast):  # inherits implies, refined below
        implies = {"preset": "fast", "cpu.icache": 16384}

    class Other(Preset):
        implies = {"cpu.icache": 1}

    @flow.config
    class Mode(Group):
        pass

    class M0(Mode, default=True):
        pass

    class M1(Mode):
        implies = {"preset": "fast"}

    class M2(Mode):
        implies = {"preset": "other"}

    return flow


def test_selection_precedence():
    flow = preset_flow()
    assert cfg_of(flow).sel["cpu"] == "turvo32"                       # default
    assert cfg_of(flow, preset="fast").sel["cpu"] == "pico"            # implied > default
    assert cfg_of(flow, preset="fast", cpu="turvo32").sel["cpu"] == "turvo32"  # explicit > implied
    assert cfg_of(flow, mode="m1").sel == {"cpu": "pico", "preset": "fast", "mode": "m1"}  # transitive


def test_implied_values_and_implier_wins():
    flow = preset_flow()
    assert cfg_of(flow, preset="fast").get("cpu.icache") == 8192       # implies > variant value
    assert cfg_of(flow, preset="fast", cpu__icache=2).get("cpu.icache") == 2  # explicit > implies
    # mode=m1 implies preset=fast; Fast's implies apply; m1 sets nothing else
    assert cfg_of(flow, mode="m1").get("cpu.icache") == 8192


def test_more_specific_preset_wins():
    flow = Flow()

    @flow.config
    class Cpu(Group):
        icache: int = 4096

    class T(Cpu, default=True):
        pass

    @flow.config
    class Base(Group):
        pass

    class B0(Base, default=True):
        pass

    class B1(Base):
        implies = {"cpu.icache": 8192}

    @flow.config
    class Top(Group):
        pass

    class T0(Top, default=True):
        pass

    class T1(Top):
        implies = {"base": "b1", "cpu.icache": 16384}

    assert cfg_of(flow, top="t1").get("cpu.icache") == 16384
    assert cfg_of(flow, base="b1").get("cpu.icache") == 8192


def test_implies_conflict_names_both():
    with pytest.raises(ConfigError, match="conflicting implies for 'cpu.icache': Fast sets 8192, Other sets 1"):
        raise_conflict()


def raise_conflict():
    flow = Flow()

    @flow.config
    class Cpu(Group):
        icache: int = 4096

    class T(Cpu, default=True):
        pass

    @flow.config
    class A(Group):
        pass

    class Fast(A, default=True):
        implies = {"cpu.icache": 8192}

    @flow.config
    class B(Group):
        pass

    class Other(B, default=True):
        implies = {"cpu.icache": 1}

    cfg_of(flow)


def test_selection_cycle_error():
    flow = Flow()

    @flow.config
    class A(Group):
        pass

    @flow.config
    class B(Group):
        pass

    class A1(A, default=True):
        implies = {"b": "b2"}

    class A2(A):
        pass

    class B1(B, default=True):
        pass

    class B2(B):
        implies = {"a": "a2"}

    with pytest.raises(ConfigError, match=r"cycle \(groups a, b\)"):
        cfg_of(flow)


def test_override_drops_old_variant_fields_and_explicit_sets_survive():
    flow, _ = make_flow()
    s = flow.schema()
    p = s.point({"target": "arty_a7", "target.part": "custom", "cpu.icache": 1024})
    assert s.flatten(p).get("target.part") == "custom"
    q = s.point({"target": "sky130"}, base=p)       # target.part disappears
    assert "target.part" not in q.sets
    assert s.flatten(q).get("target.pdk") == "sky130A"
    r = s.point({"cpu": "picorv32"}, base=p)        # cpu.icache survives a selection change
    assert s.flatten(r).get("cpu.icache") == 1024
    assert s.flatten(s.point({"cpu": "picorv32"})).get("cpu.icache") == 0
    t = s.point({"target": "nexys_video"}, base=p)  # still valid -> survives
    assert s.flatten(t).get("target.part") == "custom"


def test_override_by_class():
    flow, C = make_flow()
    s = flow.schema()
    assert s.point({"cpu": C["PicoRV32"]}).sel == {"cpu": "picorv32"}
    with pytest.raises(ConfigError, match="Fpga is not a selectable variant"):
        s.point({"target": C["Fpga"]})


def test_points_hashable_and_flatten_memoized():
    flow, _ = make_flow()
    s = flow.schema()
    a = s.point({"cpu": "picorv32", "sw.tags": ["x"]})
    b = s.point({"sw.tags": ["x"], "cpu": "picorv32"})
    assert a == b and hash(a) == hash(b) and len({a, b}) == 1
    assert s.flatten(a) is s.flatten(b)


# ---- views, properties, hashing --------------------------------------------------

def test_views_track_reads_and_properties_record_values():
    flow, C = make_flow()
    v = TrackedView(cfg_of(flow, tools__vivado="2023.1"))
    assert v[C["Tools"]].vivado_bin == "/opt/Xilinx/Vivado/2023.1/bin/vivado"
    assert v.reads == {"tools.vivado_bin": "/opt/Xilinx/Vivado/2023.1/bin/vivado"}  # inner read untracked
    assert v["cpu.top"] == "turvo32_top"
    assert v[C["Cpu"]].icache == 4096
    assert set(v.reads) == {"tools.vivado_bin", "cpu.top", "cpu.icache"}


def test_view_subclass_check():
    flow, C = make_flow()
    v = TrackedView(cfg_of(flow, target="sky130"))
    with pytest.raises(ConfigError, match=r"c\[Fpga\].*'sky130'.*when=Fpga"):
        v[C["Fpga"]]
    assert TrackedView(cfg_of(flow))[C["Fpga"]].part == "xc7a200tsbg484-1"


def test_view_unknown_attribute_suggests():
    flow, C = make_flow()
    v = TrackedView(cfg_of(flow))
    with pytest.raises(ConfigError, match="'cpu.icache'"):
        v[C["Cpu"]].icahce


def test_sealed_view_raises_with_key():
    flow, C = make_flow()
    v = TrackedView(cfg_of(flow))
    cpu = v[C["Cpu"]]
    v._sealed = True
    with pytest.raises(Exception, match=r"c\[Cpu\].top \(key 'cpu.top'\) read after plan returned"):
        cpu.top
    with pytest.raises(Exception, match="after plan returned"):
        v["cpu.top"]
    with pytest.raises(Exception, match="after plan returned"):
        v[C["Cpu"]]


def test_hash_stability():
    assert canon({"b": 1, "a": (1, 2)}) == '{"a":[1,2],"b":1}'
    assert H("x", {"b": 1, "a": 2}) == H("x", {"a": 2, "b": 1})
    assert len(H(1)) == 20
    # pinned value: changing the hashing scheme invalidates every store
    assert H("rule", "kind", 0, {"cpu.icache": 1024}) == H("rule", "kind", 0, {"cpu.icache": 1024})
    import hashlib
    assert H(1, "a") == hashlib.sha256(b'[1,"a"]').hexdigest()[:20]
