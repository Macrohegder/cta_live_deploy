# -*- coding: utf-8 -*-
"""paper_carver_au 目标仓位变动 Telegram 通知（PAPER ONLY，无下单路径）。

挂在工作日 23:40 run_portfolio_paper.py 之后运行：
  - 读取 logs/portfolio_carver_au/target_<date>.json 最新两份；
  - 目标手数变化 或 当日有模拟成交 时发送 Telegram；空仓不变不打扰；
  - --force 无视变化直接发送当前状态（测试用）。

用法：
  PYTHONPATH=/root/quant python3 scripts/notify_carver_au_change.py [--force]
"""
import argparse
import json
import sys
from pathlib import Path

QUANT_ROOT = Path("/root/quant")
LOG_DIR = QUANT_ROOT / "cta_live_deploy" / "logs" / "portfolio_carver_au"

sys.path.insert(0, str(QUANT_ROOT / "tracker"))
from notify_telegram_report import send_telegram_message  # noqa: E402


def load_targets() -> list:
    """按日期升序返回全部 target json。"""
    files = sorted(LOG_DIR.glob("target_*.json"))
    out = []
    for f in files:
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except Exception as e:
            print(f"跳过损坏文件 {f.name}: {e}")
    return out


def lots_map(doc: dict) -> dict:
    return {t["continuous"]: t["target_lots"] for t in doc.get("targets", [])}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="无视变化直接推送当前状态")
    args = parser.parse_args()

    docs = load_targets()
    if not docs:
        print("无 target json，退出")
        return 0

    latest = docs[-1]
    prev = docs[-2] if len(docs) >= 2 else None
    cur_lots = lots_map(latest)
    prev_lots = lots_map(prev) if prev else {}
    fills_today = latest.get("blotter_final_day") or []

    changed = cur_lots != prev_lots
    if not (args.force or changed or fills_today):
        print(f"{latest['date']} 目标无变化且无成交，不推送: {cur_lots}")
        return 0

    lines = [
        f"📊 <b>paper_carver_au 仓位变动</b>（{latest['date']}）",
        f"资金 {latest['capital']:,.0f} | gross {latest['gross_exposure']:.2f}x",
    ]
    for t in latest.get("targets", []):
        sym = t["continuous"]
        old = prev_lots.get(sym, "-")
        new = t["target_lots"]
        arrow = f"{old} → <b>{new}</b>" if old != new else f"{new}"
        lines.append(
            f"{sym}（{t['live_vt_symbol']}）: {arrow} 手"
            f" @ {t['close']}  名义 {t['notional']:,.0f}"
        )
    if fills_today:
        lines.append(f"当日模拟成交 {len(fills_today)} 笔：")
        for fill in fills_today:
            lines.append(f"  {fill}")
    lines.append(f"累计成交 {latest.get('blotter_total_fills', 0)} 笔")

    text = "\n".join(lines)
    result = send_telegram_message(text)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
