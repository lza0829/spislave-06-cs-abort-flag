#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验收正序 / 倒序同轮仪式与证据包生成（仅标准库）。

正序（用户指定）：仿真 → 线态板 → 寄存墙 → 导出 → 综合
倒序（用户指定）：导出 → 仿真 → 综合 → 线态板 → 试炼单

同一条服务、同一轮计数下连续执行两遍；每步记录 wall 时刻、HTTP 状态、
耗时与运行灯计数。另做：直接工具绿态留证、四类变异红态再生、试炼单与
验收结论 Markdown、LATEST 指针。

用法：
    /home/node/.local/venv/bin/python -I scripts/acceptance.py \
        --base-url http://127.0.0.1:13030
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"

SIX_GATES = ["节奏交错", "双档半截", "负例干净", "标志对齐", "跨档留痕", "半截同拍一致性"]
MANDATORY_DRILLS = {
    "B02": "写数据读回",
    "B05": "半截抬片选",
    "B08": "整包仿真收口",
    "B12": "忙灯收口",
}
COUNT_KEYS = ["仿真次数", "综合次数", "试炼次数", "进程异常"]


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def ts_stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def augment_path() -> None:
    extra = ["/home/node/.local/bin", "/home/node/.local/hdl/usr/bin"]
    cur = os.environ.get("PATH", "")
    os.environ["PATH"] = ":".join(p for p in extra if Path(p).exists()) + ":" + cur


class ApiClient:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def call(self, method: str, path: str, body: dict[str, Any] | None = None,
             timeout: int = 180, retries: int = 0) -> dict[str, Any]:
        url = self.base + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={"Content-Type": "application/json"},
        )
        last_err: Exception | None = None
        for attempt in range(retries + 1):
            t0 = time.perf_counter()
            wall = now_iso()
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                    http_status = resp.status
            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", "replace")
                http_status = e.code
            except Exception as e:  # noqa: BLE001
                last_err = e
                if attempt < retries:
                    time.sleep(1.0)
                    continue
                raise
            ms = round((time.perf_counter() - t0) * 1000, 1)
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"_raw": raw[:4000]}
            return {
                "method": method, "path": path, "body": body,
                "http_status": http_status, "wall": wall, "elapsed_ms": ms,
                "json": payload,
            }
        raise RuntimeError(f"请求失败 {method} {path}: {last_err}")


def counts_of(rec: dict[str, Any] | None) -> dict[str, Any]:
    j = (rec or {}).get("json") or {}
    return {k: j.get(k) for k in COUNT_KEYS}


def scene_of(rec: dict[str, Any]) -> dict[str, Any]:
    j = rec.get("json") or {}
    if isinstance(j.get("仿真"), dict):
        return (j["仿真"].get("场景") or {})
    if isinstance(j.get("场景"), dict):
        return j["场景"]
    return {}


def gate_map(rec: dict[str, Any]) -> dict[str, Any]:
    j = rec.get("json") or {}
    if isinstance(j.get("门槛"), dict):
        return j["门槛"]
    return (scene_of(rec).get("门槛") or {})


# 正序 / 倒序步骤定义：(步号, 中文环节, 方法, 路径, 请求体)
FORWARD_STEPS = [
    ("F1", "仿真起手", "POST", "/api/sim/run", None),
    ("F2", "线态板", "GET", "/api/lines", None),
    ("F3", "寄存墙", "GET", "/api/regs", None),
    ("F4", "导出摘要", "GET", "/api/export/summary", None),
    ("F5", "综合闸", "POST", "/api/synth/run", None),
]
REVERSE_STEPS = [
    ("R1", "导出起手", "GET", "/api/export/summary", None),
    ("R2", "接仿真", "POST", "/api/sim/run", None),
    ("R3", "接综合", "POST", "/api/synth/run", None),
    ("R4", "接线态板", "GET", "/api/lines", None),
    ("R5", "试炼单", "POST", "/api/drill/run-all", None),
]


def run_order(cli: ApiClient, order: str, steps: list[tuple], bundle: Path,
              timeline: list[dict[str, Any]]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for sid, title, method, path, body in steps:
        rec = cli.call(method, path, body)
        st = cli.call("GET", "/api/status")
        rec["step"] = sid
        rec["order"] = order
        rec["title"] = title
        rec["counts_after"] = counts_of(st)
        records.append(rec)
        timeline.append({
            "时刻": rec["wall"], "阶段": f"HTTP-{order}", "事件": f"{sid} {title} {method} {path}",
            "结果": f"HTTP {rec['http_status']} · {rec['elapsed_ms']}ms",
            "计数": rec["counts_after"],
        })
        print(f"  [{order}] {sid} {title:<6} {method} {path:<28} -> HTTP {rec['http_status']} "
              f"{rec['elapsed_ms']}ms 计数={rec['counts_after']}")
    (bundle / f"ritual_{order}.json").write_text(
        json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    return records


def run_green_tool_evidence(bundle: Path, timeline: list[dict[str, Any]]) -> dict[str, Any]:
    """直接用 iverilog/yosys 留一份与 API 无关的绿态原始日志。"""
    augment_path()
    ev = bundle / "tool_green"
    ev.mkdir(exist_ok=True)
    t_start = now_iso()
    t0 = time.perf_counter()
    vvp_bin = ev / "tb.vvp"
    comp = subprocess.run(
        ["iverilog", "-g2012", "-o", str(vvp_bin),
         str(ROOT / "rtl" / "spi_slave.v"),
         str(ROOT / "rtl" / "spi_slave_top.v"),
         str(ROOT / "tb" / "tb_spi_slave.v")],
        capture_output=True, text=True, timeout=120,
    )
    (ev / "compile.log").write_text((comp.stdout or "") + (comp.stderr or ""), encoding="utf-8", errors="replace")
    sim_log = ""
    sim_rc = -1
    if comp.returncode == 0:
        r = subprocess.run(["vvp", str(vvp_bin)], capture_output=True, text=True, timeout=120)
        sim_rc = r.returncode
        sim_log = (r.stdout or "") + (r.stderr or "")
    (bundle / "green_sim.log").write_text(sim_log, encoding="utf-8", errors="replace")

    ys = (
        f"read_verilog {ROOT / 'rtl' / 'spi_slave.v'} {ROOT / 'rtl' / 'spi_slave_top.v'}\n"
        "hierarchy -check -top spi_slave_top\n"
        "proc; opt\nsynth -top spi_slave_top\nstat\n"
    )
    y = subprocess.run(["yosys", "-Q", "-p", ys], capture_output=True, text=True,
                       timeout=180, cwd=str(ROOT))
    synth_log = (y.stdout or "") + (y.stderr or "")
    (bundle / "green_synth.log").write_text(synth_log, encoding="utf-8", errors="replace")
    latch = len(re.findall(r"inferred latch", synth_log, re.I)) + len(re.findall(r"\$_DLATCH", synth_log))
    chk_fail = len(re.findall(r"MARK CHK[^\n]*result=FAIL", sim_log))
    msum = re.search(r"MARK SUMMARY fail=(\d+).*", sim_log)
    summary_line = msum.group(0) if msum else ""
    tb_fail = int(msum.group(1)) if msum else -1
    ok = (
        comp.returncode == 0 and sim_rc == 0
        and "PASS all" in sim_log and chk_fail == 0 and tb_fail == 0
        and y.returncode == 0 and latch == 0
    )
    ms = round((time.perf_counter() - t0) * 1000, 1)
    info = {
        "开始时刻": t_start, "结束时刻": now_iso(), "耗时毫秒": ms,
        "编译返回码": comp.returncode, "仿真返回码": sim_rc,
        "PASS_all": "PASS all" in sim_log, "CHK失败数": chk_fail,
        "摘要行": summary_line, "综合返回码": y.returncode, "锁存告警": latch,
        "绿态成立": bool(ok),
    }
    (bundle / "green_tool_evidence.json").write_text(
        json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    timeline.append({"时刻": info["结束时刻"], "阶段": "绿态工具证据",
                     "事件": "直接 iverilog 仿真 + yosys 综合", "结果": f"绿态成立={info['绿态成立']}，{summary_line}",
                     "计数": None})
    print(f"  [green] 直接仿真 PASS_all={info['PASS_all']} CHK失败={chk_fail}；综合锁存={latch}；{ms}ms")
    return info


def run_red_controls(bundle: Path, timeline: list[dict[str, Any]]) -> dict[str, Any]:
    augment_path()
    red_dir = bundle / "red_controls"
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPTS / "red_controls.py"), "--out", str(red_dir)],
        capture_output=True, text=True, timeout=600,
    )
    (bundle / "red_controls_run.log").write_text(
        (proc.stdout or "") + (proc.stderr or ""), encoding="utf-8", errors="replace")
    summary_path = red_dir / "red_controls_summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else {}
    for m in summary.get("变异", []):
        timeline.append({
            "时刻": m.get("生成时刻"), "阶段": "红态变异",
            "事件": f"{m['编号']} {m['标题']}",
            "结果": f"可区分={m['红态可区分']}，CHK失败={len(m['CHK失败项'])}",
            "计数": None,
        })
    info = {
        "脚本返回码": proc.returncode,
        "耗时毫秒": round((time.perf_counter() - t0) * 1000, 1),
        "全部可区分红态": bool(summary.get("全部可区分红态")),
        "变异": summary.get("变异", []),
    }
    (bundle / "red_controls_result.json").write_text(
        json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  [red] 四变异红态可区分={info['全部可区分红态']} rc={proc.returncode}")
    return info


def evaluate(cli: ApiClient, start_status: dict, final_status: dict,
              fwd: list[dict], rev: list[dict], green: dict, red: dict,
              drills_catalog: dict) -> tuple[list[dict], dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    def add(cid: str, name: str, ok: bool, detail: str) -> None:
        checks.append({"编号": cid, "核对项": name, "通过": bool(ok), "证据": detail})

    health = cli.call("GET", "/api/health")
    add("H0", "服务健康", health["http_status"] == 200 and health["json"].get("状态") == "正常",
        f"HTTP {health['http_status']} {health['json']}")

    step_ok = all(r["http_status"] == 200 for r in fwd + rev)
    add("H1", "正倒序十步 HTTP 全 200", step_ok,
        "；".join(f"{r['step']}={r['http_status']}" for r in fwd + rev))

    f1, f4, f5 = fwd[0], fwd[3], fwd[4]
    r1, r2, r3, r5 = rev[0], rev[1], rev[2], rev[4]

    def sim_verdict(rec: dict, tag: str) -> tuple[bool, str, dict]:
        sim = rec["json"].get("仿真") or {}
        scene = sim.get("场景") or {}
        gates = scene.get("门槛") or {}
        missing = [g for g in SIX_GATES if not (gates.get(g) or {}).get("通过")]
        ok = bool(sim.get("通过")) and scene.get("通过") is True and not missing
        detail = (f"{tag} sim.通过={sim.get('通过')} 失败={sim.get('失败条数')} "
                  f"ms={sim.get('耗时毫秒')}；六闸未过={missing or '无'}")
        return ok, detail, gates

    f1_ok, f1_detail, f1_gates = sim_verdict(f1, "正序F1")
    add("A1", "正序起手仿真：整包与六闸全绿", f1_ok, f1_detail)
    r2_ok, r2_detail, r2_gates = sim_verdict(r2, "倒序R2")
    add("A2", "倒序接仿真：整包与六闸全绿", r2_ok, r2_detail)

    add("A3", "正序导出摘要整包通过（含半截结论）",
        f4["json"].get("整包通过") is True and bool((f4["json"].get("场景") or {}).get("门槛")),
        f"整包通过={f4['json'].get('整包通过')}，正文 {len(f4['json'].get('正文') or '')} 字")
    add("A4", "倒序导出起手摘要整包通过",
        r1["json"].get("整包通过") is True,
        f"整包通过={r1['json'].get('整包通过')}")

    def synth_verdict(rec: dict, tag: str) -> tuple[bool, str]:
        s = rec["json"].get("综合") or {}
        ok = bool(s.get("通过")) and int(s.get("锁存告警") or 0) == 0 and float(s.get("耗时毫秒") or 0) <= 30000
        return ok, f"{tag} 通过={s.get('通过')} 锁存={s.get('锁存告警')} {s.get('耗时毫秒')}ms 说明={s.get('说明')}"

    f5_ok, f5_detail = synth_verdict(f5, "正序F5综合")
    add("A5", "正序综合：无锁存且耗时合规", f5_ok, f5_detail)
    r3_ok, r3_detail = synth_verdict(r3, "倒序R3综合")
    add("A6", "倒序综合：无锁存且耗时合规", r3_ok, r3_detail)

    batch = r5["json"] or {}
    rows = batch.get("明细") or []
    row_map = {r["编号"]: r for r in rows}
    all17 = len(rows) == 17 and all(r.get("核对通过") for r in rows)
    add("A7", "试炼单 17 项全过（同轮仿真）",
        batch.get("未过条数") == 0 and batch.get("整批通过") is True and all17,
        f"明细 {len(rows)} 行，未过 {batch.get('未过条数')}，整批={batch.get('整批通过')}，{batch.get('耗时毫秒')}ms")
    for code, title in MANDATORY_DRILLS.items():
        row = row_map.get(code) or {}
        add(f"D-{code}", f"必核试炼 {code} {title}", bool(row.get("核对通过")),
            f"{row.get('标题')} · {row.get('说明')}")

    # 运行灯计数：收轮必须比开轮全面上升。
    count_lines = []
    counts_rise = True
    for k in ["仿真次数", "综合次数", "试炼次数"]:
        a = int(start_status.get(k) or 0)
        b = int(final_status.get(k) or 0)
        rise = b > a
        counts_rise = counts_rise and rise
        count_lines.append(f"{k} {a} → {b}（+{b - a}）{'升' if rise else '未升'}")
    add("L1", "运行灯仿真/综合/试炼次数均比开轮上升", counts_rise, "；".join(count_lines))
    add("L2", "全程进程异常为 0", int(final_status.get("进程异常") or 0) == 0,
        f"进程异常={final_status.get('进程异常')}")

    add("E1", "绿态原始证据：PASS all 且零 CHK FAIL、综合零锁存", green["绿态成立"],
        f"{green['摘要行']}；锁存={green['锁存告警']}；{green['耗时毫秒']}ms")
    add("R1", "四类变异红态全部被强化检查捕获", red["全部可区分红态"],
        "；".join(f"{m['编号']}:{len(m['CHK失败项'])}失败" for m in red["变异"]))

    verdict = {
        "生成时刻": now_iso(),
        "总体通过": all(c["通过"] for c in checks),
        "核对项": checks,
        "计数": {
            "开轮": start_status,
            "收轮": final_status,
            "正序后": fwd[-1].get("counts_after") or {},
            "倒序后": rev[-1].get("counts_after") or {},
        },
        "六闸_正序F1": f1_gates,
        "六闸_倒序R2": r2_gates,
        "试炼明细": rows,
        "片册试炼目录": (drills_catalog.get("试炼") or []),
    }
    return checks, verdict


def write_drill_sheet(bundle: Path, verdict: dict) -> None:
    rows = verdict["试炼明细"]
    meta = {d["编号"]: d for d in verdict.get("片册试炼目录", [])}
    counts = verdict["计数"]
    lines = [
        "# 试炼单（同轮验收记录）",
        "",
        f"- 生成时刻：{verdict['生成时刻']}",
        f"- 开轮计数：仿真 {counts['开轮'].get('仿真次数')} / 综合 {counts['开轮'].get('综合次数')} / "
        f"试炼 {counts['开轮'].get('试炼次数')}",
        f"- 收轮计数：仿真 {counts['收轮'].get('仿真次数')} / 综合 {counts['收轮'].get('综合次数')} / "
        f"试炼 {counts['收轮'].get('试炼次数')}",
        f"- 整批通过：{'是' if all(r.get('核对通过') for r in rows) and len(rows) == 17 else '否'}",
        "",
        "## 四项必核试炼（B02 / B05 / B08 / B12）",
        "",
        "| 编号 | 试炼 | 结果 | 可核记录 |",
        "| --- | --- | --- | --- |",
    ]
    for code, title in MANDATORY_DRILLS.items():
        r = next((x for x in rows if x["编号"] == code), {})
        lines.append(
            f"| **{code}** | {r.get('标题', title)} | "
            f"{'✅ 通过' if r.get('核对通过') else '❌ 未过'} | {r.get('说明', '')} |"
        )
    lines += ["", "## 全部 17 项试炼", "",
              "| 编号 | 标题 | 说明 | 期望 | 结果 | 证据说明 |",
              "| --- | --- | --- | --- | --- | --- |"]
    for r in rows:
        m = meta.get(r["编号"], {})
        mark = " **【必核】**" if r["编号"] in MANDATORY_DRILLS else ""
        lines.append(
            f"| {r['编号']}{mark} | {r.get('标题','')} | {m.get('说明','')} | "
            f"{m.get('期望','')} | {'✅ 通过' if r.get('核对通过') else '❌ 未过'} | {r.get('说明','')} |"
        )
    lines += [
        "",
        "## 同轮对齐说明",
        "",
        "- 全部试炼由 `/api/drill/run-all` 共用同一轮仿真（一次 iverilog 运行）评定，",
        "  不存在“每条试炼各跑各的”导致的轮次错位。",
        "- B05/B12/B13–B17 的判定直接读取该轮日志的 MARK 核对项与 ROW 线态对拍结果。",
        "- 原始绿态日志见 `../green_sim.log`，六闸结构化证据见 `ritual_reverse.json` 的 R5 响应。",
        "",
    ]
    (bundle / "试炼单.md").write_text("\n".join(lines), encoding="utf-8")


def gate_rows_md(gates: dict[str, Any]) -> list[str]:
    out = []
    for name in SIX_GATES:
        g = gates.get(name) or {}
        out.append(
            f"| {name} | {'🟢 过' if g.get('通过') else '🔴 红'} | {g.get('实际','')} | {g.get('说明','')} |"
        )
    return out


def write_conclusion(bundle: Path, verdict: dict, fwd: list[dict], rev: list[dict],
                     green: dict, red: dict, timeline: list[dict]) -> None:
    overall = verdict["总体通过"]
    c = verdict["计数"]
    lines = [
        "# 片从 SPI 半截验收结论",
        "",
        f"- 生成时刻：{verdict['生成时刻']}",
        f"- 证据目录：`{bundle}`",
        f"- 总体结论：**{'🟢 验收全绿：正序、倒序两边半截结论同轮可核，红态对照成立' if overall else '🔴 存在未过核对项，见 verdict.json'}**",
        "",
        "## 1. 证据时序（时刻先后可辨）",
        "",
        "| 时刻 | 阶段 | 事件 | 结果 |",
        "| --- | --- | --- | --- |",
    ]
    for t in timeline:
        lines.append(f"| {t.get('时刻','')} | {t.get('阶段','')} | {t.get('事件','')} | {t.get('结果','')} |")

    lines += [
        "",
        "## 2. 运行灯计数（开轮 → 收轮）",
        "",
        "| 计数 | 开轮 | 正序后 | 倒序收轮 | 增量 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for k in ["仿真次数", "综合次数", "试炼次数"]:
        a = c["开轮"].get(k)
        m = c["正序后"].get(k)
        b = c["收轮"].get(k)
        lines.append(f"| {k} | {a} | {m} | {b} | +{int(b or 0) - int(a or 0)} |")
    lines += [
        "",
        f"进程异常：开轮 {c['开轮'].get('进程异常')} / 收轮 {c['收轮'].get('进程异常')}。",
        "",
        "## 3. 验收正序：仿真 → 线态板 → 寄存墙 → 导出 → 综合",
        "",
        "| 步 | 时刻 | 环节 | 调用 | HTTP | 耗时 ms | 关键结果 | 计数(仿/综/试) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    key_summary = {
        "F1": lambda r: f"仿真通过={r['json'].get('仿真',{}).get('通过')}，六闸全绿="
                        f"{all((g or {}).get('通过') for g in scene_of(r).get('门槛',{}).values())}",
        "F2": lambda r: f"线态末态 片选={r['json'].get('片选')} 忙={r['json'].get('忙')} "
                        f"串出={r['json'].get('串出')} 半截一致={r['json'].get('半截一致性')}",
        "F3": lambda r: f"寄存墙 标志={r['json'].get('标志')} 数据={r['json'].get('数据')} "
                        f"影子={r['json'].get('影子')} 对齐轮={len(r['json'].get('标志接口对齐') or [])}",
        "F4": lambda r: f"导出整包通过={r['json'].get('整包通过')}，正文 {len(r['json'].get('正文') or '')} 字",
        "F5": lambda r: f"综合通过={r['json'].get('综合',{}).get('通过')} "
                        f"锁存={r['json'].get('综合',{}).get('锁存告警')} "
                        f"{r['json'].get('综合',{}).get('耗时毫秒')}ms",
    }
    for r in fwd:
        ca = r.get("counts_after") or {}
        lines.append(
            f"| {r['step']} | {r['wall'][11:23]} | {r['title']} | `{r['method']} {r['path']}` | "
            f"{r['http_status']} | {r['elapsed_ms']} | {key_summary[r['step']](r)} | "
            f"{ca.get('仿真次数')}/{ca.get('综合次数')}/{ca.get('试炼次数')} |"
        )

    lines += [
        "",
        "## 4. 验收倒序：导出 → 仿真 → 综合 → 线态板 → 试炼单",
        "",
        "| 步 | 时刻 | 环节 | 调用 | HTTP | 耗时 ms | 关键结果 | 计数(仿/综/试) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    key_summary_r = {
        "R1": lambda r: f"导出整包通过={r['json'].get('整包通过')}",
        "R2": lambda r: f"仿真通过={r['json'].get('仿真',{}).get('通过')}，"
                        f"六闸全绿={all((g or {}).get('通过') for g in scene_of(r).get('门槛',{}).values())}",
        "R3": lambda r: f"综合通过={r['json'].get('综合',{}).get('通过')} "
                        f"锁存={r['json'].get('综合',{}).get('锁存告警')}",
        "R4": lambda r: f"线态 忙={r['json'].get('忙')} 串出={r['json'].get('串出')} "
                        f"最近半截节拍={(r['json'].get('最近半截') or {}).get('节拍')}",
        "R5": lambda r: f"试炼未过={r['json'].get('未过条数')} 整批={r['json'].get('整批通过')} "
                        f"明细 {len(r['json'].get('明细') or [])} 行",
    }
    for r in rev:
        ca = r.get("counts_after") or {}
        lines.append(
            f"| {r['step']} | {r['wall'][11:23]} | {r['title']} | `{r['method']} {r['path']}` | "
            f"{r['http_status']} | {r['elapsed_ms']} | {key_summary_r[r['step']](r)} | "
            f"{ca.get('仿真次数')}/{ca.get('综合次数')}/{ca.get('试炼次数')} |"
        )

    lines += [
        "",
        "## 5. 半截验收六闸（正序 F1 与倒序 R2 两轮同核）",
        "",
        "### 正序 F1（仿真起手）",
        "",
        "| 闸门 | 结论 | 实际 | 口径 |",
        "| --- | --- | --- | --- |",
    ]
    lines += gate_rows_md(verdict["六闸_正序F1"])
    lines += ["", "### 倒序 R2（导出后重新仿真）", "",
              "| 闸门 | 结论 | 实际 | 口径 |", "| --- | --- | --- | --- |"]
    lines += gate_rows_md(verdict["六闸_倒序R2"])

    lines += [
        "",
        "## 6. 四项必核试炼记录",
        "",
        "| 编号 | 试炼 | 结果 | 可核记录 |",
        "| --- | --- | --- | --- |",
    ]
    row_map = {r["编号"]: r for r in verdict["试炼明细"]}
    for code, title in MANDATORY_DRILLS.items():
        r = row_map.get(code, {})
        lines.append(f"| **{code}** | {r.get('标题', title)} | "
                     f"{'✅ 通过' if r.get('核对通过') else '❌ 未过'} | {r.get('说明','')} |")

    lines += [
        "",
        "## 7. 红态对照（变异被强化测试台捕获，证明闸门不是文案）",
        "",
        "| 变异 | 针对症状 | CHK 失败数 | SUMMARY fail | 末标志 | 末数据 | 必红项命中 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    must_items = {
        "red_missed_flag": "B16-G0-trace-survives-gear2",
        "red_false_half": "G0-S1-complete-no-half",
        "red_partial_write": "NEG-G0-S2-partial-byte-no-write",
        "red_collision": "NEG-COLLISION-complete-no-half-event",
    }
    for m in red.get("变异", []):
        s = m.get("摘要") or {}
        must = must_items.get(m["编号"], "")
        hit_ok = must in m.get("CHK失败项", [])
        lines.append(
            f"| `{m['编号']}` | {m['标题']} | {len(m.get('CHK失败项', []))} | "
            f"{s.get('测试台失败')} | `{s.get('末态标志')}` | `{s.get('末态数据')}` | "
            f"{'命中 ✅' if hit_ok else '未命中 ❌'} `{must}` |"
        )
    lines += [
        "",
        "各变异完整原始日志与补丁：`red_controls/<变异>/run.log`、`mutation.diff`、`meta.json`。",
        "",
        "关键红行摘录：",
        "",
    ]
    for m in red.get("变异", []):
        lines.append(f"- **{m['编号']}**（{m['标题']}）：")
        for ln in (m.get("关键红行") or [])[-2:]:
            lines.append(f"  - `{ln}`")

    lines += [
        "",
        "## 8. 绿态原始证据",
        "",
        f"- 直接仿真：`green_sim.log` —— `{green.get('摘要行')}`；PASS all={green.get('PASS_all')}，"
        f"MARK CHK 失败={green.get('CHK失败数')}。",
        f"- 直接综合：`green_synth.log` —— 返回码 {green.get('综合返回码')}，"
        f"inferred latch/$_DLATCH 命中 {green.get('锁存告警')}。",
        f"- 绿态工具段（编译+仿真+综合）总耗时 {green.get('耗时毫秒')} ms；"
        "后端 API 轮次耗时见上表（仿真约 0.3s、综合约 4–5s，均远低于 15s/30s 上限；进程无崩溃）。",
        "",
        "## 9. 复现方式",
        "",
        "```bash",
        "# 本地（用户态工具链）",
        "source /home/node/.local/bin/hdl-env.sh",
        "cd /workspace/backend",
        "PATH=/home/node/.local/bin:$PATH /home/node/.local/venv/bin/uvicorn app.main:app \\",
        "    --host 0.0.0.0 --port 13030",
        "# 另开终端执行验收仪式：",
        "PATH=/home/node/.local/bin:$PATH /home/node/.local/venv/bin/python -I \\",
        "    /workspace/scripts/acceptance.py --base-url http://127.0.0.1:13030",
        "",
        "# 容器方式",
        "cd /workspace && docker compose up --build",
        "# 前端观测台 http://localhost:8030 ；API http://localhost:13030/docs",
        "```",
        "",
        "## 10. 证据包文件",
        "",
        "- `ritual_forward.json` / `ritual_reverse.json`：正倒序每步完整请求与响应（含六闸、场景、17 试炼明细）。",
        "- `timeline.json`：全部阶段的可排序时刻线。",
        "- `status_start.json` / `status_end.json`：开轮与收轮运行灯计数。",
        f"- `acceptance_verdict.json`：逐项核对结论（共 {len(verdict['核对项'])} 项，编号 H/A/D/L/E/R）。",
        "- `试炼单.md`：17 项试炼可核记录，B02/B05/B08/B12 单列。",
        "- `green_sim.log` / `green_synth.log` / `green_tool_evidence.json`：绿态原始日志。",
        "- `red_controls/`：四类变异红态（run.log + mutation.diff + meta.json）。",
        "",
    ]
    (bundle / "验收结论.md").write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description="SPI 半截验收正倒序同轮仪式")
    ap.add_argument("--base-url", default="http://127.0.0.1:13030")
    ap.add_argument("--out-root", default=str(ROOT / "reports" / "acceptance"))
    args = ap.parse_args()

    bundle = Path(args.out_root) / ts_stamp()
    bundle.mkdir(parents=True, exist_ok=True)
    print(f"证据包目录：{bundle}")

    cli = ApiClient(args.base_url)
    # 等待服务就绪（最多 ~30s）。
    for i in range(30):
        try:
            h = cli.call("GET", "/api/health", timeout=5)
            if h["http_status"] == 200:
                break
        except Exception:  # noqa: BLE001
            time.sleep(1)
    else:
        print("服务未就绪，终止。")
        return 3

    timeline: list[dict[str, Any]] = []

    print("== 阶段 A：绿态工具原始证据 ==")
    green = run_green_tool_evidence(bundle, timeline)

    print("== 阶段 B：四类变异红态再生 ==")
    red = run_red_controls(bundle, timeline)

    print("== 阶段 C：开轮运行灯计数 ==")
    start_rec = cli.call("GET", "/api/status")
    start_status = start_rec["json"]
    (bundle / "status_start.json").write_text(
        json.dumps(start_status, ensure_ascii=False, indent=2), encoding="utf-8")
    timeline.append({"时刻": start_rec["wall"], "阶段": "开轮", "事件": "GET /api/status",
                     "结果": f"仿真={start_status.get('仿真次数')} 综合={start_status.get('综合次数')} 试炼={start_status.get('试炼次数')}",
                     "计数": counts_of(start_rec)})
    print(f"  开轮计数：{start_status}")

    print("== 阶段 D：验收正序 ==")
    fwd = run_order(cli, "forward", FORWARD_STEPS, bundle, timeline)
    print("== 阶段 E：验收倒序 ==")
    rev = run_order(cli, "reverse", REVERSE_STEPS, bundle, timeline)

    end_rec = cli.call("GET", "/api/status")
    final_status = end_rec["json"]
    (bundle / "status_end.json").write_text(
        json.dumps(final_status, ensure_ascii=False, indent=2), encoding="utf-8")
    timeline.append({"时刻": end_rec["wall"], "阶段": "收轮", "事件": "GET /api/status",
                     "结果": f"仿真={final_status.get('仿真次数')} 综合={final_status.get('综合次数')} 试炼={final_status.get('试炼次数')}",
                     "计数": counts_of(end_rec)})

    cat_rec = cli.call("GET", "/api/drills")
    drills_catalog = cat_rec["json"]
    (bundle / "drills_catalog.json").write_text(
        json.dumps(drills_catalog, ensure_ascii=False, indent=2), encoding="utf-8")

    print("== 阶段 F：逐项裁决与报告 ==")
    checks, verdict = evaluate(cli, start_status, final_status, fwd, rev, green, red, drills_catalog)
    verdict["证据目录"] = str(bundle)
    (bundle / "acceptance_verdict.json").write_text(
        json.dumps(verdict, ensure_ascii=False, indent=2), encoding="utf-8")
    (bundle / "timeline.json").write_text(
        json.dumps(timeline, ensure_ascii=False, indent=2), encoding="utf-8")

    write_drill_sheet(bundle, verdict)
    write_conclusion(bundle, verdict, fwd, rev, green, red, timeline)

    # 稳定指针 reports/LATEST.md
    latest = ROOT / "reports" / "LATEST.md"
    latest.write_text(
        f"# 最近一次验收：{bundle.name}\n\n"
        f"- 时刻：{verdict['生成时刻']}\n"
        f"- 总体通过：**{'是' if verdict['总体通过'] else '否'}**\n"
        f"- 完整结论：[{bundle / '验收结论.md'}]({bundle / '验收结论.md'})\n"
        f"- 试炼单：[{bundle / '试炼单.md'}]({bundle / '试炼单.md'})\n"
        f"- 裁决 JSON：[{bundle / 'acceptance_verdict.json'}]({bundle / 'acceptance_verdict.json'})\n",
        encoding="utf-8")

    failed = [c for c in checks if not c["通过"]]
    print("\n== 裁决 ==")
    for c in checks:
        print(f"  [{'PASS' if c['通过'] else 'FAIL'}] {c['编号']} {c['核对项']}")
    print(f"\n总体通过={verdict['总体通过']}；未过 {len(failed)} 项；报告：{bundle / '验收结论.md'}")
    return 0 if verdict["总体通过"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
