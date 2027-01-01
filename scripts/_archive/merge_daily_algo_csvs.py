#!/usr/bin/env python3
"""
merge_daily_algo_csvs.py — 四商品 paper 账户算法单合并推送（历史留档）。

2026-12-02 起 paper_cmd37_500w 与 paper_carver_lc/si/lh 停止维护：
- 四账户 preopen、日度、换月 cron 与本脚本 19:10 合并推送 cron 均已撤销；
- 不再生成或推送新的合并交易清单；既有 CSV、状态文件与日志保留；
- 配置已移至 configs/_archive/*_20261202/，本脚本保留仅供历史审计，
  不作为活跃任务运行，也不要重新加入调度。
"""
import argparse
import csv
import json
import logging
import sys
from datetime import date, datetime
from pathlib import Path

DEPLOY_ROOT = Path("/root/quant/cta_live_deploy")
sys.path.insert(0, str(DEPLOY_ROOT / "scripts"))
sys.path.insert(0, "/root/quant/tracker")

from run_portfolio_paper import ALGO_CSV_FIELDS, init_rqdata  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("merge_algo_csv")

# 参与合并的 paper 账户（runner_config 路径，相对 DEPLOY_ROOT）
ACCOUNT_CONFIGS = [
    "configs/_archive/paper_carver_lc_20261202/runner_config.json",
    "configs/_archive/paper_carver_si_20261202/runner_config.json",
    "configs/_archive/paper_carver_lh_20261202/runner_config.json",
    "configs/_archive/paper_cmd37_500w_20261202/runner_config.json",
]

MERGED_DIR = DEPLOY_ROOT / "logs" / "algo_orders_merged"


def is_trading_day(d: date) -> bool:
    """rqdatac 交易日历；查询失败时保守按交易日处理。"""
    try:
        import rqdatac as rq
        days = rq.get_trading_dates(start_date=d, end_date=d, market="cn")
        return len(days) > 0
    except Exception as e:
        logger.warning("交易日历查询失败（按交易日处理）: %s", e)
        return True


def load_accounts() -> list:
    accounts = []
    for rel in ACCOUNT_CONFIGS:
        with open(DEPLOY_ROOT / rel, encoding="utf-8") as f:
            cfg = json.load(f)
        accounts.append({"account": cfg["account"], "log_dir": cfg["log_dir"]})
    return accounts


STATUS_MAX_AGE_SECONDS = 1800


def collect_account_rows(account: dict, signal_date: date) -> dict:
    """读单账户状态与 CSV 行。返回 {account, status, rows, note}。"""
    name = account["account"]
    algo_dir = DEPLOY_ROOT / account["log_dir"] / "algo_orders"
    status_path = algo_dir / f"status_{signal_date.isoformat()}.json"
    if not status_path.exists():
        return {"account": name, "status": "missing", "rows": [],
                "note": "⚠️ 状态文件缺失（preopen 未运行或未写状态）"}
    with open(status_path, encoding="utf-8") as f:
        payload = json.load(f)
    status = payload.get("status", "failed")
    errors = payload.get("errors") or []
    if status == "running":
        return {"account": name, "status": status, "rows": [],
                "note": "⚠️ 本轮 preopen 尚未完成或异常中断"}
    if signal_date == datetime.now().date():
        try:
            generated_at = datetime.fromisoformat(payload["generated_at"])
            age_seconds = (datetime.now() - generated_at).total_seconds()
        except (KeyError, TypeError, ValueError):
            return {"account": name, "status": "failed", "rows": [],
                    "note": "⚠️ 状态缺少有效 generated_at，无法确认为本轮结果"}
        if age_seconds > STATUS_MAX_AGE_SECONDS or age_seconds < -120:
            return {"account": name, "status": "failed", "rows": [],
                    "note": f"⚠️ 状态过旧或非本轮结果（generated_at={generated_at.isoformat()}）"}
    if status == "no_trade":
        return {"account": name, "status": status, "rows": [], "note": "无交易"}
    if status != "ok":
        note = "⚠️ 执行集失败" + ("：" + "；".join(str(e) for e in errors) if errors else "")
        return {"account": name, "status": status, "rows": [], "note": note}
    csv_path = algo_dir / (payload.get("csv_file") or f"algo_bestlimit_{signal_date.isoformat()}.csv")
    if not csv_path.exists():
        return {"account": name, "status": "failed", "rows": [],
                "note": f"⚠️ 状态为 ok 但 CSV 缺失: {csv_path.name}"}
    with open(csv_path, encoding="gbk") as f:
        rows = [{k: r[k] for k in ALGO_CSV_FIELDS} for r in csv.DictReader(f)]
    if not rows:
        return {"account": name, "status": "failed", "rows": [],
                "note": f"⚠️ CSV 为空: {csv_path.name}"}
    return {"account": name, "status": "ok", "rows": rows, "note": f"{len(rows)} 行"}


def write_merged_csv(rows: list, out_path: Path) -> int:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="gbk") as fp:
        writer = csv.DictWriter(fp, fieldnames=ALGO_CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def build_summary(results: list, signal_date: date, merged_path: Path | None) -> str:
    lines = [f"<b>📦 合并算法单（信号日 {signal_date}）</b>", ""]
    failed = [r for r in results if r["status"] not in ("ok", "no_trade")]
    for r in results:
        lines.append(f"• {r['account']}：{r['note']}")
    if merged_path is not None:
        total = sum(len(r["rows"]) for r in results)
        lines += [
            "",
            f"合并算法单共 <b>{total}</b> 行（{merged_path.name}）",
            "21:00 前在 vnpy 算法交易面板选 BestLimit 点【CSV启动】一次导入；"
            "LC/SI/LH 无夜盘，对应算法次日 09:00 开盘自动挂单。",
        ]
    elif failed:
        lines += ["", "⚠️ 无可用算法单：上述账户均未正常产出，需人工核查！"]
    else:
        lines += ["", "今日各账户均无调仓/换月，无算法单。"]
    if failed:
        lines += ["", "⚠️ 有账户执行集不完整，其行未包含在合并 CSV 内，需人工核查！"]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="每日算法单合并推送（PAPER 账户合并 CSV）")
    parser.add_argument("--date", default=None, help="信号日 YYYY-MM-DD（默认今天）")
    parser.add_argument("--dry-run", action="store_true", help="只打印与写文件，不推送 Telegram")
    parser.add_argument("--no-notify", action="store_true", help="不推送 Telegram")
    args = parser.parse_args()

    signal_date = datetime.strptime(args.date, "%Y-%m-%d").date() if args.date else datetime.now().date()

    init_rqdata()
    if not is_trading_day(signal_date):
        logger.info("%s 非交易日，跳过合并推送", signal_date)
        return 0

    results = [collect_account_rows(a, signal_date) for a in load_accounts()]
    for r in results:
        logger.info("%s: %s", r["account"], r["note"])

    merged_path = None
    all_rows = [row for r in results for row in r["rows"]]
    if all_rows:
        merged_path = MERGED_DIR / f"algo_bestlimit_merged_{signal_date.isoformat()}.csv"
        n = write_merged_csv(all_rows, merged_path)
        logger.info("合并 CSV 已写入 %s（%d 行）", merged_path, n)

    text = build_summary(results, signal_date, merged_path)
    print(text.replace("<b>", "").replace("</b>", ""))

    failed_any = any(r["status"] not in ("ok", "no_trade") for r in results)
    if args.dry_run or args.no_notify:
        logger.info("不推送（dry-run/no-notify）")
        return 1 if failed_any else 0

    from notify_telegram_report import send_telegram_message, send_telegram_document
    result = send_telegram_message(text)
    logger.info("合并清单汇总推送: %s", result)
    ok = bool(result.get("ok"))
    if merged_path is not None:
        doc_result = send_telegram_document(
            str(merged_path),
            f"合并算法单 CSV（信号日 {signal_date}，BestLimit 最优限价，子单 1~1 手）"
            "——vnpy 算法交易面板选 BestLimit 后点【CSV启动】一次导入；"
            "LC/SI/LH 行次日 09:00 自动生效；收盘前留意监控面板未成交算法")
        logger.info("合并 CSV 推送: %s", doc_result)
        ok = ok and bool(doc_result.get("ok"))
    return 1 if failed_any or not ok else 0


if __name__ == "__main__":
    sys.exit(main())
