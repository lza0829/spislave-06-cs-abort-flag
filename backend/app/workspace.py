# -*- coding: utf-8 -*-
"""跑 iverilog 仿真与 yosys 综合；解析节拍表、MARK 验收段与锁存告警。"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .catalog import DRILLS, INSTANCES, REGISTERS


@dataclass
class RunStats:
    sim_count: int = 0
    synth_count: int = 0
    drill_count: int = 0
    process_faults: int = 0
    last_sim_ms: float = 0.0
    last_synth_ms: float = 0.0
    history: list[dict[str, Any]] = field(default_factory=list)


_ROW_PAT = re.compile(
    r"ROW\s+(\d+)\s+mode=(\d+)\s+cs=(\d+)\s+sclk=(\d+)\s+mosi=(\d+)\s+miso=(\d+)\s+busy=(\d+)\s+"
    r"id=([0-9a-fA-F]+)\s+st=([0-9a-fA-F]+)\s+ct=([0-9a-fA-F]+)\s+da=([0-9a-fA-F]+)\s+"
    r"cn=([0-9a-fA-F]+)\s+fl=([0-9a-fA-F]+)\s+sh=([0-9a-fA-F]+)\s+ve=([0-9a-fA-F]+)"
)
_CHK_PAT = re.compile(
    r"MARK CHK item=(\S+)\s+result=(PASS|FAIL)\s+beat=(\d+)\s+fl=([0-9a-fA-F]{2})\s+"
    r"busy=([01])\s+miso=([01])"
)
_KV_PAT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(\S+)")
_SUMMARY_PAT = re.compile(
    r"MARK SUMMARY fail=(\d+)\s+hp0=(\d+)\s+hp1=(\d+)\s+hp2=(\d+)\s+hp3=(\d+)\s+"
    r"last_fl=([0-9a-fA-F]+)\s+last_data=([0-9a-fA-F]+)"
)


def _kv(tail: str) -> dict[str, str]:
    return {m.group(1): m.group(2) for m in _KV_PAT.finditer(tail)}


def parse_scenario(log: str, rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """从测试台 MARK 行重建「完整/半截」交错场景，并与 ROW 线态节拍做同拍对拍。"""
    rows = rows or []
    checks: list[dict[str, Any]] = []
    for m in _CHK_PAT.finditer(log):
        checks.append(
            {
                "项目": m.group(1),
                "结果": m.group(2),
                "节拍": int(m.group(3)),
                "标志": m.group(4).upper(),
                "忙": m.group(5),
                "串出": m.group(6),
            }
        )
    check_map = {c["项目"]: c["结果"] for c in checks}
    fail_items = [c["项目"] for c in checks if c["结果"] == "FAIL"]

    segments: list[dict[str, Any]] = []
    for line in log.splitlines():
        if line.startswith("MARK SEG "):
            body = line[len("MARK SEG "):]
            kv = _kv(body)
            segments.append(
                {
                    "档": int(kv.get("gear", -1)),
                    "段序": int(kv.get("seq", -1)),
                    "类型": kv.get("kind", ""),
                    "点位": kv.get("point", ""),
                    "值": kv.get("val", kv.get("poison", kv.get("cmd", ""))),
                    "节拍": int(kv.get("beat", "0")),
                }
            )

    halves: list[dict[str, Any]] = []
    for line in log.splitlines():
        if line.startswith("MARK HALF "):
            kv = _kv(line[len("MARK HALF "):])
            halves.append(
                {
                    "档": int(kv.get("gear", -1)),
                    "段序": int(kv.get("seq", -1)),
                    "点位": kv.get("point", ""),
                    "节拍": int(kv.get("beat", "0")),
                    "标志": kv.get("fl", "").upper(),
                    "事件脉冲": int(kv.get("hp_delta", "0")),
                    "忙": kv.get("busy", ""),
                    "串出": kv.get("miso", ""),
                    "数据": kv.get("data", "").upper(),
                }
            )

    aligns: list[dict[str, Any]] = []
    for line in log.splitlines():
        if line.startswith("MARK ALIGN "):
            kv = _kv(line[len("MARK ALIGN "):])
            aligns.append(
                {
                    "档": int(kv.get("gear", -1)),
                    "页面标志": kv.get("page", "").upper(),
                    "接口读回": kv.get("spi", "").upper(),
                    "结果": kv.get("result", ""),
                    "节拍": int(kv.get("beat", "0")),
                }
            )

    keeps: list[dict[str, Any]] = []
    for line in log.splitlines():
        if line.startswith("MARK KEEP "):
            kv = _kv(line[len("MARK KEEP "):])
            keeps.append(
                {
                    "档": int(kv.get("gear", -1)),
                    "切后档": kv.get("after_gear", ""),
                    "标志": kv.get("fl", "").upper(),
                    "数据": kv.get("data", "").upper(),
                    "结果": kv.get("result", ""),
                    "节拍": int(kv.get("beat", "0")),
                }
            )

    collisions: list[dict[str, Any]] = []
    for line in log.splitlines():
        if line.startswith("MARK COLLISION ") and "result=" in line:
            kv = _kv(line[len("MARK COLLISION "):])
            collisions.append(
                {
                    "档": int(kv.get("gear", -1)),
                    "值": kv.get("val", "").upper(),
                    "事件增量": int(kv.get("hp_delta", "0")),
                    "标志后": kv.get("fl_after", "").upper(),
                    "数据": kv.get("data", "").upper(),
                    "结果": kv.get("result", ""),
                    "节拍": int(kv.get("beat", "0")),
                }
            )

    summary_m = _SUMMARY_PAT.search(log)
    summary = None
    if summary_m:
        summary = {
            "测试台失败": int(summary_m.group(1)),
            "半截脉冲": [int(summary_m.group(2)), int(summary_m.group(3)),
                       int(summary_m.group(4)), int(summary_m.group(5))],
            "末态标志": summary_m.group(6).upper(),
            "末态数据": summary_m.group(7).upper(),
        }

    # ---- 同拍一致性：每个 HALF 标记都要在 ROW 节拍窗内找到同档、片选释放、
    #      标志 bit0 置位、忙灯灭的线态节拍，且标记自带标志与 ROW 一致。 ----
    consistency_evidence: list[dict[str, Any]] = []
    consistency_ok = bool(halves)
    for h in halves:
        window = [
            r for r in rows
            if r["时序档"] == h["档"]
            and h["节拍"] - 16 <= r["节拍"] <= h["节拍"] + 4
            and r["片选"] == "释放"
            and (int(r["标志"], 16) & 0x01) != 0
            and r["忙"] == "否"
        ]
        row_match = bool(window)
        flag_align = any(r["标志"] == h["标志"] for r in window) if h["标志"] else True
        event_ok = h["事件脉冲"] == 1 and (int(h["标志"], 16) & 0x01) != 0
        ok = row_match and flag_align and event_ok
        consistency_ok = consistency_ok and ok
        consistency_evidence.append(
            {
                "档": h["档"], "段序": h["段序"], "节拍": h["节拍"],
                "ROW同拍证据": row_match, "标志一致": flag_align,
                "事件脉冲": h["事件脉冲"], "结论": "一致" if ok else "打架",
            }
        )

    g0 = [(s["段序"], s["类型"]) for s in segments if s["档"] == 0]
    rhythm_expect = [(1, "FULL"), (2, "HALF"), (3, "FULL"), (4, "HALF"), (5, "FULL")]
    rhythm_ok = g0 == rhythm_expect

    half_gears = sorted({h["档"] for h in halves})
    dual_ok = 0 in half_gears and 1 in half_gears and all(
        h["事件脉冲"] == 1 and (int(h["标志"], 16) & 0x01) != 0 for h in halves
    )

    align_ok = len(aligns) >= 2 and all(
        a["结果"] == "PASS" and a["页面标志"] == a["接口读回"] for a in aligns
    )
    keep_ok = any(k["结果"] == "PASS" for k in keeps)
    collision_ok = bool(collisions) and all(c["结果"] == "PASS" for c in collisions)

    negative_items = [
        "G0-S1-complete-no-half",
        "G1-S1-complete-no-half",
        "G2-spot-clean-complete",
        "NEG-G0-S2-partial-byte-no-write",
        "NEG-G1-S2-partial-byte-no-write",
        "NEG-COLLISION-complete-no-half-event",
        "COLLISION-final-byte-committed",
    ]
    negative_ok = all(check_map.get(it) == "PASS" for it in negative_items)

    close_items = [
        "G0-S2-half-flag-and-event",
        "B12-G0-S2-busy-close",
        "G0-S2-miso-quiet",
        "G0-S4-half-flag-and-event",
        "B12-G0-S4-closeout",
        "B05-G1-half-flag-set",
        "B12-G1-S2-busy-miso-close",
        "COLLISION-closeout",
        "FINAL-busy-off",
    ]
    close_ok = all(check_map.get(it) == "PASS" for it in close_items)

    sticky_items = [
        "G0-S3-sticky-half-still-there",
        "B02-G0-S3-write-read-after-half",
        "G0-S5-half-remains-sticky",
        "G1-S3-sticky-half",
        "B16-G0-trace-survives-gear2",
        "B16-G0-half-event-count-unchanged",
        "ALIGN-G0-flag-page-vs-spi",
        "ALIGN-G1-flag-page-vs-spi",
    ]
    sticky_ok = all(check_map.get(it) == "PASS" for it in sticky_items)

    gates = {
        "节奏交错": {
            "通过": rhythm_ok and not fail_items,
            "实际": "、".join(f"G0/S{s}:{k}" for s, k in g0) or "无段",
            "上限": 1,
            "说明": "零档按 完整-半截-完整-半截-完整 交错且每段核对标志",
        },
        "双档半截": {
            "通过": dual_ok,
            "实际": "出现半截的档：" + ("、".join(f"零档M{g:02d}" if g == 0 else f"一档M{g:02d}" for g in half_gears) or "无"),
            "上限": 2,
            "说明": "零档与一档都必须出现可核半截，且事件脉冲与标志同拍",
        },
        "负例干净": {
            "通过": negative_ok and collision_ok,
            "实际": f"负例核对 {sum(1 for i in negative_items if check_map.get(i) == 'PASS')}/{len(negative_items)}，碰撞 {'过' if collision_ok else '未过'}",
            "上限": 1,
            "说明": "完整交易不得点亮半截；半截字节不得改写数据格；同拍碰撞按完整收口",
        },
        "标志对齐": {
            "通过": align_ok,
            "实际": f"对齐轮次 {sum(1 for a in aligns if a['结果'] == 'PASS')}/{len(aligns)}",
            "上限": 2,
            "说明": "标志位页面读数(reg_flags)与 SPI 接口读回(addr5)同一轮一致",
        },
        "跨档留痕": {
            "通过": keep_ok and sticky_ok,
            "实际": "切二档抽测后零档 fl=%s data=%s" % (
                keeps[-1]["标志"] if keeps else "-", keeps[-1]["数据"] if keeps else "-"),
            "上限": 1,
            "说明": "邻试炼写数据成功后未清半截仍可核；切二档不得抹掉零档痕迹",
        },
        "半截同拍一致性": {
            "通过": consistency_ok and close_ok and not fail_items,
            "实际": f"线态对拍 {sum(1 for e in consistency_evidence if e['结论'] == '一致')}/{len(consistency_evidence)}；CHK 失败 {len(fail_items)}",
            "上限": 0,
            "说明": "片选沿、标志、节拍半截段、摘要须同拍一致；打架则整门红",
        },
    }
    overall = all(g["通过"] for g in gates.values())

    return {
        "通过": overall,
        "门槛": gates,
        "核对项": checks,
        "失败项": fail_items,
        "段": segments,
        "半截": halves,
        "对齐": aligns,
        "留存": keeps,
        "碰撞": collisions,
        "一致性证据": consistency_evidence,
        "摘要": summary,
        "节奏文本": "完整、半截、完整、半截、完整（零档）",
    }


class SpiWorkspace:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.rtl = self.root / "rtl"
        self.tb = self.root / "tb"
        self.synth_dir = self.root / "synth"
        self.stats = RunStats()
        self._last_sim: dict[str, Any] | None = None
        self._last_synth: dict[str, Any] | None = None
        self._iverilog = shutil.which("iverilog")
        self._vvp = shutil.which("vvp")
        self._yosys = shutil.which("yosys")

    def catalog_view(self) -> dict[str, Any]:
        return {
            "实例": INSTANCES,
            "寄存器": REGISTERS,
            "说明": "四套时序档与八格寄存器册可供试炼。",
        }

    def tool_status(self) -> dict[str, Any]:
        return {
            "仿真器": bool(self._iverilog and self._vvp),
            "综合器": bool(self._yosys),
            "说明": "缺工具时门闩记为未过，须在容器内安装工具链。",
        }

    def _parse_rows(self, log: str) -> list[dict[str, Any]]:
        rows = []
        for m in _ROW_PAT.finditer(log):
            rows.append(
                {
                    "节拍": int(m.group(1)),
                    "时序档": int(m.group(2)),
                    "片选": "释放" if m.group(3) == "1" else "选中",
                    "时钟": m.group(4),
                    "串入": m.group(5),
                    "串出": m.group(6),
                    "忙": "是" if m.group(7) == "1" else "否",
                    "身份": m.group(8).upper(),
                    "状态": m.group(9).upper(),
                    "控制": m.group(10).upper(),
                    "数据": m.group(11).upper(),
                    "计数": m.group(12).upper(),
                    "标志": m.group(13).upper(),
                    "影子": m.group(14).upper(),
                    "版本": m.group(15).upper(),
                }
            )
        return rows

    def run_sim(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not (self._iverilog and self._vvp):
            self.stats.process_faults += 1
            self.stats.sim_count += 1
            ms = (time.perf_counter() - t0) * 1000
            self.stats.last_sim_ms = ms
            out = {
                "通过": False,
                "失败条数": 1,
                "耗时毫秒": round(ms, 2),
                "节拍": [],
                "场景": parse_scenario("", []),
                "日志摘要": "未找到仿真器，无法跑波形对拍",
                "末态数据": None,
                "末态身份": None,
                "末态标志": None,
                "末态忙": None,
            }
            self._last_sim = out
            self.stats.history.append({"时间": time.strftime("%Y-%m-%d %H:%M:%S"), "动作": "仿真", "结果": "未过"})
            return out

        with tempfile.TemporaryDirectory(prefix="spislave-sim-") as td:
            out_vvp = Path(td) / "tb.vvp"
            cmd_c = [
                self._iverilog,
                "-g2012",
                "-o",
                str(out_vvp),
                str(self.rtl / "spi_slave.v"),
                str(self.rtl / "spi_slave_top.v"),
                str(self.tb / "tb_spi_slave.v"),
            ]
            try:
                c = subprocess.run(cmd_c, capture_output=True, text=True, timeout=120)
                if c.returncode != 0:
                    raise RuntimeError((c.stdout or "") + (c.stderr or ""))
                r = subprocess.run([self._vvp, str(out_vvp)], capture_output=True, text=True, timeout=120)
                log = (r.stdout or "") + (r.stderr or "")
            except Exception as ex:  # noqa: BLE001
                self.stats.process_faults += 1
                ms = (time.perf_counter() - t0) * 1000
                self.stats.last_sim_ms = ms
                self.stats.sim_count += 1
                out = {
                    "通过": False,
                    "失败条数": 1,
                    "耗时毫秒": round(ms, 2),
                    "节拍": [],
                    "场景": parse_scenario("", []),
                    "日志摘要": f"仿真异常: {ex}",
                    "末态数据": None,
                    "末态身份": None,
                    "末态标志": None,
                    "末态忙": None,
                }
                self._last_sim = out
                return out

        rows = self._parse_rows(log)
        scene = parse_scenario(log, rows)
        fail_n = 0
        mfail = re.search(r"FAIL\s+count=(\d+)", log)
        if mfail:
            fail_n = int(mfail.group(1))
        elif "PASS all" not in log:
            fail_n = max(1, len(re.findall(r"^FAIL", log, re.M)))
        # MARK 核对失败也计入失败条数，防止只改文案式的假绿。
        mark_fail = len(scene["失败项"])
        fail_n = max(fail_n, mark_fail)
        last = rows[-1] if rows else None
        ms = (time.perf_counter() - t0) * 1000
        self.stats.last_sim_ms = ms
        self.stats.sim_count += 1
        out = {
            "通过": fail_n == 0 and bool(rows) and scene["通过"],
            "失败条数": fail_n,
            "耗时毫秒": round(ms, 2),
            "节拍": rows,
            "场景": scene,
            "日志摘要": "仿真通过" if fail_n == 0 else f"仿真未过，失败 {fail_n} 条（含 MARK 核对 {mark_fail} 项）",
            "末态数据": last["数据"] if last else None,
            "末态身份": last["身份"] if last else None,
            "末态标志": last["标志"] if last else None,
            "末态忙": last["忙"] if last else None,
            "末态控制": last["控制"] if last else None,
            "末态计数": last["计数"] if last else None,
            "末态影子": last["影子"] if last else None,
            "末态版本": last["版本"] if last else None,
        }
        self._last_sim = out
        self.stats.history.append(
            {
                "时间": time.strftime("%Y-%m-%d %H:%M:%S"),
                "动作": "仿真",
                "耗时毫秒": round(ms, 2),
                "结果": "通过" if out["通过"] else "未过",
            }
        )
        return out

    def run_synth(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        if not self._yosys:
            self.stats.process_faults += 1
            self.stats.synth_count += 1
            ms = (time.perf_counter() - t0) * 1000
            self.stats.last_synth_ms = ms
            out = {
                "通过": False,
                "锁存告警": 1,
                "耗时毫秒": round(ms, 2),
                "说明": "未找到综合器，无法检查锁存",
            }
            self._last_synth = out
            return out

        script = f"""
read_verilog {self.rtl / 'spi_slave.v'} {self.rtl / 'spi_slave_top.v'}
hierarchy -check -top spi_slave_top
proc; opt
synth -top spi_slave_top
stat
"""
        try:
            r = subprocess.run(
                [self._yosys, "-Q", "-p", script],
                capture_output=True,
                text=True,
                timeout=180,
                cwd=str(self.root),
            )
            log = (r.stdout or "") + (r.stderr or "")
        except Exception as ex:  # noqa: BLE001
            self.stats.process_faults += 1
            ms = (time.perf_counter() - t0) * 1000
            self.stats.last_synth_ms = ms
            self.stats.synth_count += 1
            out = {"通过": False, "锁存告警": 1, "耗时毫秒": round(ms, 2), "说明": f"综合异常: {ex}"}
            self._last_synth = out
            return out

        latch_hits = len(re.findall(r"inferred latch", log, re.I))
        latch_hits += len(re.findall(r"\$_DLATCH", log))
        abc_fail = "ABC: ERROR" in log or "ABC: execution" in log
        ms = (time.perf_counter() - t0) * 1000
        self.stats.last_synth_ms = ms
        self.stats.synth_count += 1
        ok = r.returncode == 0 and latch_hits == 0 and not abc_fail
        out = {
            "通过": ok,
            "锁存告警": latch_hits,
            "耗时毫秒": round(ms, 2),
            "说明": "综合无锁存告警" if ok else f"综合未过或出现锁存/ABC 告警 {latch_hits}",
        }
        self._last_synth = out
        self.stats.history.append(
            {
                "时间": time.strftime("%Y-%m-%d %H:%M:%S"),
                "动作": "综合",
                "耗时毫秒": round(ms, 2),
                "结果": "通过" if ok else "未过",
            }
        )
        return out

    def line_view(self) -> dict[str, Any]:
        sim = self._last_sim or self.run_sim()
        last_rows = sim.get("节拍") or []
        last = last_rows[-1] if last_rows else {}
        scene = sim.get("场景") or {}
        halves = scene.get("半截") or []
        last_half = halves[-1] if halves else None
        return {
            "片选": last.get("片选"),
            "时钟": last.get("时钟"),
            "串入": last.get("串入"),
            "串出": last.get("串出"),
            "忙": sim.get("末态忙") or last.get("忙"),
            "说明": "取最近一次仿真末态线电平；未跑过则先自动仿真。半截后忙灯灭、串出安静。",
            "仿真通过": sim.get("通过"),
            "最近半截": last_half,
            "半截一致性": (scene.get("门槛") or {}).get("半截同拍一致性", {}).get("通过"),
        }

    def regs_view(self) -> dict[str, Any]:
        sim = self._last_sim or self.run_sim()
        last_rows = sim.get("节拍") or []
        last = last_rows[-1] if last_rows else {}
        scene = sim.get("场景") or {}
        aligns = scene.get("对齐") or []
        return {
            "身份": sim.get("末态身份"),
            "状态": last.get("状态"),
            "数据": sim.get("末态数据"),
            "控制": sim.get("末态控制"),
            "计数": sim.get("末态计数"),
            "标志": sim.get("末态标志"),
            "影子": sim.get("末态影子"),
            "版本": sim.get("末态版本"),
            "册": REGISTERS,
            "仿真通过": sim.get("通过"),
            "标志接口对齐": aligns,
            "说明": "取最近一次仿真末态寄存器；标志页读数与 SPI 接口读回同轮对齐见“标志接口对齐”。",
        }

    def wave_view(self) -> dict[str, Any]:
        sim = self._last_sim or self.run_sim()
        return {"节拍": sim.get("节拍") or [], "摘要": sim.get("日志摘要"), "通过": sim.get("通过")}

    def scenario_view(self) -> dict[str, Any]:
        sim = self._last_sim or self.run_sim()
        scene = sim.get("场景") or parse_scenario("", [])
        return {"场景": scene, "仿真通过": sim.get("通过"), "日志摘要": sim.get("日志摘要")}

    @staticmethod
    def _item_ok(scene: dict[str, Any], *items: str) -> bool:
        cm = {c["项目"]: c["结果"] for c in (scene.get("核对项") or [])}
        return all(cm.get(it) == "PASS" for it in items)

    def run_drill(self, code: str, sim: dict[str, Any] | None = None) -> dict[str, Any]:
        meta = next((d for d in DRILLS if d["编号"] == code), None)
        if not meta:
            raise ValueError(f"未知试炼 {code}")
        if sim is None:
            sim = self.run_sim()
        self.stats.drill_count += 1
        rows = sim.get("节拍") or []
        scene = sim.get("场景") or {}
        ok = False
        detail = ""
        if code == "B08":
            ok = bool(sim.get("通过"))
            detail = sim.get("日志摘要") or ""
        elif code == "B01":
            ok = any(r["身份"] == "A5" for r in rows)
            detail = "身份可见" if ok else "未见身份"
        elif code == "B02":
            row_hit = any(r["数据"] in ("5C", "A0", "22", "33", "44", "55", "66", "B5") for r in rows)
            scene_hit = self._item_ok(scene, "B02-G0-S3-write-read-after-half", "G0-S5-final-full-write-read")
            ok = row_hit and scene_hit
            detail = "半截后立刻完整写读 22 与节奏末笔 33 均可见" if ok else "未见写数据读回或半截后完整写"
        elif code == "B03":
            ok = any(r["数据"] == r["影子"] and r["数据"] not in ("00", None) for r in rows)
            detail = "影子跟随可见" if ok else "未见影子跟随"
        elif code == "B04":
            ok = any((int(r["标志"], 16) & 0x02) != 0 for r in rows if r.get("标志"))
            detail = "禁写标志可见" if ok else "未见禁写标志"
        elif code == "B05":
            # 必须零档与一档都有可核半截，且事件脉冲/标志/ROW 同拍一致。
            gate = (scene.get("门槛") or {}).get("双档半截", {})
            ok = bool(gate.get("通过")) and self._item_ok(
                scene, "G0-S2-half-flag-and-event", "G0-S4-half-flag-and-event", "B05-G1-half-flag-set")
            detail = gate.get("实际", "双档半截未见") if ok else "零档/一档半截证据不全或不同拍"
        elif code == "B06":
            ok = any(r["数据"] == "00" and r["身份"] == "A5" for r in rows)
            detail = "复位清零可见" if ok else "未见复位清零"
        elif code == "B07":
            ok = any(r["控制"] in ("11", "22") for r in rows)
            detail = "控制写通可见" if ok else "未见控制写通"
        elif code == "B09":
            ok = any(int(r["计数"], 16) > 0 for r in rows if r.get("计数"))
            detail = "计数前进可见" if ok else "计数未前进"
        elif code == "B10":
            ok = any(r["版本"] == "31" for r in rows)
            detail = "版本可见" if ok else "未见版本"
        elif code == "B11":
            ok = any(r["控制"] == "22" for r in rows) and any(r["数据"] == "33" for r in rows)
            detail = "连续两笔可见" if ok else "未见连续两笔"
        elif code == "B12":
            gate = (scene.get("门槛") or {}).get("半截同拍一致性", {})
            ok = self._item_ok(
                scene, "B12-G0-S2-busy-close", "G0-S2-miso-quiet",
                "B12-G0-S4-closeout", "B12-G1-S2-busy-miso-close", "FINAL-busy-off")
            detail = "四次半截/碰撞后忙灯灭、串出安静均有 MARK 与 ROW 证据" if ok else "忙灯/串出收口证据缺失"
        elif code == "B13":
            gate = (scene.get("门槛") or {}).get("节奏交错", {})
            ok = bool(gate.get("通过"))
            detail = gate.get("实际", "")
        elif code == "B14":
            gate = (scene.get("门槛") or {}).get("双档半截", {})
            ok = bool(gate.get("通过"))
            detail = gate.get("实际", "")
        elif code == "B15":
            gate = (scene.get("门槛") or {}).get("负例干净", {})
            ok = bool(gate.get("通过"))
            detail = gate.get("实际", "")
        elif code == "B16":
            gate = (scene.get("门槛") or {}).get("跨档留痕", {})
            ok = bool(gate.get("通过"))
            detail = gate.get("实际", "")
        elif code == "B17":
            gate = (scene.get("门槛") or {}).get("标志对齐", {})
            ok = bool(gate.get("通过"))
            detail = gate.get("实际", "")
        else:
            ok = bool(sim.get("通过"))
            detail = "整包仿真口径"
        passed = bool(ok) and int(sim.get("失败条数") or 0) == 0
        return {
            "编号": code,
            "标题": meta["标题"],
            "核对通过": passed,
            "说明": detail,
            "耗时毫秒": sim.get("耗时毫秒"),
            "进程异常": 0,
            "证据": {
                "场景通过": bool(scene.get("通过")),
                "失败项": scene.get("失败项") or [],
            },
        }

    def run_all_drills(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        # 全部试炼共用同一轮仿真，保证“同轮可核”；试炼次数按单条记录累加。
        sim = self.run_sim()
        rows = [self.run_drill(d["编号"], sim=sim) for d in DRILLS]
        ms = (time.perf_counter() - t0) * 1000
        fails = sum(1 for r in rows if not r["核对通过"])
        return {
            "明细": rows,
            "未过条数": fails,
            "耗时毫秒": round(ms, 2),
            "进程异常合计": self.stats.process_faults,
            "整批通过": fails == 0 and bool(sim.get("通过")),
            "场景": sim.get("场景"),
        }
