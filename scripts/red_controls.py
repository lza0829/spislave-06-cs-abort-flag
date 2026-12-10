#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""再生四类 RTL 变异红态证据。

绝不修改 /workspace 下的源文件：每个变异在 --out 下各自的新目录中复制
当前 rtl/spi_slave.v、rtl/spi_slave_top.v 与 tb/tb_spi_slave.v，注入一处
已验证的缺陷后编译运行，保存 run.log、mutation.diff 与 meta.json。

用法（工具链 PATH 需含 iverilog/vvp，例如先 source ~/.local/bin/hdl-env.sh）：
    python -I scripts/red_controls.py --out /workspace/reports/acceptance/<ts>/red_controls
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SUMMARY_PAT = re.compile(
    r"MARK SUMMARY fail=(\d+)\s+hp0=(\d+)\s+hp1=(\d+)\s+hp2=(\d+)\s+hp3=(\d+)\s+"
    r"last_fl=([0-9a-fA-F]+)\s+last_data=([0-9a-fA-F]+)"
)
CHK_FAIL_PAT = re.compile(r"MARK CHK item=(\S+)\s+result=FAIL")


def _augment_path() -> None:
    """让脚本在未 source hdl-env 时也能找到用户本地包装器。"""
    extra = [
        "/home/node/.local/bin",
        "/home/node/.local/hdl/usr/bin",
    ]
    cur = os.environ.get("PATH", "")
    os.environ["PATH"] = ":".join(p for p in extra if Path(p).exists()) + ":" + cur


def build_mutations(fixed_rtl: str) -> list[dict[str, str]]:
    """返回 {id, 标题, 说明, 变异后 RTL}；替换断言保证注入点仍存在。"""
    m1 = fixed_rtl.replace("end else if (half_event) begin", "end else if (1'b0) begin", 1)
    assert m1 != fixed_rtl, "M1 注入点未找到"

    m2 = fixed_rtl.replace(
        "wire half_event = cs_rise && !data_last_sample && (state != ST_IDLE);",
        "wire half_event = cs_rise; // MUT false-half",
        1,
    )
    assert m2 != fixed_rtl, "M2 注入点未找到"

    # M3 必须注入到“未满 8 位”的移位分支（bit_cnt<7 的 else）；
    # 若注入到 bit_cnt==7 的 DATA 块内，条件恒假，变异会被测试台漏掉。
    m3_anchor = (
        "                        end else begin\n"
        "                            bit_cnt <= bit_cnt + 3'd1;\n"
        "                        end\n"
    )
    m3_inject = (
        "                        end else begin\n"
        "                            bit_cnt <= bit_cnt + 3'd1;\n"
        "                            // MUT-PARTIAL: 未凑满字节也把当前移位值写进数据格\n"
        "                            if (state == ST_DATA && is_write)\n"
        "                                regs[write_idx] <= sample_byte;\n"
        "                        end\n"
    )
    m3 = fixed_rtl.replace(m3_anchor, m3_inject, 1)
    assert m3 != fixed_rtl, "M3 注入点未找到"

    m4 = fixed_rtl.replace(
        "wire half_event = cs_rise && !data_last_sample && (state != ST_IDLE);",
        "wire half_event = cs_rise && (state != ST_IDLE); // MUT old-collision",
        1,
    )
    assert m4 != fixed_rtl, "M4a 注入点未找到"
    m4 = m4.replace(
        "            if (cs_rise) begin\n                if (data_last_sample) begin",
        "            if (cs_rise) begin\n"
        "                if (1'b0 && data_last_sample) begin // MUT no collision commit",
        1,
    )
    assert m4 != fixed_rtl, "M4b 注入点未找到"

    return [
        {
            "id": "red_missed_flag",
            "标题": "半截标志被屏蔽：进行中抬片选不亮",
            "缺陷": "half_event 分支的标志置位被替换为 1'b0，半截痕迹永远留不下",
            "rtl": m1,
            "必红项": "B16-G0-trace-survives-gear2",
        },
        {
            "id": "red_false_half",
            "标题": "完整交易误记半截：任意片选抬起都算半截",
            "缺陷": "half_event 退化为 cs_rise，完整读写后也点亮 bit0",
            "rtl": m2,
            "必红项": "G0-S1-complete-no-half",
        },
        {
            "id": "red_partial_write",
            "标题": "半截字节改写墙面格：未凑满 8 位也提交",
            "缺陷": "数据位移位的未满位分支额外提交 sample_byte 进寄存器",
            "rtl": m3,
            "必红项": "NEG-G0-S2-partial-byte-no-write",
        },
        {
            "id": "red_collision",
            "标题": "同拍碰撞退化：末位与片选同拍按半截处理且丢写",
            "缺陷": "复刻旧 RTL 缺陷：关闭碰撞提交路径，half_event 不再排除末位同拍",
            "rtl": m4,
            "必红项": "NEG-COLLISION-complete-no-half-event",
        },
    ]


def run_one(out_root: Path, mut: dict[str, str], tb_text: str, top_text: str) -> dict:
    d = out_root / mut["id"]
    if d.exists():
        shutil.rmtree(d)
    (d / "rtl").mkdir(parents=True)
    (d / "tb").mkdir(parents=True)

    orig_rtl = (ROOT / "rtl" / "spi_slave.v").read_text(encoding="utf-8")
    (d / "rtl" / "spi_slave.v").write_text(mut["rtl"], encoding="utf-8")
    (d / "rtl" / "spi_slave_top.v").write_text(top_text, encoding="utf-8")
    (d / "tb" / "tb_spi_slave.v").write_text(tb_text, encoding="utf-8")

    diff = "".join(
        difflib.unified_diff(
            orig_rtl.splitlines(keepends=True),
            mut["rtl"].splitlines(keepends=True),
            fromfile="rtl/spi_slave.v (fixed)",
            tofile=f"mutation:{mut['id']}",
        )
    )
    (d / "mutation.diff").write_text(diff, encoding="utf-8")

    t0 = time.perf_counter()
    started = datetime.now().astimezone().isoformat(timespec="milliseconds")
    vvp_bin = d / "t.vvp"
    compile_cmd = [
        "iverilog", "-g2012", "-o", str(vvp_bin),
        str(d / "rtl" / "spi_slave.v"),
        str(d / "rtl" / "spi_slave_top.v"),
        str(d / "tb" / "tb_spi_slave.v"),
    ]
    comp = subprocess.run(compile_cmd, capture_output=True, text=True, timeout=120)
    compile_log = (comp.stdout or "") + (comp.stderr or "")
    (d / "compile.log").write_text(compile_log, encoding="utf-8", errors="replace")

    run_rc = -1
    log = ""
    if comp.returncode == 0:
        run = subprocess.run(["vvp", str(vvp_bin)], capture_output=True, text=True, timeout=120)
        run_rc = run.returncode
        log = (run.stdout or "") + (run.stderr or "")
    (d / "run.log").write_text(log, encoding="utf-8", errors="replace")
    ms = round((time.perf_counter() - t0) * 1000, 1)

    summ = SUMMARY_PAT.search(log)
    summary = None
    if summ:
        summary = {
            "测试台失败": int(summ.group(1)),
            "半截脉冲": [int(summ.group(2)), int(summ.group(3)),
                       int(summ.group(4)), int(summ.group(5))],
            "末态标志": summ.group(6).upper(),
            "末态数据": summ.group(7).upper(),
        }
    fail_items = CHK_FAIL_PAT.findall(log)
    key_lines = [
        line for line in log.splitlines()
        if "result=FAIL" in line and (
            mut["必红项"] in line
            or "MARK SUMMARY" in line
            or "MARK KEEP" in line and "result=FAIL" in line
            or "MARK COLLISION" in line and "result=FAIL" in line
        )
    ]
    discriminated = (
        comp.returncode == 0
        and run_rc == 0  # 测试台自身正常收口；红态由 CHECK 失败体现（$finish 前打印 FAIL count）
        and bool(fail_items)
        and any(mut["必红项"] in it for it in fail_items)
    )
    meta = {
        "编号": mut["id"],
        "标题": mut["标题"],
        "缺陷": mut["缺陷"],
        "生成时刻": started,
        "耗时毫秒": ms,
        "编译返回码": comp.returncode,
        "仿真返回码": run_rc,
        "摘要": summary,
        "CHK失败项": fail_items,
        "关键红行": key_lines[-6:],
        "红态可区分": discriminated,
        "证据文件": ["run.log", "mutation.diff", "compile.log", "meta.json"],
    }
    (d / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def main() -> int:
    ap = argparse.ArgumentParser(description="再生四类 SPI 半截变异红态证据")
    ap.add_argument("--out", required=True, help="红态证据输出根目录（每个变异一个子目录）")
    args = ap.parse_args()

    _augment_path()
    out_root = Path(args.out).resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    fixed_rtl = (ROOT / "rtl" / "spi_slave.v").read_text(encoding="utf-8")
    tb_text = (ROOT / "tb" / "tb_spi_slave.v").read_text(encoding="utf-8")
    top_text = (ROOT / "rtl" / "spi_slave_top.v").read_text(encoding="utf-8")

    metas = [run_one(out_root, m, tb_text, top_text) for m in build_mutations(fixed_rtl)]
    (out_root / "red_controls_summary.json").write_text(
        json.dumps(
            {
                "生成时刻": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                "变异数": len(metas),
                "全部可区分红态": all(m["红态可区分"] for m in metas),
                "变异": metas,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print("红态对照：")
    for m in metas:
        s = m["摘要"] or {}
        print(
            f"  {m['编号']:<20} 红态可区分={m['红态可区分']} "
            f"CHK失败={len(m['CHK失败项'])} SUMMARY fail={s.get('测试台失败')} "
            f"末fl={s.get('末态标志')} 末data={s.get('末态数据')} {m['耗时毫秒']}ms"
        )
    if not all(m["红态可区分"] for m in metas):
        print("存在变异未被强化测试台抓到——红控失效，验收脚本判失败。")
        return 2
    print(f"红态证据已写入 {out_root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
