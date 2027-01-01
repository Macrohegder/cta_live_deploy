# -*- coding: utf-8 -*-
"""组合策略 paper 账户目标仓位变动 Telegram 通知（PAPER ONLY，无下单路径）。

挂在工作日 run_portfolio_paper.py 日度批处理之后运行：
  - 读取该账户 logs 目录最新两份 target_<date>.json；
  - 目标手数变化 或 当日有模拟成交 时发送 Telegram；空仓不变不打扰；
  - --force 无视变化直接发送当前状态（测试用）。

用法：
  PYTHONPATH=/root/quant python3 scripts/notify_carver_au_change.py \
      --config <runner_config.json> [--force]
（必须通过 --config 指定仍在运行的组合 paper 账户。）
"""
import argparse
import json
import sys
from pathlib import Path

QUANT_ROOT = Path("/root/quant")

# blotter direction/offset（vnpy 枚举 value，英文）→ 中文动作
ACTION_LABELS = {
    ("Long", "Open"): "买开多",
    ("Short", "Open"): "卖开空",
    ("Short", "Close"): "卖平多",
    ("Long", "Close"): "买平空",
}

sys.path.insert(0, str(QUANT_ROOT / "tracker"))
from notify_telegram_report import send_telegram_message  # noqa: E402


def load_targets(log_dir: Path) -> list:
    """按日期升序返回全部 target json。"""
    files = sorted(log_dir.glob("target_*.json"))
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
    parser.add_argument("--config", required=True,
                        help="仍在运行的 runner_config.json 路径，按其 log_dir/account 通知")
    args = parser.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.is_absolute():
        cfg_path = QUANT_ROOT / "cta_live_deploy" / cfg_path
    rc = json.loads(cfg_path.read_text(encoding="utf-8"))
    log_dir = QUANT_ROOT / "cta_live_deploy" / rc["log_dir"]
    account = rc["account"]

    docs = load_targets(log_dir)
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
        f"📊 <b>{account} 仓位变动</b>（{latest['date']}）",
        f"资金 {latest['capital']:,.0f} | gross {latest['gross_exposure']:.2f}x",
    ]
    # 非零持仓优先展示，其后是当日变动项，其余省略（宽池账户避免刷屏）
    targets = latest.get("targets", [])
    shown = [t for t in targets if t["target_lots"] != 0
             or prev_lots.get(t["continuous"], 0) != t["target_lots"]]
    omitted = len(targets) - len(shown)
    for t in shown:
        sym = t["continuous"]
        old = prev_lots.get(sym, "-")
        new = t["target_lots"]
        arrow = f"{old} → <b>{new}</b>" if old != new else f"{new}"
        lines.append(
            f"{sym}（{t['live_vt_symbol']}）: {arrow} 手"
            f" @ {t['close']}  名义 {t['notional']:,.0f}"
        )
    if omitted > 0:
        lines.append(f"（另 {omitted} 个品种目标为 0 且无变动，略）")
    if fills_today:
        lines.append(f"当日模拟成交 {len(fills_today)} 笔：")
        live_by_cont = {t["continuous"]: t.get("live_vt_symbol", "-") for t in targets}
        for f in fills_today[:40]:
            act = ACTION_LABELS.get((f["direction"], f["offset"]),
                                    f"{f['direction']}{f['offset']}")
            live = live_by_cont.get(f["vt_symbol"], f["vt_symbol"])
            lines.append(f"  {live}: {act} {f['volume']} 手 @ {f['price']}")
        if len(fills_today) > 40:
            lines.append(f"  …（另 {len(fills_today) - 40} 笔略）")
    lines.append(f"累计成交 {latest.get('blotter_total_fills', 0)} 笔")

    text = "\n".join(lines)
    result = send_telegram_message(text)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
