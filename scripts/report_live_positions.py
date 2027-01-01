# -*- coding: utf-8 -*-
"""实盘 CTA 实例持仓 Telegram 日报（运行于交易服务器，仅读 vnpy 持久化状态，无下单路径）。

背景（2026-10-17）：cinco_lh_live 实盘部署后无任何持仓可见性，live 与 paper
（每日回放重建的信号仓）发生 trailing stop 路径分叉（live 10-14 被扫止损、
paper 仍持仓）且无人发现。本脚本把 live 侧实例持仓每日推送到 Telegram，
与本地 19:25 paper 日报（实例明细表含「收盘持仓」列）并列，完成每日对账。

数据源：vnpy CTA 引擎持久化的 cta_strategy_data.json
（CtaTemplate.__init__ 自动把 pos 插入 variables，无需策略声明）。
该文件由引擎在 sync_strategy_data 时刷新（每次 put_event/状态变化），
收盘后读取即为当日最终持仓。

部署（交易服务器上一次性操作）：
    1. git pull 本仓库；
    2. crontab 加一行（收盘后运行，路径按服务器实际部署目录调整）：
       15 15 * * 1-5 cd <deploy_dir> && /usr/bin/python3 scripts/report_live_positions.py \
           --account cinco_lh_live --vars long_stop,short_stop >> logs/report_live_positions.log 2>&1

用法：
    python3 scripts/report_live_positions.py --account cinco_lh_live \
        --vars long_stop,short_stop [--data-file ~/.vntrader/cta_strategy_data.json] [--dry-run]
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

QUANT_ROOT = Path("/root/quant")
sys.path.insert(0, str(QUANT_ROOT / "tracker"))
from notify_telegram_report import send_telegram_message  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="实盘 CTA 实例持仓 Telegram 日报（只读，无下单路径）")
    parser.add_argument("--account", required=True, help="账户标签（仅用于消息标题）")
    parser.add_argument("--data-file", default="~/.vntrader/cta_strategy_data.json",
                        help="cta_strategy_data.json 路径（默认 vnpy 运行目录）")
    parser.add_argument("--vars", default="", help="除 pos 外额外展示的持久化变量，逗号分隔（如 long_stop,short_stop）")
    parser.add_argument("--dry-run", action="store_true", help="只打印，不发送 Telegram")
    args = parser.parse_args()

    data_path = Path(args.data_file).expanduser()
    if not data_path.exists():
        print(f"数据文件不存在: {data_path}")
        return 1

    with open(data_path, encoding="utf-8") as f:
        strategy_data = json.load(f)

    extra_vars = [v.strip() for v in args.vars.split(",") if v.strip()]
    mtime = datetime.fromtimestamp(data_path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")

    lines = [
        f"📋 <b>{args.account} 实盘持仓日报</b>（{datetime.now().strftime('%Y-%m-%d')}）",
        f"状态文件更新时间：{mtime}",
    ]
    flat = True
    for name in sorted(strategy_data):
        data = strategy_data[name]
        pos = data.get("pos", 0)
        if pos != 0:
            flat = False
        extras = "".join(f"  {v}={data.get(v)}" for v in extra_vars)
        lines.append(f"{name}: pos=<b>{pos}</b>{extras}")
    if flat:
        lines.append("全部实例空仓")

    text = "\n".join(lines)
    if args.dry_run:
        print(text)
        return 0
    result = send_telegram_message(text)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
