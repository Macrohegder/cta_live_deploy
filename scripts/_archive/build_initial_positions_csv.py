#!/usr/bin/env python3
"""
build_initial_positions_csv.py — paper 组合账户一次性建仓清单生成器

从最新（或指定日期）target 账本的全部非零目标生成 vnpy_algotrading BestLimit
建仓 CSV（GBK、中文枚举、交易所分口径合约代码），供账户建仓日一次性导入。
建仓后日常调仓由 --preopen 盘前清单接管（账本差额），本工具不再使用。

用法：
    python3 scripts/_archive/build_initial_positions_csv.py --config configs/_archive/paper_cmd37_500w_20261202/runner_config.json
    python3 scripts/build_initial_positions_csv.py --config ... --date YYYY-MM-DD --dry-run
"""
import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
from run_portfolio_paper import (  # noqa: E402
    DEPLOY_ROOT, fetch_live_closes_rqdata, load_latest_target_ledger,
    logger, write_algo_csv,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="paper 组合账户一次性建仓清单生成器")
    parser.add_argument("--config", required=True, help="runner_config.json 路径")
    parser.add_argument("--date", default=None, help="账本日期 YYYY-MM-DD（默认最新）")
    parser.add_argument("--dry-run", action="store_true", help="只打印，不写 CSV")
    args = parser.parse_args()

    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = DEPLOY_ROOT / config_path
    runner_config = json.loads(config_path.read_text(encoding="utf-8"))
    strategy_config = json.loads(Path(runner_config["strategy_config_path"]).read_text(encoding="utf-8"))

    log_dir = DEPLOY_ROOT / runner_config["log_dir"]
    signal_date = args.date or datetime.now().date().isoformat()
    ledger, ledger_path = load_latest_target_ledger(log_dir, signal_date)
    if ledger is None:
        logger.error("未找到 %s 或之前的 target 账本（%s）", signal_date, log_dir)
        return 1
    logger.info("使用账本: %s", ledger_path)

    fills = []
    for row in ledger.get("targets", []):
        target = int(row.get("target_lots", 0))
        if target == 0:
            continue
        live = row.get("live_vt_symbol")
        if not live or live == "-":
            logger.error("%s 缺执行合约映射，整组阻断", row["continuous"])
            return 1
        fills.append({
            "date": ledger["date"],
            "vt_symbol": row["continuous"],
            "direction": "Long" if target > 0 else "Short",
            "offset": "Open",
            "volume": abs(target),
            "price": row.get("close"),
            "live_vt_symbol": live,
            "reason": "initial_build",
        })
    if not fills:
        logger.error("账本 %s 全部目标为 0，无建仓单可生成", ledger["date"])
        return 1

    live_symbols = [f["live_vt_symbol"] for f in fills]
    live_closes = fetch_live_closes_rqdata(live_symbols)
    out_path = (log_dir / "algo_orders"
                / f"algo_bestlimit_build_{ledger['date']}.csv")
    if args.dry_run:
        for f in fills:
            logger.info("[dry-run] %s→%s %s %s 手", f["vt_symbol"], f["live_vt_symbol"],
                        f["direction"], f["volume"])
        return 0
    n_rows, skipped = write_algo_csv(
        fills, {}, live_closes, strategy_config["priceticks"], out_path, 1, 1)
    if skipped or n_rows != len(fills):
        logger.error("建仓 CSV 生成不完整: %s", "；".join(skipped))
        return 1
    print(out_path)
    logger.info("建仓 CSV 已写入 %s（%d 行）", out_path, n_rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
