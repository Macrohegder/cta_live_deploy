#!/usr/bin/env python3
"""
run_portfolio_paper.py — vnpy_portfoliostrategy 日度批处理 paper 运行器

PAPER ONLY — 无实盘下单路径。
本脚本不连接任何 gateway，不产生任何真实委托；所有"成交"均为内存中的即时模拟
（用于推进 pos_data 以便逐日重放），输出目标手数表、JSON 账本或盘前清单/CSV。

运行形态（与 paper_ldt / paper_rsimr_ih 同一惯例）：
- 非常驻进程，cron 日度批处理（收盘后、rq_data 23:00 更新之后）；
- 用 FakeStrategyEngine 从本机 ClickHouse 回放 warmup+当日 日线，
  逐日调 strategy.on_bars，得到当日目标手数；
- 信号层使用 889/888 连续合约（与回测一致），live 合约映射仅用于执行单落地。

用法：
    python3 scripts/run_portfolio_paper.py --config <runner_config.json> [--date YYYY-MM-DD] [--dry-run] [--update-contracts]
    python3 scripts/run_portfolio_paper.py --config <runner_config.json> --preopen

盘前模式（--preopen）：本地库日线每日 23:00 才同步（rq_data cron），
夜盘开盘前需要交易清单时，用 rqdatac 直查连续合约当日日线（adjust_type='pre'，
与下载入口口径一致）注入回放，计算目标手数，按信号日前最新 target 账本合成
信号调仓与主力换月执行单，推送「盘前交易清单」Telegram 和 BestLimit CSV；
不写 target json（账本仍由 23:xx 正式批处理维护）。

调度：当前无活跃组合 paper 账户，历史 cron 均已撤销。恢复调度前必须由用户明确指定
runner_config，并单独完成配置、数据与通知审核；不要根据历史示例直接恢复 cron。
"""
import argparse
import importlib.util
import json
import logging
import math
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from vnpy.trader.constant import Direction, Exchange, Interval, Offset
from vnpy.trader.database import get_database
from vnpy.trader.object import BarData
from vnpy_portfoliostrategy.base import EngineType

DEPLOY_ROOT = Path("/root/quant/cta_live_deploy")

# 策略参数白名单（与已支持策略的 parameters 对齐；
# 源配置缺哪个就用策略类默认值，capital 必须显式注入；
# 白名单外键忽略，纯增量扩展不影响既有账户）。
STRATEGY_PARAM_KEYS = [
    "fast_windows", "slow_windows", "scalars", "vol_window", "fdm", "idm",
    "vol_target", "forecast_cap", "long_flat", "max_leverage",
    "max_lots_per_symbol", "max_weight_per_symbol", "capital", "carry_weight",
    "carry_scalar", "carry_symbols", "carry_dir", "rule_fdm",
    "long_symbols", "short_symbols", "leverage", "weighting",
    "ivol_min_obs", "ivol_vol_clip", "symbol_start_dates", "trade_start",
    "equity_ledger_csv", "annual_days",
]

CONTINUOUS_RE = re.compile(r"^([A-Z]{1,2})88[89]\.(SHFE|DCE|CZCE|INE|GFEX)$")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("portfolio_paper")


class FakeStrategyEngine:
    """
    StrategyTemplate 所需引擎方法的最小 paper 实现。

    已对照 vnpy_portfoliostrategy/template.py 核实被调用的引擎方法：
    get_size / get_pricetick / load_bars / send_order / cancel_order /
    put_strategy_event / send_notification / sync_strategy_data /
    write_log / get_engine_type。
    """

    def __init__(self, strategy_config: dict, end_date, stale_warn_days: int) -> None:
        self.sizes: dict = strategy_config["sizes"]
        self.priceticks: dict = strategy_config["priceticks"]
        self.end_date = end_date              # date 对象，回放截止日
        self.stale_warn_days = stale_warn_days

        self.db = get_database()
        self.current_dt = None                # 回放当前日（date）
        self.blotter: list = []               # 全部模拟成交
        self.last_bars: dict = {}             # 最终日各合约 BarData
        self.data_last_dates: dict = {}       # 各合约回放最新日线日期
        self.extra_bars: dict = {}            # 盘前模式注入的库外日线 {vt_symbol: [BarData]}
        self._order_seq: int = 0

        # 逐日盈亏账本（与回测口径：收盘成交 + 佣金 + 1 跳滑点单独计费）
        self.capital: float = float(strategy_config.get("capital", 10_000_000))
        self.commission_rate: float = float(strategy_config.get("commission_rate", 0.0))
        self.slippages: dict = strategy_config.get("slippages", {})
        self.cash: float = self.capital       # 现金（含已实现盈亏与成本）
        self._prev_equity: float = self.capital
        self._day_commission: float = 0.0
        self._day_slippage: float = 0.0
        self.pnl_rows: list = []              # 逐日账本行 {date,gross_pnl,commission,slippage,net_pnl,equity}

    # ---- 合约元数据（来自源策略配置 dict，唯一来源原则） ----

    def get_size(self, strategy, vt_symbol: str):
        size = self.sizes.get(vt_symbol)
        if size is None:
            raise KeyError(f"源配置 sizes 缺少 {vt_symbol}")
        return size

    def get_pricetick(self, strategy, vt_symbol: str):
        return self.priceticks.get(vt_symbol)

    # ---- 历史数据回放 ----

    def load_bars(self, strategy, days: int, interval) -> None:
        """从 ClickHouse 取日线，逐日对齐回放 strategy.on_bars。

        日历起点按 days×1.75+60 天缓冲往前取，每合约截最近 days 根；
        按交易日并集对齐，缺失日用前收填充（OHLC=前收, volume=0）。
        """
        assert interval == Interval.DAILY, "本 runner 只支持日线"
        end_dt = datetime.combine(self.end_date, datetime.max.time())
        start_dt = end_dt - timedelta(days=int(days * 1.75) + 60)

        series: dict = {}     # vt_symbol -> {date: BarData}（已截最近 days 根）
        for vt_symbol in strategy.vt_symbols:
            symbol, exch = vt_symbol.split(".")
            bars = self.db.load_bar_data(
                symbol, Exchange(exch), Interval.DAILY, start_dt, end_dt
            )
            merged = {b.datetime.date(): b for b in bars}
            # 盘前模式注入的库外日线（rqdatac 当日）：库内已有同日期则以库内为准
            for b in self.extra_bars.get(vt_symbol, []):
                d = b.datetime.date()
                if d >= start_dt.date() and d not in merged:
                    merged[d] = b
            bars = [merged[d] for d in sorted(merged)]
            if not bars:
                logger.warning("ClickHouse 无日线数据: %s（回放窗口内）", vt_symbol)
                series[vt_symbol] = {}
                continue
            bars = bars[-days:]
            series[vt_symbol] = {b.datetime.date(): b for b in bars}
            self.data_last_dates[vt_symbol] = max(series[vt_symbol])

        # 交易日并集（已按各合约最近 days 根截断）
        calendar = sorted({d for s in series.values() for d in s})
        if not calendar:
            raise RuntimeError("回放窗口内没有任何日线数据")

        last_close: dict = {}
        started: set = set()
        for d in calendar:
            self.current_dt = d
            bars: dict = {}
            for vt_symbol in strategy.vt_symbols:
                bar = series[vt_symbol].get(d)
                if bar is not None:
                    bars[vt_symbol] = bar
                    last_close[vt_symbol] = bar.close_price
                    started.add(vt_symbol)
                elif vt_symbol in started:
                    # 缺失日前收填充
                    symbol, exch = vt_symbol.split(".")
                    c = last_close[vt_symbol]
                    bars[vt_symbol] = BarData(
                        symbol=symbol,
                        exchange=Exchange(exch),
                        datetime=datetime.combine(d, datetime.min.time()),
                        interval=Interval.DAILY,
                        volume=0,
                        turnover=0,
                        open_interest=0,
                        open_price=c,
                        high_price=c,
                        low_price=c,
                        close_price=c,
                        gateway_name="PAPER_FFILL",
                    )
            strategy.on_bars(bars)
            self.last_bars = bars

            # 逐日 mark-to-market：权益=现金+持仓按当日收盘估值，net_pnl=权益差分
            equity = self.cash
            for sym, pos in strategy.pos_data.items():
                if not pos:
                    continue
                close = bars[sym].close_price if sym in bars else last_close.get(sym)
                if close is not None:
                    equity += pos * close * self.sizes[sym]
            net_pnl = equity - self._prev_equity
            self.pnl_rows.append({
                "date": d.isoformat(),
                "gross_pnl": net_pnl + self._day_commission + self._day_slippage,
                "commission": self._day_commission,
                "slippage": self._day_slippage,
                "net_pnl": net_pnl,
                "equity": equity,
            })
            self._prev_equity = equity
            self._day_commission = 0.0
            self._day_slippage = 0.0

        logger.info("回放完成: %d 个交易日，截止 %s", len(calendar), calendar[-1])

    # ---- 委托（即时模拟成交，无任何 gateway 路径） ----

    def send_order(self, strategy, vt_symbol: str, direction: Direction,
                   offset: Offset, price: float, volume: float,
                   lock: bool, net: bool) -> list:
        self._order_seq += 1
        vt_orderid = f"PAPER.{strategy.strategy_name}.{self._order_seq}"

        if direction == Direction.LONG:
            strategy.pos_data[vt_symbol] += int(volume)
        else:
            strategy.pos_data[vt_symbol] -= int(volume)

        # 现金与成本记账（与回测口径一致：收盘价成交，佣金+1 跳滑点单独计）
        size = self.sizes[vt_symbol]
        signed = int(volume) if direction == Direction.LONG else -int(volume)
        commission = volume * price * size * self.commission_rate
        slippage = volume * self.slippages.get(vt_symbol, 0.0) * size
        self.cash += -signed * price * size - commission - slippage
        self._day_commission += commission
        self._day_slippage += slippage

        self.blotter.append({
            "date": self.current_dt.isoformat() if self.current_dt else None,
            "vt_symbol": vt_symbol,
            "direction": direction.value,
            "offset": offset.value,
            "volume": int(volume),
            "price": price,
            "vt_orderid": vt_orderid,
        })
        return [vt_orderid]

    def cancel_order(self, strategy, vt_orderid: str) -> None:
        """no-op：即时成交无挂单；从活动委托集合移除即可。"""
        strategy.active_orderids.discard(vt_orderid)

    # ---- 事件 / 持久化 / 日志 ----

    def put_strategy_event(self, strategy) -> None:
        """no-op：批处理模式无事件推送。"""

    def send_notification(self, msg: str, strategy=None) -> None:
        """no-op：批处理模式不推送通知。"""

    def sync_strategy_data(self, strategy) -> None:
        """no-op：状态由 target_<date>.json 日志承担。"""

    def write_log(self, msg: str, strategy=None) -> None:
        name = strategy.strategy_name if strategy else "engine"
        logger.info("[%s] %s", name, msg)

    def get_engine_type(self) -> EngineType:
        return EngineType.LIVE


def init_rqdata():
    """初始化 RQData datafeed（与 roll_dominant_contracts.py 同模式）。"""
    from vnpy_rqdata.rqdata_datafeed import RqdataDatafeed
    datafeed = RqdataDatafeed()
    datafeed.init()
    import rqdatac  # noqa: F401
    return rqdatac


RQDATA_DAILY_FIELDS = ["open", "high", "low", "close", "volume", "total_turnover", "open_interest"]

# blotter direction/offset（vnpy 枚举 value，英文）→ 中文动作
ACTION_LABELS = {
    ("Long", "Open"): "买开多",
    ("Short", "Open"): "卖开空",
    ("Short", "Close"): "卖平多",
    ("Long", "Close"): "买平空",
}


def fetch_latest_bars_rqdata(vt_symbols: list, lookback_days: int = 15) -> tuple:
    """用 rqdatac 直查各连续合约最近日线（adjust_type='pre'，与下载入口口径一致）。

    返回 ({vt_symbol: [BarData, ...]}, failed_symbols)。
    用于盘前模式：本地库每日 23:00 才同步当天日线，盘前推送需绕过本地库。
    """
    rqdatac = init_rqdata()
    end_d = datetime.now().date()
    start_d = end_d - timedelta(days=lookback_days)
    out: dict = {}
    failed: list = []
    for vt_symbol in vt_symbols:
        symbol, exch = vt_symbol.split(".")
        try:
            df = rqdatac.get_price(
                symbol,
                start_date=start_d.strftime("%Y%m%d"),
                end_date=end_d.strftime("%Y%m%d"),
                frequency="1d",
                fields=RQDATA_DAILY_FIELDS,
                adjust_type="pre",
            )
        except Exception as e:
            logger.warning("rqdatac 查询失败: %s | %s", vt_symbol, e)
            failed.append(vt_symbol)
            continue
        if df is None or df.empty:
            failed.append(vt_symbol)
            continue
        df = df.fillna(0)
        idx = df.index
        if hasattr(idx, "get_level_values"):    # MultiIndex (order_book_id, date)
            dts = idx.get_level_values(-1)
        else:
            dts = idx
        bars: list = []
        for (_, row), dt in zip(df.iterrows(), dts):
            dt = dt.to_pydatetime() if hasattr(dt, "to_pydatetime") else dt
            bars.append(BarData(
                symbol=symbol,
                exchange=Exchange(exch),
                datetime=dt.replace(tzinfo=None),
                interval=Interval.DAILY,
                volume=row["volume"],
                turnover=row["total_turnover"],
                open_interest=row["open_interest"],
                open_price=row["open"],
                high_price=row["high"],
                low_price=row["low"],
                close_price=row["close"],
                gateway_name="RQDATA",
            ))
        out[vt_symbol] = bars
    logger.info("rqdatac 直查完成: %d 个品种取到数据，%d 个失败", len(out), len(failed))
    return out, failed


def is_trading_day_rqdata() -> bool:
    """今天是否为交易日（rqdatac 日历，需已 init）；查询失败时保守返回 True。"""
    try:
        import rqdatac as rq
        today = datetime.now().date()
        days = rq.get_trading_dates(start_date=today, end_date=today, market="cn")
        return len(days) > 0
    except Exception as e:
        logger.warning("交易日历查询失败（按交易日处理）: %s", e)
        return True


def load_latest_target_ledger(log_dir: Path, signal_date) -> tuple:
    """读取信号日或之前最新的 target 账本，返回 (payload, path)。"""
    if isinstance(signal_date, str):
        signal_date = datetime.strptime(signal_date, "%Y-%m-%d").date()
    candidates: list = []
    if log_dir.exists():
        for path in log_dir.glob("target_*.json"):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                ledger_date = datetime.strptime(payload["date"], "%Y-%m-%d").date()
            except Exception as e:
                logger.warning("读取 target 账本失败: %s | %s", path, e)
                continue
            if ledger_date <= signal_date:
                candidates.append((ledger_date, path.name, payload, path))
    if not candidates:
        return None, None
    _, _, payload, path = max(candidates, key=lambda item: (item[0], item[1]))
    return payload, path


def load_unabsorbed_preopen_positions(log_dir: Path, ledger_date) -> tuple:
    """汇总账本日期之后、尚未被账本吸收的盘前已出执行单（status=ok 的盘前状态）。

    preopen 不写账本，依赖当晚正式批处理把账本推进到同一信号日来"吸收"盘前单。
    若批处理因数据滞后只推进到更早日期，盘前已出单就永远不进账本，次日盘前会
    拿旧账本重复出单（2026-11-05 SI 重复开空 2 手事故）。
    扫描 algo_orders/status_*.json 中 status=ok 且 signal_date > 账本日期 的记录，
    返回 ({continuous: {"delta": 净头寸变动（有向）, "live": 最新执行合约}}, warnings)。
    历史遗留状态缺 position_deltas 字段时无法核对 → 返回 warning 供整体阻断
    （阻断优于重复出单）。
    """
    pending: dict = {}
    warnings: list = []
    status_dir = log_dir / "algo_orders"
    if not status_dir.exists():
        return pending, warnings
    entries: list = []
    for path in sorted(status_dir.glob("status_*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning("读取盘前状态失败: %s | %s", path, e)
            continue
        if payload.get("status") != "ok":
            continue
        sig = payload.get("signal_date")
        if not sig:
            continue
        try:
            sig_date = datetime.strptime(sig, "%Y-%m-%d").date()
        except ValueError:
            continue
        if sig_date <= ledger_date:
            continue
        deltas = payload.get("position_deltas")
        if deltas is None:
            warnings.append(
                f"盘前状态 {path.name}（信号日 {sig}）已成功出单但缺少 position_deltas 记录，"
                "无法核对该单是否已被账本吸收；已阻断本次盘前执行单，请人工核查账本与实际持仓"
            )
            continue
        entries.append((sig_date, path.name, deltas))
    for sig_date, name, deltas in sorted(entries):
        for cont, d in deltas.items():
            slot = pending.setdefault(cont, {"delta": 0, "live": None})
            slot["delta"] += int(d.get("delta", 0))
            if d.get("live_vt_symbol"):
                slot["live"] = d["live_vt_symbol"]
    return pending, warnings


def apply_pending_to_ledger(previous_ledger: dict, pending: dict) -> dict:
    """把未被吸收的盘前已出单并入账本基准，返回合成账本（不改动原对象）。

    基准持仓 = 账本 target_lots + 未吸收盘前单净变动；若盘前单含开/换月，
    执行合约同步更新为最新盘前单使用的合约。
    """
    ledger = dict(previous_ledger)
    targets = [dict(r) for r in previous_ledger.get("targets", [])]
    ledger["targets"] = targets
    rows_by_cont = {r["continuous"]: r for r in targets}
    for cont, p in pending.items():
        row = rows_by_cont.get(cont)
        if row is None:
            row = {"continuous": cont, "target_lots": 0, "live_vt_symbol": "-"}
            targets.append(row)
            rows_by_cont[cont] = row
        row["target_lots"] = int(row.get("target_lots", 0)) + p["delta"]
        if p.get("live"):
            row["live_vt_symbol"] = p["live"]
    return ledger


def probe_db_last_dates(db, vt_symbols: list) -> dict:
    """各连续合约在库内最新日线日期（15 天探测窗口）。"""
    probe_start = datetime.now() - timedelta(days=15)
    probe_end = datetime.now() + timedelta(days=1)
    out: dict = {}
    for vt_symbol in vt_symbols:
        symbol, exch = vt_symbol.split(".")
        bars = db.load_bar_data(symbol, Exchange(exch), Interval.DAILY, probe_start, probe_end)
        if bars:
            out[vt_symbol] = bars[-1].datetime.date()
    return out


def wait_for_fresh_data(db, vt_symbols: list, end_date, runner_config: dict) -> tuple:
    """正式批处理数据就绪守卫：当日日线未全部入库时有界等待重试。

    rq_data 每日 23:00 全量下载，耗时 50 分钟~2 小时不等，与 23:4x 的 paper
    批处理存在竞态；账本一旦滞后，盘前已出执行单无法被账本吸收，次日盘前会
    重复出单（2026-11-05 SI 事故）。此处按 rqdatac 日历等待全部品种更新到
    最新交易日再回放；超时则带滞后品种清单继续（盘前侧另有未吸收单对账兜底），
    由调用方告警。返回 (end_date, lagging_symbols)。
    """
    max_wait_min = int(runner_config.get("data_wait_max_minutes", 150))
    interval_sec = int(runner_config.get("data_wait_interval_seconds", 300))
    try:
        rqdatac = init_rqdata()
        today = datetime.now().date()
        days = rqdatac.get_trading_dates(
            start_date=(today - timedelta(days=15)).strftime("%Y%m%d"),
            end_date=today.strftime("%Y%m%d"), market="cn")
        expected = None
        for d in days or []:
            d = d.date() if hasattr(d, "date") else d
            if expected is None or d > expected:
                expected = d
    except Exception as e:
        logger.warning("交易日历查询失败，跳过数据就绪等待: %s", e)
        return end_date, []
    if expected is None:
        return end_date, []
    deadline = datetime.now() + timedelta(minutes=max_wait_min)
    while True:
        last_dates = probe_db_last_dates(db, vt_symbols)
        lagging = [s for s in vt_symbols if last_dates.get(s) is None or last_dates[s] < expected]
        if not lagging:
            new_end = max(last_dates.values()) if last_dates else end_date
            return new_end, []
        if datetime.now() >= deadline:
            logger.error("数据就绪等待超时（>%d 分钟）：%d 个品种日线仍滞后于 %s: %s",
                         max_wait_min, len(lagging), expected, lagging)
            return end_date, lagging
        logger.info("数据未就绪：%d 个品种日线滞后于 %s（如 %s），%d 秒后重试",
                    len(lagging), expected, lagging[:5], interval_sec)
        time.sleep(interval_sec)


def build_execution_fills(final_blotter: list, rows: list, previous_ledger: dict | None,
                          signal_date) -> tuple:
    """按上一账本与当前目标合并信号调仓和主力换月。

    final_blotter 仅为兼容旧调用保留，不作为执行依据，避免回放仓位与账本漂移。
    """
    warnings: list = []
    if previous_ledger is None:
        return [], [
            f"未找到信号日 {signal_date} 或之前的 target 账本，无法核查换月；"
            "已抑制全部普通执行单，请人工核查"
        ]
    previous_rows = {r["continuous"]: r for r in previous_ledger.get("targets", [])}
    execution_fills: list = []
    date_text = signal_date.isoformat() if hasattr(signal_date, "isoformat") else str(signal_date)
    for row in rows:
        cont = row["continuous"]
        previous = previous_rows.get(cont)
        if previous is None:
            warnings.append(
                f"{cont} 最新适用账本缺少该品种账本行，无法确认昨仓与旧执行映射；"
                "已抑制该品种全部普通执行单，请人工核查"
            )
            continue
        previous_target = int(previous.get("target_lots", 0))
        target = int(row["target_lots"])
        if previous_target == 0 and target == 0:
            continue
        old_live = previous.get("live_vt_symbol")
        new_live = row.get("live_vt_symbol")
        old_live = None if old_live in (None, "", "-") else old_live
        new_live = None if new_live in (None, "", "-") else new_live
        if previous_target != 0 and (not old_live or not new_live):
            warnings.append(
                f"{cont} 昨仓 {previous_target} 手，但旧/新执行映射不完整"
                f"（旧={old_live or '-'}，新={new_live or '-'}）；"
                "已抑制该品种普通信号单，请人工核查换月"
            )
            continue
        if previous_target == 0 and not new_live:
            warnings.append(
                f"{cont} 当前目标 {target} 手，但新执行映射缺失；"
                "已抑制该品种普通信号单，请人工核查"
            )
            continue

        if previous_target != 0 and old_live != new_live:
            execution_fills.append({
                "date": date_text,
                "vt_symbol": cont,
                "direction": "Short" if previous_target > 0 else "Long",
                "offset": "Close",
                "volume": abs(previous_target),
                "price": row.get("close"),
                "live_vt_symbol": old_live,
                "reason": "dominant_roll_close",
            })
            if target:
                execution_fills.append({
                    "date": date_text,
                    "vt_symbol": cont,
                    "direction": "Long" if target > 0 else "Short",
                    "offset": "Open",
                    "volume": abs(target),
                    "price": row.get("close"),
                    "live_vt_symbol": new_live,
                    "reason": "dominant_roll_open",
                })
            continue

        if target == previous_target:
            continue
        if previous_target != 0 and (target == 0 or previous_target * target < 0):
            execution_fills.append({
                "date": date_text,
                "vt_symbol": cont,
                "direction": "Short" if previous_target > 0 else "Long",
                "offset": "Close",
                "volume": abs(previous_target),
                "price": row.get("close"),
                "live_vt_symbol": old_live,
            })
            if target:
                execution_fills.append({
                    "date": date_text,
                    "vt_symbol": cont,
                    "direction": "Long" if target > 0 else "Short",
                    "offset": "Open",
                    "volume": abs(target),
                    "price": row.get("close"),
                    "live_vt_symbol": new_live,
                })
            continue

        delta = target - previous_target
        if previous_target == 0:
            direction, offset = ("Long" if target > 0 else "Short"), "Open"
            volume = abs(target)
        elif previous_target > 0:
            direction, offset = ("Long", "Open") if delta > 0 else ("Short", "Close")
            volume = abs(delta)
        else:
            direction, offset = ("Short", "Open") if delta < 0 else ("Long", "Close")
            volume = abs(delta)
        execution_fills.append({
            "date": date_text,
            "vt_symbol": cont,
            "direction": direction,
            "offset": offset,
            "volume": volume,
            "price": row.get("close"),
            "live_vt_symbol": new_live,
        })
    return execution_fills, warnings


def build_preopen_message(account: str, signal_date, capital: float, gross: float,
                          rows: list, fills: list, rq_failed: list,
                          data_stale: bool, execution_warnings: list | None = None,
                          pending_notes: list | None = None) -> str:
    """盘前交易清单消息。fills 为合成后的信号调仓与换月执行单。"""
    header = f"📋 <b>{account} 盘前交易清单</b>（信号日 {signal_date} 收盘）"
    if data_stale:
        header += "\n⚠️ 当日日线未全部到齐，执行单已阻断；以下仅为最近可得信号"
    lines = [
        header,
        f"资金 {capital:,.0f} | gross {gross:.2f}x",
        "执行：下一交易时段开盘（有夜盘品种 21:00；无夜盘品种下一交易日 09:00，以交易所安排为准）",
        "",
    ]
    # 当日净成交手数（有向），用于展示 持仓旧 → 新
    signed: dict = {}
    for f in fills:
        v = f["volume"] if f["direction"] == "Long" else -f["volume"]
        signed[f["vt_symbol"]] = signed.get(f["vt_symbol"], 0) + v
    rows_by_cont = {r["continuous"]: r for r in rows}
    if fills:
        lines.append(f"交易 {len(fills)} 笔：")
        for f in fills:
            act = ACTION_LABELS.get((f["direction"], f["offset"]),
                                    f"{f['direction']}{f['offset']}")
            r = rows_by_cont.get(f["vt_symbol"], {})
            live = f.get("live_vt_symbol") or r.get("live_vt_symbol", "-")
            new = r.get("target_lots", "?")
            old = new - signed.get(f["vt_symbol"], 0) if isinstance(new, int) else "?"
            roll_label = "【换月】" if str(f.get("reason", "")).startswith("dominant_roll_") else ""
            lines.append(
                f"{f['vt_symbol']}→{live}: {roll_label}{act} {f['volume']} 手"
                f"（{old}→{new}）@ {f['price']}"
            )
        lines.append("（@ 为信号日收盘价，仅参考；实盘以算法执行价为准）")
    else:
        lines.append("今日无调仓。")
    nonzero = sum(1 for r in rows if r["target_lots"] != 0)
    lines.append(f"当前非零持仓 {nonzero}/{len(rows)}")
    if rq_failed:
        roots = sorted({s.split(".")[0] for s in rq_failed})
        lines.append(f"⚠️ rqdatac 未取到 {len(rq_failed)} 个品种日线: {', '.join(roots)}")
    for warning in execution_warnings or []:
        lines.append(f"⚠️ {warning}")
    for note in pending_notes or []:
        lines.append(f"ℹ️ {note}")
    return "\n".join(lines)


def fetch_live_closes_rqdata(live_vt_symbols: list, lookback_days: int = 15) -> dict:
    """rqdatac 直查真实合约最新收盘（adjust_type='none'），返回 {live_vt_symbol: close}。

    盘前算法单的参考价必须用真实合约价格——blotter 里的 price 是 889/888 连续
    前复权口径，与真实可交易合约存在换月平移差。
    """
    rqdatac = init_rqdata()
    end_d = datetime.now().date()
    start_d = end_d - timedelta(days=lookback_days)
    out: dict = {}
    for live_vt in live_vt_symbols:
        symbol = live_vt.split(".")[0]
        try:
            df = rqdatac.get_price(
                symbol,
                start_date=start_d.strftime("%Y%m%d"),
                end_date=end_d.strftime("%Y%m%d"),
                frequency="1d",
                fields=["close"],
                adjust_type="none",
            )
            if df is None or df.empty:
                logger.warning("rqdatac 无真实合约日线: %s", live_vt)
                continue
            out[live_vt] = float(df["close"].iloc[-1])
        except Exception as e:
            logger.warning("rqdatac 查询真实合约失败: %s | %s", live_vt, e)
    return out


# vnpy_algotrading CSV 启动格式（字段名与官方 widget 代码一致，缺列会被拒收）：
# BestLimit 最优限价：vt_symbol,direction,offset,price,volume,min_volume,max_volume
# 枚举值必须用 vnpy 官方主分支的中文值（vnpy/trader/constant.py：Direction.LONG=_('多')，
# Offset.OPEN=_('开') 等；官方文档 UI 同样为 多/空、开/平/平今/平昨）——
# 早期版本为英文 Long/Short/Open，若交易服务器为旧版英文枚举需改回。
# direction ∈ {多, 空}；offset ∈ {开, 平, 平今, 平昨}
# price 列仅作占位（BestLimit 实际挂买一/卖一排队价、跳价自动撤单重挂），填信号日真实收盘价
ALGO_CSV_FIELDS = ["vt_symbol", "direction", "offset", "price", "volume", "min_volume", "max_volume"]
SHFE_INE = {"SHFE", "INE"}      # 区分平今/平昨的交易所

# 内部英文口径（blotter）→ CSV 中文枚举
DIRECTION_CN = {"Long": "多", "Short": "空"}


def to_server_vt_symbol(live_vt_symbol: str) -> str:
    """RQData 合约代码（全大写 4 位年月）→ 交易服务器 vnpy 口径。

    交易所差异（实盘验证口径，2026-10-23 用户确认）：
    - CZCE 郑商所：大写品种 + 3 位年月（年份只留个位），CF2701 → CF701
    - SHFE/DCE/INE/GFEX：小写品种 + 4 位年月，CU2611 → cu2611、LC2701 → lc2701
    - CFFEX：大写 4 位年月不变，IM2612
    """
    symbol, exchange = live_vt_symbol.split(".")
    if exchange == "CZCE":
        m = re.match(r"^([A-Z]+)(\d{2})(\d{2})$", symbol)
        if m:
            root, yy, mm = m.groups()
            symbol = f"{root}{int(yy) % 10}{mm}"
    elif exchange in ("SHFE", "DCE", "INE", "GFEX"):
        m = re.match(r"^([A-Za-z]+)(\d{4})$", symbol)
        if m:
            symbol = f"{m.group(1).lower()}{m.group(2)}"
    return f"{symbol}.{exchange}"


def write_algo_csv(fills: list, live_map: dict, live_closes: dict, priceticks: dict,
                   out_path: Path, min_volume: int, max_volume: int) -> tuple:
    """把合成后的当日执行单转成 vnpy_algotrading BestLimit CSV（真实合约口径）。

    fill 自带 live_vt_symbol 时优先使用，否则取当前 live_map。
    任一 fill 缺映射、缺价或价格非有限正数时返回 (0, 错误列表)，且不写文件。
    返回 (row_count, skipped)。blotter 方向映射：
    Long+Open→多/开（买开）；Short+Open→空/开（卖开）；
    Short+Close→空/平[昨]（卖平）；Long+Close→多/平[昨]（买平）。
    SHFE/INE 平仓一律平昨（本策略持仓均跨日）。
    min_volume/max_volume 为 BestLimit 每笔子单的随机量区间（本策略小单填 1,1）。
    """
    import csv as _csv
    validated: list = []
    skipped: list = []
    for f in fills:
        cont = f["vt_symbol"]
        live = f.get("live_vt_symbol") or live_map.get(cont, {}).get("live_vt_symbol")
        if not live:
            skipped.append(f"{cont}: 缺执行合约映射")
            continue
        raw_close = live_closes.get(live)
        if raw_close is None:
            skipped.append(f"{cont}→{live}: 缺真实合约价格")
            continue
        try:
            close = float(raw_close)
        except (TypeError, ValueError, OverflowError):
            skipped.append(f"{cont}→{live}: 无效真实合约价格 {raw_close}")
            continue
        if not math.isfinite(close) or close <= 0:
            skipped.append(f"{cont}→{live}: 无效真实合约价格 {raw_close}")
            continue
        validated.append((f, cont, live, close))
    if skipped:
        return 0, skipped

    rows: list = []
    for f, cont, live, close in validated:
        exch = live.split(".")[1]
        is_open = f["offset"] == "Open"
        direction = DIRECTION_CN[f["direction"]]           # 多 / 空
        if is_open:
            offset = "开"
        else:
            offset = "平昨" if exch in SHFE_INE else "平"
        tick = priceticks.get(cont) or 1.0
        price = round(round(close / tick) * tick, 6)
        rows.append({
            "vt_symbol": to_server_vt_symbol(live),
            "direction": direction,
            "offset": offset,
            "price": price,
            "volume": int(f["volume"]),
            "min_volume": min_volume,
            "max_volume": max_volume,
        })
    if len(rows) != len(fills):
        return 0, ["执行集行数校验失败"]
    # Windows 中文版 VeighNa Studio 的 widget.load_csv 用 open() 默认编码（GBK/cp936）读取，
    # UTF-8 中文会 UnicodeDecodeError；统一按 GBK 写出（本策略枚举值多/空/开/平昨均在 GBK 内）。
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="gbk") as fp:
        writer = _csv.DictWriter(fp, fieldnames=ALGO_CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return len(rows), skipped


def update_contracts(runner_config: dict, strategy_config: dict, notify: bool = True) -> int:
    """用 rqdatac 主力规则生成 889/888 → live 合约映射文件。

    映射有变动且变动品种当前有非零目标持仓时，推送换月预警；
    正式执行单由盘前模式按最新适用账本合成。
    """
    rqdatac = init_rqdata()

    out_path = DEPLOY_ROOT / runner_config["live_contracts_path"]
    old_contracts: dict = {}
    old_live: dict = {}
    if out_path.exists():
        try:
            old_payload = json.loads(out_path.read_text(encoding="utf-8"))
            old_contracts = old_payload.get("contracts", {})
            old_live = {s: c.get("live_vt_symbol") for s, c in old_contracts.items()}
        except Exception as e:
            logger.warning("读取旧 live_contracts 失败（视为无旧映射）: %s", e)

    contracts: dict = {}
    failed: list = []
    for vt_symbol in strategy_config["vt_symbols"]:
        m = CONTINUOUS_RE.match(vt_symbol)
        if not m:
            logger.error("无法解析连续合约代码: %s", vt_symbol)
            failed.append(vt_symbol)
            continue
        root, exchange = m.groups()
        continuous_code = vt_symbol.split(".")[0]
        try:
            dom = rqdatac.futures.get_dominant(root, rank=1)
            if dom is None:
                raise ValueError("get_dominant 返回 None")
            if hasattr(dom, "iloc"):
                dom = dom.iloc[-1]
            live_symbol = str(dom)
        except Exception as e:
            logger.error("查询主力合约失败: %s | %s", root, e)
            failed.append(vt_symbol)
            old_entry = old_contracts.get(vt_symbol)
            if old_entry and old_entry.get("live_vt_symbol"):
                contracts[vt_symbol] = dict(old_entry)
                logger.warning("保留旧完整映射: %s -> %s", vt_symbol, old_entry["live_vt_symbol"])
            continue
        contracts[vt_symbol] = {
            "root": root,
            "exchange": exchange,
            "continuous_code": continuous_code,
            "live_symbol": live_symbol,
            "live_vt_symbol": f"{live_symbol}.{exchange}",
        }
        logger.info("%s -> %s", vt_symbol, contracts[vt_symbol]["live_vt_symbol"])

    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "source": "rqdatac futures.get_dominant(rank=1)",
        "failed_symbols": failed,
        "contracts": contracts,
    }
    with open(out_path, "w") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    logger.info("已写入 %s（%d 项，失败 %d 项）", out_path, len(contracts), len(failed))

    _notify_rolls(runner_config, old_live, contracts, notify)
    return 1 if failed else 0


def _notify_rolls(runner_config: dict, old_live: dict, new_contracts: dict, notify: bool) -> None:
    """对比新旧映射，对"换月且有持仓"的品种推送非订单预警。"""
    changed = {
        s: (old, c["live_vt_symbol"])
        for s, c in new_contracts.items()
        if (old := old_live.get(s)) and old != c["live_vt_symbol"]
    }
    if not changed:
        logger.info("映射无变动，无需移仓提醒")
        return
    logger.info("映射变动 %d 项: %s", len(changed),
                {s: f"{o}->{n}" for s, (o, n) in changed.items()})

    # 最新目标手数（date <= 今日的最新可读账本）
    log_dir = DEPLOY_ROOT / runner_config["log_dir"]
    doc, ledger_path = load_latest_target_ledger(log_dir, datetime.now().date())
    if doc is None:
        logger.warning("换月预警无法读取适用 target 账本（%s），不能判断持仓，取消本次预警", log_dir)
        return
    try:
        targets = {t["continuous"]: t["target_lots"] for t in doc.get("targets", [])}
    except Exception as e:
        logger.warning("换月预警 target 账本 targets 无法解析: %s | %s", ledger_path, e)
        return
    logger.info("换月预警使用账本: %s", ledger_path)

    rolls = [(s, old, new, targets.get(s, 0)) for s, (old, new) in sorted(changed.items())]
    with_pos = [r for r in rolls if r[3] != 0]
    logger.info("其中持仓非零需移仓 %d 项: %s", len(with_pos),
                [(s, lots) for s, _, _, lots in with_pos])

    if not notify or not with_pos:
        return
    try:
        sys.path.insert(0, "/root/quant/tracker")
        from notify_telegram_report import send_telegram_message
        lines = [
            f"🔄 <b>{runner_config['account']} 换月移仓预警</b>",
            "⚠️ 预警，正式执行手数以盘前清单/CSV 为准；本提醒不作为交易订单。",
            f"映射变动 {len(changed)} 项，其中 {len(with_pos)} 项有持仓需移仓：",
        ]
        for s, old, new, lots in with_pos:
            side = "多" if lots > 0 else "空"
            lines.append(f"{s}: {old} → {new} | 平旧{side}{abs(lots)}手 + 开新{side}{abs(lots)}手")
        idle = [s for s, _, _, lots in rolls if lots == 0]
        if idle:
            lines.append(f"空仓仅映射切换（无需操作）: {', '.join(s.split('.')[0] for s in idle)}")
        result = send_telegram_message("\n".join(lines))
        if not result.get("ok"):
            logger.warning("移仓提醒发送失败: %s", result)
    except Exception as e:
        logger.warning("移仓提醒发送异常（不影响映射更新）: %s", e)


def load_strategy_class(module_path: str, strategy_name: str = "FuturesCarverMaStrategy"):
    """从策略源码目录加载策略类（只读引用，不复制代码）。

    模块文件按类名驼峰转下划线推导，候选依次为
    {snake}.py（如 FuturesCarverMaStrategy → futures_carver_ma_strategy.py）
    与去掉 Strategy 后缀的 {snake}.py（如 ExampleBasketStrategy → example_basket.py）。
    """
    snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", strategy_name).lower()
    candidates = [snake + ".py"]
    if snake.endswith("_strategy"):
        candidates.append(snake[: -len("_strategy")] + ".py")
    file_path = None
    for cand in candidates:
        p = Path(module_path) / "strategies" / cand
        if p.exists():
            file_path = p
            break
    if file_path is None:
        raise FileNotFoundError(
            f"策略模块未找到: {strategy_name}（候选 {[c for c in candidates]}，目录 {module_path}/strategies）"
        )
    spec = importlib.util.spec_from_file_location(file_path.stem, file_path)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, module_path)
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(module_path)
    return getattr(module, strategy_name)


def determine_end_date(db, vt_symbols: list, arg_date: str | None):
    """回放截止日：--date 指定，或数据库最新交易日（42 合约最后日期的最大值）。"""
    if arg_date:
        return datetime.strptime(arg_date, "%Y-%m-%d").date()
    probe_start = datetime.now() - timedelta(days=15)
    probe_end = datetime.now() + timedelta(days=1)
    last_dates = []
    for vt_symbol in vt_symbols:
        symbol, exch = vt_symbol.split(".")
        bars = db.load_bar_data(symbol, Exchange(exch), Interval.DAILY, probe_start, probe_end)
        if bars:
            last_dates.append(bars[-1].datetime.date())
    if not last_dates:
        raise RuntimeError("数据库近 15 天无任何日线数据")
    return max(last_dates)


def run_paper(runner_config: dict, arg_date: str | None, dry_run: bool,
              preopen: bool = False, notify: bool = True,
              min_volume: int = 1, max_volume: int = 1,
              push_csv_doc: bool = True) -> int:
    strategy_config_path = Path(runner_config["strategy_config_path"])
    with open(strategy_config_path) as f:
        strategy_config = json.load(f)
    vt_symbols = strategy_config["vt_symbols"]

    preopen_started_at = datetime.now()
    preopen_run_id = preopen_started_at.isoformat(timespec="microseconds")
    if preopen:
        status_dir = DEPLOY_ROOT / runner_config["log_dir"] / "algo_orders"
        status_dir.mkdir(parents=True, exist_ok=True)
        running_status = {
            "account": runner_config["account"],
            "signal_date": None,
            "status": "running",
            "n_rows": 0,
            "csv_file": None,
            "errors": ["盘前运行尚未完成"],
            "run_id": preopen_run_id,
            "started_at": preopen_started_at.isoformat(timespec="seconds"),
            "generated_at": preopen_started_at.isoformat(timespec="seconds"),
        }
        status_path = status_dir / f"status_{preopen_started_at.date().isoformat()}.json"
        with open(status_path, "w", encoding="utf-8") as fp:
            json.dump(running_status, fp, indent=2, ensure_ascii=False)
        logger.info("盘前状态已初始化 %s（running）", status_path)

    stale_warn_days = int(runner_config.get("stale_data_warn_days", 5))

    # live 合约映射（执行完整性在盘前合成后统一校验）
    live_payload: dict = {}
    live_map: dict = {}
    live_path = DEPLOY_ROOT / runner_config["live_contracts_path"]
    if live_path.exists():
        with open(live_path) as f:
            live_payload = json.load(f)
        live_map = live_payload.get("contracts", {})
        gen_at = datetime.fromisoformat(live_payload["generated_at"])
        if (datetime.now() - gen_at).days > 7:
            logger.warning("live_contracts.json 生成于 %s（>7 天），建议跑 --update-contracts", gen_at.date())
    else:
        logger.warning("live_contracts.json 缺失（%s），live 映射列将显示 '-'；请跑 --update-contracts", live_path)

    # 截止日
    tmp_db = get_database()
    end_date = determine_end_date(tmp_db, vt_symbols, arg_date)
    logger.info("回放截止交易日: %s", end_date)

    # 正式批处理数据就绪守卫：rq_data 23:00 全量下载耗时 50 分钟~2 小时不等，
    # 与 23:4x 批处理存在竞态；账本一旦滞后，盘前已出执行单无法被账本吸收，
    # 次日盘前会拿旧账本重复出单（2026-11-05 SI 事故）。--date 强制回放与
    # dry-run 不等待。
    data_lag_symbols: list = []
    if not preopen and not dry_run and not arg_date:
        end_date, data_lag_symbols = wait_for_fresh_data(tmp_db, vt_symbols, end_date, runner_config)
        logger.info("数据就绪检查完成，回放截止交易日: %s", end_date)

    stale = (datetime.now().date() - end_date).days > stale_warn_days
    if stale:
        logger.warning("STALE: 数据最新日线 %s 距今超过 %d 个日历日", end_date, stale_warn_days)

    # 盘前模式：rqdatac 直查当日日线注入回放（本地库 23:00 才同步当天）
    extra_bars: dict = {}
    rq_failed: list = []
    if preopen:
        extra_bars, rq_failed = fetch_latest_bars_rqdata(vt_symbols)

    # 构造引擎与策略
    engine = FakeStrategyEngine(strategy_config, end_date, stale_warn_days)
    engine.extra_bars = extra_bars
    strategy_name = strategy_config.get("strategy_name", "FuturesCarverMaStrategy")
    strategy_cls = load_strategy_class(runner_config["strategy_module_path"], strategy_name)

    setting = {k: strategy_config[k] for k in STRATEGY_PARAM_KEYS if k in strategy_config}
    if "capital" not in setting:
        setting["capital"] = strategy_config.get("capital", 10_000_000)
    capital = float(setting["capital"])

    strategy = strategy_cls(engine, strategy_name, vt_symbols, setting)

    # paper 批处理：直接置 trading=True，使 send_order 走模拟成交路径
    strategy.trading = True
    strategy.on_init()
    strategy.on_start()

    # 汇总
    sizes = strategy_config["sizes"]
    rows: list = []
    gross = 0.0
    final_date = engine.current_dt
    for vt_symbol in vt_symbols:
        target = strategy.get_target(vt_symbol)
        bar = engine.last_bars.get(vt_symbol)
        close = bar.close_price if bar else None
        notional = abs(target) * close * sizes[vt_symbol] if close else 0.0
        weight = notional / capital if capital else 0.0
        gross += weight
        live = live_map.get(vt_symbol, {})
        rows.append({
            "continuous": vt_symbol,
            "live_vt_symbol": live.get("live_vt_symbol", "-"),
            "target_lots": target,
            "close": close,
            "notional": round(notional, 2),
            "weight": round(weight, 6),
        })

    nonzero = [r for r in rows if r["target_lots"] != 0]
    final_blotter = [t for t in engine.blotter if t["date"] == (final_date.isoformat() if final_date else None)]

    # 控制台输出
    print("=" * 96)
    print(f"PAPER 目标手数表  account={runner_config['account']}  date={final_date}  capital={capital:,.0f}")
    print("=" * 96)
    print(f"{'continuous':<14}{'live':<14}{'target':>8}{'close':>12}{'notional':>16}{'weight':>9}")
    for r in rows:
        print(f"{r['continuous']:<14}{r['live_vt_symbol']:<14}{r['target_lots']:>8}"
              f"{r['close']:>12}{r['notional']:>16,.0f}{r['weight']:>9.2%}")
    print("-" * 96)
    print(f"非零持仓: {len(nonzero)}/{len(rows)}   gross_exposure={gross:.3f}x   当日模拟成交 {len(final_blotter)} 笔（全程 {len(engine.blotter)} 笔）")
    if stale:
        print(f"*** STALE WARNING: 数据最新日线 {end_date} 距今超过 {stale_warn_days} 个日历日 ***")

    # JSON 日志
    payload = {
        "account": runner_config["account"],
        "date": final_date.isoformat() if final_date else None,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "capital": capital,
        "gross_exposure": round(gross, 6),
        "stale": stale,
        "data_last_dates": {k: v.isoformat() for k, v in engine.data_last_dates.items()},
        "targets": rows,
        "blotter_final_day": final_blotter,
        "blotter_total_fills": len(engine.blotter),
        "current_holdings": strategy.current_holdings,
        "data_lag_symbols": data_lag_symbols,
    }

    # 逐日盈亏账本（正式批处理独占；preopen/dry-run 不写。回放含 warmup，
    # 幂等覆写全段，供 ERC 引擎与回测历史拼接续接）
    if not preopen and not dry_run:
        import csv as _csv
        ledger_csv = DEPLOY_ROOT / runner_config["log_dir"] / "daily_pnl.csv"
        ledger_csv.parent.mkdir(parents=True, exist_ok=True)
        with open(ledger_csv, "w", newline="", encoding="utf-8") as fp:
            writer = _csv.DictWriter(
                fp, fieldnames=["date", "gross_pnl", "commission", "slippage", "net_pnl", "equity"])
            writer.writeheader()
            writer.writerows(engine.pnl_rows)
        logger.info("逐日盈亏账本: %s（%d 天）", ledger_csv, len(engine.pnl_rows))

    if preopen:
        # 盘前模式：合成信号与换月执行清单，不写账本 json（账本归 23:xx 正式批处理）
        today = datetime.now().date()
        missing_current_daily = [
            s for s in vt_symbols if engine.data_last_dates.get(s) != today
        ]
        data_stale = bool(missing_current_daily)
        if data_stale and not is_trading_day_rqdata():
            logger.info("今日非交易日，跳过盘前推送（信号日 %s）", final_date)
            return 0
        pending_notes: list = []
        if missing_current_daily:
            execution_fills = []
            execution_warnings = [
                "当日日线未全部到齐（缺失 "
                + f"{len(missing_current_daily)}/{len(vt_symbols)}："
                + ", ".join(missing_current_daily)
                + "）；已阻断全部盘前执行单"
            ]
        else:
            previous_ledger, ledger_path = load_latest_target_ledger(
                DEPLOY_ROOT / runner_config["log_dir"], final_date,
            )
            if ledger_path:
                logger.info("盘前执行单使用上一账本: %s", ledger_path)
            # 未吸收盘前单对账：账本滞后于盘前信号日时，把其间已成功出单的
            # 盘前执行单并入基准持仓，防止拿旧账本重复出单（2026-11-05 SI 事故）
            pending_warnings: list = []
            if previous_ledger is not None:
                ledger_date = datetime.strptime(previous_ledger["date"], "%Y-%m-%d").date()
                pending, pending_warnings = load_unabsorbed_preopen_positions(
                    DEPLOY_ROOT / runner_config["log_dir"], ledger_date,
                )
                if pending:
                    previous_ledger = apply_pending_to_ledger(previous_ledger, pending)
                    details = ", ".join(
                        f"{c.split('.')[0]} {p['delta']:+d}"
                        for c, p in sorted(pending.items()) if p["delta"]
                    )
                    note = (f"账本 {ledger_date.isoformat()} 滞后，已并入其后的盘前已出单"
                            f"作为对账基准（{details or '净变动 0'}）")
                    pending_notes.append(note)
                    logger.info(note)
            execution_fills, execution_warnings = build_execution_fills(
                final_blotter, rows, previous_ledger, final_date,
            )
            execution_warnings = pending_warnings + execution_warnings
        mapping_failed = live_payload.get("failed_symbols") or []
        if isinstance(mapping_failed, str):
            mapping_failed = [mapping_failed]
        if mapping_failed:
            execution_warnings.append(
                "live_contracts 上次主力更新失败品种: "
                + ", ".join(sorted(str(s) for s in mapping_failed))
                + "；执行映射完整性未确认"
            )
        for warning in execution_warnings:
            logger.warning("%s", warning)
        text = build_preopen_message(
            runner_config["account"], final_date, capital, gross, rows,
            execution_fills, rq_failed, data_stale, execution_warnings,
            pending_notes,
        )
        execution_failed = bool(execution_warnings)
        status_errors: list = list(execution_warnings)
        csv_n_rows = 0
        # vnpy_algotrading BestLimit 算法单 CSV（真实合约 + 真实收盘占位价）
        csv_path = None
        if execution_failed:
            logger.error("执行集存在告警，跳过真实合约价格查询与 CSV 写出")
        elif execution_fills:
            live_vt_symbols: list = []
            for f in execution_fills:
                live = f.get("live_vt_symbol") or live_map.get(f["vt_symbol"], {}).get("live_vt_symbol")
                if live and live not in live_vt_symbols:
                    live_vt_symbols.append(live)
            try:
                live_closes = fetch_live_closes_rqdata(live_vt_symbols)
            except Exception as e:
                execution_failed = True
                logger.error("真实合约价格查询失败: %s", e)
                status_errors.append(f"真实合约价格查询失败: {e}")
                text += f"\n⚠️ 真实合约价格查询失败: {e}"
            else:
                candidate_csv_path = (DEPLOY_ROOT / runner_config["log_dir"] / "algo_orders"
                                      / f"algo_bestlimit_{final_date.isoformat()}.csv")
                n_rows, skipped = write_algo_csv(
                    execution_fills, live_map, live_closes, strategy_config["priceticks"],
                    candidate_csv_path, min_volume, max_volume,
                )
                if skipped or n_rows != len(execution_fills):
                    execution_failed = True
                    errors = list(skipped)
                    if n_rows != len(execution_fills):
                        errors.append(f"CSV 行数 {n_rows}，预期 {len(execution_fills)}")
                    logger.error("算法单执行集不完整: %s", "；".join(errors))
                    status_errors.extend(errors)
                    text += "\n⚠️ " + "；".join(errors)
                else:
                    csv_path = candidate_csv_path
                    csv_n_rows = n_rows
                    logger.info("算法单 CSV 已写入 %s（%d 行）", csv_path, n_rows)
        if execution_failed:
            text += "\n⚠️ 执行集不完整，未生成/推送 CSV，需人工核查"
        # 盘前状态 JSON（merge 与 20:00 商品盈亏统计依据；必须在 notify 前写出）
        # position_deltas：本次已出执行单的逐品种净头寸变动，供次日盘前在账本
        # 滞后时并入对账基准（防重复出单）；仅在 CSV 成功写出（status=ok）时非空
        position_deltas: dict = {}
        if csv_path is not None:
            for f in execution_fills:
                signed = f["volume"] if f["direction"] == "Long" else -f["volume"]
                slot = position_deltas.setdefault(
                    f["vt_symbol"], {"delta": 0, "live_vt_symbol": None})
                slot["delta"] += signed
                if f["offset"] == "Open" and f.get("live_vt_symbol"):
                    slot["live_vt_symbol"] = f["live_vt_symbol"]
        status_payload = {
            "account": runner_config["account"],
            "signal_date": final_date.isoformat() if final_date else None,
            "status": "failed" if execution_failed else ("ok" if csv_path is not None else "no_trade"),
            "n_rows": csv_n_rows,
            "csv_file": csv_path.name if csv_path is not None else None,
            "errors": status_errors,
            "missing_current_daily": missing_current_daily,
            "daily_pnl": engine.pnl_rows[-1] if engine.pnl_rows else None,
            "position_deltas": position_deltas,
            "run_id": preopen_run_id,
            "started_at": preopen_started_at.isoformat(timespec="seconds"),
            "generated_at": datetime.now().isoformat(timespec="seconds"),
        }
        status_dir = DEPLOY_ROOT / runner_config["log_dir"] / "algo_orders"
        status_dir.mkdir(parents=True, exist_ok=True)
        status_name = f"status_{today.isoformat()}.json"
        with open(status_dir / status_name, "w", encoding="utf-8") as fp:
            json.dump(status_payload, fp, indent=2, ensure_ascii=False)
        logger.info("盘前状态已写入 %s（%s）", status_dir / status_name, status_payload["status"])
        notification_failed = False
        if notify and not dry_run:
            sys.path.insert(0, "/root/quant/tracker")
            from notify_telegram_report import send_telegram_message, send_telegram_document
            result = send_telegram_message(text)
            logger.info("盘前交易清单推送: %s", result)
            notification_failed = not result.get("ok")
            if csv_path is not None and push_csv_doc:
                doc_result = send_telegram_document(
                    str(csv_path),
                    f"{runner_config['account']} 算法单 CSV（信号日 {final_date}，BestLimit 最优限价，"
                    f"子单 {min_volume}~{max_volume} 手）"
                    "——vnpy 算法交易面板选 BestLimit 后点【CSV启动】导入；"
                    "挂排队价、跳价自动撤单重挂，收盘前留意监控面板未成交算法")
                logger.info("算法单 CSV 推送: %s", doc_result)
                notification_failed = notification_failed or not doc_result.get("ok")
        else:
            logger.info("盘前模式（不推送）:\n%s", text)
        return 1 if execution_failed or notification_failed else 0
    if not dry_run:
        log_dir = DEPLOY_ROOT / runner_config["log_dir"]
        log_dir.mkdir(parents=True, exist_ok=True)
        out_path = log_dir / f"target_{final_date.isoformat()}.json"
        with open(out_path, "w") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        logger.info("已写入 %s", out_path)
    else:
        logger.info("dry-run：不写 JSON 日志")
    if data_lag_symbols and notify and not dry_run:
        try:
            sys.path.insert(0, "/root/quant/tracker")
            from notify_telegram_report import send_telegram_message
            roots = sorted({s.split(".")[0] for s in data_lag_symbols})
            result = send_telegram_message(
                f"⚠️ <b>{runner_config['account']} 夜批数据滞后</b>\n"
                f"有界等待后仍有 {len(data_lag_symbols)} 个品种日线未入库: "
                f"{', '.join(roots)}\n"
                f"账本按 {final_date} 写入（滞后于最新交易日）；"
                "盘前清单将按「账本+未吸收盘前单」对账防重复出单，"
                "请检查 rq_data 23:00 下载"
            )
            logger.info("数据滞后告警推送: %s", result)
        except Exception as e:
            logger.warning("数据滞后告警发送异常: %s", e)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="vnpy_portfoliostrategy 日度批处理 paper 运行器（PAPER ONLY）")
    parser.add_argument("--config", required=True, help="runner_config.json 路径")
    parser.add_argument("--date", default=None, help="回放截止交易日 YYYY-MM-DD（默认数据库最新）")
    parser.add_argument("--dry-run", action="store_true", help="只打印，不写 JSON 日志")
    parser.add_argument("--update-contracts", action="store_true", help="用 rqdatac 更新主力合约映射后退出")
    parser.add_argument("--preopen", action="store_true",
                        help="盘前模式：rqdatac 注入当日日线，推送盘前交易清单 + 算法单 CSV（不写账本 json）")
    parser.add_argument("--no-notify", action="store_true", help="不发 Telegram 提醒（换月/盘前均适用）")
    parser.add_argument("--no-csv-doc", action="store_true",
                        help="盘前模式只写算法单 CSV 文件与文字清单推送，不单独推送 CSV 文档"
                             "（合并推送由 merge_daily_algo_csvs.py 负责）")
    parser.add_argument("--min-volume", type=int, default=1,
                        help="BestLimit 每笔子单最小手数（默认 1）")
    parser.add_argument("--max-volume", type=int, default=1,
                        help="BestLimit 每笔子单最大手数（默认 1，即不拆单）")
    args = parser.parse_args()

    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = DEPLOY_ROOT / config_path
    with open(config_path) as f:
        runner_config = json.load(f)

    with open(runner_config["strategy_config_path"]) as f:
        strategy_config = json.load(f)

    if args.update_contracts:
        return update_contracts(runner_config, strategy_config, notify=not args.no_notify)
    return run_paper(runner_config, args.date, args.dry_run,
                     preopen=args.preopen, notify=not args.no_notify,
                     min_volume=args.min_volume, max_volume=args.max_volume,
                     push_csv_doc=not args.no_csv_doc)


if __name__ == "__main__":
    sys.exit(main())
