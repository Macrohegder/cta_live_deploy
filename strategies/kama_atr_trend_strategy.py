"""
KAMA + ATR 日内趋势策略（国内股指期货 889 连续合约，15min）
================================================================

来源：Alpha Algo《From the Lab: A Day Trading Trend Model for RTY》（付费文章，
参数为本地推断+优化）。RTY 复现版见 strategy_factory（KamaAtrRtyTrendStrategy），
本文件按国内股指期货任务规格在 cta_developer 重新实现。

规则（15min K 线，由 1m 经 BarGenerator 合成）:
- 趋势方向：close > KAMA(kama_period, kama_fast, kama_slow) 看多，反之看空。
- 入场：close >= KAMA + atr_entry_mult × ATR(atr_period) 做多；
        close <= KAMA - atr_entry_mult × ATR 做空。
  同一时间只持一个方向，fixed_size=1（单位敞口）。
- 出场（先到先出，多头口径，空头镜像）:
  ① 硬止损：close <= 入场价 - atr_stop_mult × 入场时 ATR；
  ② 跟踪止损：close <= 持仓期最高价 - atr_trail_mult × 当期 ATR；
  ③ 日内强平：14:30 起的 15min bar 强制平仓。
- 14:30 起不再开新仓。

日线 KAMA 方向过滤（可选，daily_kama_period=0 关闭）:
- 开启后仅顺日线 KAMA 方向开仓：close > 日线KAMA 才允许多单，
  close < 日线KAMA 才允许空单。
- 日线 KAMA 在 15min bar 上按日界手工递归（不引入额外日线合成器）：
  每日首根 bar 检测日期切换，用上一日最后一根 15min 收盘价更新。

日终强平口径说明：
- 15min window 模式下合成 bar 的时间戳为该组第一根 1m bar 的时刻
  （见 vnpy BarGenerator.update_bar_minute_window），日内最后一根 15min bar
  戳为 14:45（14:59 走完），回测中信号在 bar 收盘发出、下一根 1m bar 成交。
- 因此 14:30 戳的 bar 收盘（14:44）发平仓单，约 14:45 成交，满足"14:55 前
  强制平仓"；若等 14:45 戳的 bar 则要到次日开盘才成交，违背不过夜原则。

费率/滑点/合约乘数/pricetick 由 cta.pipeline.asset_registry 提供
（PipelineRunner 注入回测引擎），策略内禁止硬编码。
"""
from __future__ import annotations

from datetime import time

import numpy as np

from vnpy.trader.object import BarData, TickData, TradeData, OrderData
from vnpy_ctastrategy import (
    CtaTemplate,
    BarGenerator,
    ArrayManager,
    StopOrder,
)


# 日内强平/停止开仓阈值（15min bar 时间戳口径，见模块 docstring）
ENTRY_CUTOFF = time(14, 30)   # 该时刻起的 bar 不再开新仓
FORCE_EXIT = time(14, 30)     # 该时刻起的 bar 强制平仓（≈14:45 成交，14:55 前离场）


class KamaAtrTrendStrategy(CtaTemplate):
    """KAMA 趋势 + ATR 入场/止损的日内趋势策略（IF889/IC889 15min）"""

    author = "Kimi Code (reproduce from Alpha Algo RTY)"

    kama_period = 10
    kama_fast = 2
    kama_slow = 30
    atr_period = 14
    atr_entry_mult = 1.5
    atr_stop_mult = 2.0
    atr_trail_mult = 3.0
    daily_kama_period = 0    # 日线 KAMA 过滤 ER 窗口（交易日），0=关闭过滤
    daily_kama_fast = 2
    daily_kama_slow = 30
    fixed_size = 1

    parameters = [
        "kama_period",
        "kama_fast",
        "kama_slow",
        "atr_period",
        "atr_entry_mult",
        "atr_stop_mult",
        "atr_trail_mult",
        "daily_kama_period",
        "daily_kama_fast",
        "daily_kama_slow",
        "fixed_size",
    ]

    # === 运行变量（UI 可见） ===
    kama_value: float = 0.0
    atr_value: float = 0.0
    entry_price: float = 0.0
    entry_atr: float = 0.0
    trade_extreme: float = 0.0  # 持仓期最高价（多头）/最低价（空头）
    daily_kama_value: float = 0.0

    variables = [
        "kama_value",
        "atr_value",
        "entry_price",
        "entry_atr",
        "trade_extreme",
        "daily_kama_value",
    ]

    # ========== 参数分类 ==========
    # 信号参数：影响开平仓交易信号的生成
    signal_parameters = [
        "kama_period",
        "kama_fast",
        "kama_slow",
        "atr_period",
        "atr_entry_mult",
        "atr_stop_mult",
        "atr_trail_mult",
        "daily_kama_period",
        "daily_kama_fast",
        "daily_kama_slow",
    ]
    # 仓位参数：只影响仓位大小和下单执行方式
    position_parameters = [
        "fixed_size",
    ]

    def __init__(self, cta_engine, strategy_name: str, vt_symbol: str, setting: dict):
        super().__init__(cta_engine, strategy_name, vt_symbol, setting)

        # 从 1m 合成 15min K 线
        self.bg = BarGenerator(self.on_bar, 15, self.on_15min_bar)
        self.am = ArrayManager()

        # KAMA 递归状态
        self.kama_inited = False

        # 日线 KAMA 过滤状态（手工按日界递归，不引入额外日线合成器）
        self.daily_closes: list[float] = []
        self.daily_kama_inited = False
        self._last_bar_date = None
        self._last_bar_close = 0.0

        self.write_log(
            f"[初始化] KamaAtrTrendStrategy @ {vt_symbol}, "
            f"kama=({self.kama_period},{self.kama_fast},{self.kama_slow}), "
            f"atr_period={self.atr_period}, entry={self.atr_entry_mult}, "
            f"stop={self.atr_stop_mult}, trail={self.atr_trail_mult}, "
            f"daily_kama=({self.daily_kama_period},{self.daily_kama_fast},{self.daily_kama_slow}), "
            f"fixed_size={self.fixed_size}"
        )

    def on_init(self):
        # 预热 60 个交易日 1m（≈960 根 15min bar），保证 KAMA/ATR 收敛
        self.write_log("[策略初始化] 加载 60 个交易日 1m 历史预热指标")
        self.load_bar(60)

    def on_start(self):
        self.write_log("[策略启动] KamaAtrTrendStrategy 已启动")
        self.put_event()

    def on_stop(self):
        self.write_log("[策略停止] 策略已停止")

    def on_tick(self, tick: TickData):
        self.bg.update_tick(tick)

    def on_bar(self, bar: BarData):
        # 所有 1m bar 传给 BarGenerator 合成 15min K 线
        self.bg.update_bar(bar)

    def on_15min_bar(self, bar: BarData):
        """15min K 线回调：信号、出场与强平均在此触发"""
        self.cancel_all()

        bar_time = bar.datetime.time()

        # 日内强平：14:30 起的 bar 强制平仓（下一根 1m ≈14:45 成交，14:55 前离场）
        if bar_time >= FORCE_EXIT:
            if self.pos != 0:
                self.write_log(f"[{bar.datetime}] 日内强平, pos={self.pos}")
                if self.pos > 0:
                    self.sell(bar.close_price * 0.995, abs(self.pos))
                else:
                    self.cover(bar.close_price * 1.005, abs(self.pos))
            self._reset_trade_state()
            self.put_event()
            return

        self.am.update_bar(bar)
        if not self.am.inited:
            self.put_event()
            return

        # 日界检测：新交易日首根 bar 用上一日收盘更新日线 KAMA
        bar_date = bar.datetime.date()
        if self._last_bar_date is not None and bar_date != self._last_bar_date:
            self._update_daily_kama(self._last_bar_close)
        self._last_bar_date = bar_date
        self._last_bar_close = bar.close_price

        self._update_kama(bar)
        self.atr_value = self.am.atr(self.atr_period)
        if self.kama_value <= 0 or not self.atr_value or self.atr_value <= 0:
            self.put_event()
            return

        close = bar.close_price

        if self.pos > 0:
            # 多头出场：先到先出（硬止损 / 跟踪止损）
            self.trade_extreme = max(self.trade_extreme, bar.high_price)
            hard_stop = self.entry_price - self.atr_stop_mult * self.entry_atr
            trail_stop = self.trade_extreme - self.atr_trail_mult * self.atr_value
            if close <= hard_stop or close <= trail_stop:
                self.write_log(
                    f"[{bar.datetime}] 多头止损离场, close={close}, "
                    f"hard_stop={hard_stop:.2f}, trail_stop={trail_stop:.2f}"
                )
                self.sell(close * 0.995, abs(self.pos))
                self._reset_trade_state()
        elif self.pos < 0:
            # 空头出场（镜像）
            self.trade_extreme = min(self.trade_extreme, bar.low_price)
            hard_stop = self.entry_price + self.atr_stop_mult * self.entry_atr
            trail_stop = self.trade_extreme + self.atr_trail_mult * self.atr_value
            if close >= hard_stop or close >= trail_stop:
                self.write_log(
                    f"[{bar.datetime}] 空头止损离场, close={close}, "
                    f"hard_stop={hard_stop:.2f}, trail_stop={trail_stop:.2f}"
                )
                self.cover(close * 1.005, abs(self.pos))
                self._reset_trade_state()
        else:
            # 空仓入场：14:30 前才允许开新仓
            if bar_time < ENTRY_CUTOFF:
                # 日线 KAMA 方向过滤（daily_kama_period=0 或未完成递归时不限制）
                allow_long = allow_short = True
                if self.daily_kama_period > 0 and self.daily_kama_inited:
                    allow_long = close > self.daily_kama_value
                    allow_short = close < self.daily_kama_value
                if allow_long and close >= self.kama_value + self.atr_entry_mult * self.atr_value:
                    self.write_log(
                        f"[{bar.datetime}] 做多入场, close={close}, "
                        f"kama={self.kama_value:.2f}, atr={self.atr_value:.2f}"
                    )
                    self.buy(close * 1.005, self.fixed_size)
                    self._init_trade_state(close, bar.high_price)
                elif allow_short and close <= self.kama_value - self.atr_entry_mult * self.atr_value:
                    self.write_log(
                        f"[{bar.datetime}] 做空入场, close={close}, "
                        f"kama={self.kama_value:.2f}, atr={self.atr_value:.2f}"
                    )
                    self.short(close * 0.995, self.fixed_size)
                    self._init_trade_state(close, bar.low_price)

        self.put_event()

    def _update_kama(self, bar: BarData):
        """递归计算 KAMA（参数化 fast/slow，ArrayManager.kama 固定 2/30 不可用）"""
        closes = self.am.close_array
        window = closes[-(self.kama_period + 1):]

        direction = abs(window[-1] - window[0])
        volatility = float(np.abs(np.diff(window)).sum())
        er = direction / volatility if volatility > 0 else 0.0

        fast_sc = 2.0 / (self.kama_fast + 1.0)
        slow_sc = 2.0 / (self.kama_slow + 1.0)
        sc = (er * (fast_sc - slow_sc) + slow_sc) ** 2

        if not self.kama_inited:
            # 以窗口起点价格播种，之后逐 bar 递归（预热期足够收敛）
            self.kama_value = float(window[0])
            self.kama_inited = True
        else:
            self.kama_value = self.kama_value + sc * (bar.close_price - self.kama_value)

    def _update_daily_kama(self, prev_day_close: float):
        """日界处用上一日收盘价递归日线 KAMA（ER 窗口为交易日数）"""
        if self.daily_kama_period <= 0:
            return

        self.daily_closes.append(prev_day_close)
        if len(self.daily_closes) > self.daily_kama_period + 1:
            self.daily_closes.pop(0)
        if len(self.daily_closes) < self.daily_kama_period + 1:
            return

        window = self.daily_closes
        direction = abs(window[-1] - window[0])
        volatility = sum(abs(window[i] - window[i - 1]) for i in range(1, len(window)))
        er = direction / volatility if volatility > 0 else 0.0

        fast_sc = 2.0 / (self.daily_kama_fast + 1.0)
        slow_sc = 2.0 / (self.daily_kama_slow + 1.0)
        sc = (er * (fast_sc - slow_sc) + slow_sc) ** 2

        if not self.daily_kama_inited:
            self.daily_kama_value = float(window[0])
            self.daily_kama_inited = True
        else:
            self.daily_kama_value = self.daily_kama_value + sc * (prev_day_close - self.daily_kama_value)

    def _init_trade_state(self, entry_price: float, extreme: float):
        """开仓后初始化止损跟踪状态"""
        self.entry_price = entry_price
        self.entry_atr = self.atr_value
        self.trade_extreme = extreme

    def _reset_trade_state(self):
        """平仓后清空止损跟踪状态"""
        self.entry_price = 0.0
        self.entry_atr = 0.0
        self.trade_extreme = 0.0

    def on_order(self, order: OrderData):
        pass

    def on_trade(self, trade: TradeData):
        self.put_event()

    def on_stop_order(self, stop_order: StopOrder):
        pass
