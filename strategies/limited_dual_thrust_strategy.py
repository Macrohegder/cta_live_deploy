from datetime import time
from vnpy_ctastrategy import (
    CtaTemplate,
    StopOrder,
    TickData,
    BarData,
    TradeData,
    OrderData,
    BarGenerator,
    ArrayManager,
)


class LimitedDualThrustStrategy(CtaTemplate):
    """"""

    author = "Raymond Hsiao"

    fixed_size = 2
    k1 = 0.4
    k2 = 0.6

    exit_time_type = 1
    exit_hhmm = 0  # 自定义强平时刻（HHMM 整数，如 1120=11:20）：>0 时覆盖 exit_time_type，
                   # 用于错峰退出容量测试。成交落在触发 bar 的下一根 1m bar 开盘，
                   # bar_window>1 时实际成交点由合成 bar 收尾分钟决定（会略晚于 hhmm）。
    need_lock = 1

    trailpercent = 0.5
    range_cap = 2.0
    trade_limit = 2
    daily_loss_limit = 0  # 日内连亏熔断（规则 C）：当日"开局"前 N 个回合全部亏损即当天不再开新仓；
                          # N=daily_loss_limit，0=关闭（默认，行为不变）。当日出现任一非亏损回合后熔断失效。
    range_trigger_pct = 0  # 盘中振幅触发（2026-08-05 商品筛选新增）：当日振幅 (day_high-day_low)/day_open
                           # 达到该百分数（如 2.0 = 2%）后才允许挂新开仓单；0=关闭（默认，行为不变）。
                           # 移动止损与强平逻辑不受影响。
    bar_window = 1  # K线合成周期（分钟，2026-09-24 容量测试新增）：1=原始1m（默认，行为不变）。
                    # 可选 2/3/5（整除60且14:50强平单当日仍有后续bar可成交）；
                    # 10/15/30 等窗口下强平信号落在当日最后一根合成bar，次日才成交，禁止使用。

    short_tp_dd_pct = 0.0  # 深跌日空单定时止盈（2026-10-22 GJD 防护新增）：bar 时间 >= short_tp_hhmm
                         # 且当日跌幅 (day_open - bar.close)/day_open 达到该百分数（如 3.0 = 3%）时，
                         # 持空市价止盈（下一根 bar 开盘成交，同 14:50 强平语义）；
                         # 0=关闭（默认，行为不变）。多单方向不受影响。
    short_tp_hhmm = 1400  # 止盈机制生效的最早时刻（HHMM 整数，如 1400=14:00）
    short_tp_ban_reentry = 1  # 止盈条件满足期间禁止开新空（1=禁止，默认；0=仅止盈持仓、不影响开仓）；
                              # 仅当 short_tp_dd_pct > 0 时有效

    bars = []

    day_open = 0
    day_high = 0
    day_low = 0

    day_range = 0
    long_entry = 0
    short_entry = 0

    exit_time1= time(hour=14, minute=50)
    exit_time2 = time(hour=15, minute=10)

    long_entry_price = 0
    short_entry_price = 0

    intra_trade_high = 0  #日内高价

    intra_trade_low = 0

    daily_consec_losses = 0  # 当日连续亏损回合数（遇盈利/保本清零；日内连亏熔断状态）
    daily_round_count = 0    # 当日已平仓回合数（日内连亏熔断状态）

    parameters = ["k1", "k2", "exit_time_type","exit_hhmm","need_lock","fixed_size","trade_limit","trailpercent","range_cap","daily_loss_limit","range_trigger_pct","bar_window","short_tp_dd_pct","short_tp_hhmm","short_tp_ban_reentry"]
    variables = ["day_open","day_range", "long_entry", "short_entry", "daily_consec_losses", "daily_round_count"]

    def __init__(self, cta_engine, strategy_name, vt_symbol, setting):
        """"""
        super().__init__(cta_engine, strategy_name, vt_symbol, setting)

        self.bg = BarGenerator(self.on_bar, self.bar_window, self.on_xmin_bar)
        self.am = ArrayManager()
        self.bars = []
        self.last_pos = 0
        self.intraday_trades_count = 0 #记录日内多空开仓交易的次数

        # 日内连亏熔断状态跟踪
        self.daily_consec_losses = 0
        self.daily_round_count = 0    # 当日已平仓回合数
        self.round_entry_price = 0.0  # 当前回合开仓成交价
        self.round_direction = 0      # 当前回合方向（1=多，-1=空）
        self.last_cb_pos = 0          # on_trade 间仓位跟踪（不干扰 on_bar 的 last_pos 逻辑）

        if self.exit_hhmm > 0:
            self.exit_time = time(hour=self.exit_hhmm // 100, minute=self.exit_hhmm % 100)
        elif self.exit_time_type == 1:
            self.exit_time = self.exit_time1
        else: self.exit_time = self.exit_time2

        self.short_tp_time = time(hour=self.short_tp_hhmm // 100, minute=self.short_tp_hhmm % 100)

        if self.need_lock:
            self.lock = True
        else: self.lock = False 

    def on_init(self):
        """
        Callback when strategy is inited.
        """
        self.write_log("策略初始化")
        self.load_bar(30)

    def on_start(self):
        """
        Callback when strategy is started.
        """
        self.write_log("策略启动")

    def on_stop(self):
        """
        Callback when strategy is stopped.
        """
        self.write_log("策略停止")

    def on_tick(self, tick: TickData):
        """
        Callback of new tick data update.
        """
        # 规避垃圾数据推送
        t = tick.datetime.time()

        if t < time(9, 0) or t > time(15, 15):
            return
            
        self.bg.update_tick(tick)

    def on_bar(self, bar: BarData):
        """
        Callback of new bar data update.
        """
        self.bg.update_bar(bar)

    def on_xmin_bar(self, bar: BarData):
        """
        bar_window 分钟合成K线回调（bar_window=1 时等同原 1m on_bar）。
        """
        self.cancel_all()

        self.bars.append(bar)
        if len(self.bars) <= 2:
            return
        else:
            self.bars.pop(0)
        last_bar = self.bars[-2]

        if last_bar.datetime.date() != bar.datetime.date():
            if self.day_high:
                self.day_range = self.day_high - self.day_low
                self.day_range = min(self.range_cap/100 * self.day_low, self.day_range)
                
                self.long_entry = bar.open_price + self.k1 * self.day_range
                self.short_entry = bar.open_price - self.k2 * self.day_range

            self.day_open = bar.open_price
            self.day_high = bar.high_price
            self.day_low = bar.low_price
            self.intraday_trades_count = 0
            # 日内连亏熔断：新交易日重置连亏计数与回合状态
            self.daily_consec_losses = 0
            self.daily_round_count = 0
            self.round_entry_price = 0.0
            self.round_direction = 0

        else:
            self.day_high = max(self.day_high, bar.high_price)
            self.day_low = min(self.day_low, bar.low_price)

        if not self.day_range:
            return

        # 深跌日空单防护（GJD）：条件满足期间 -> 持空市价止盈 + 禁开新空（多单不受影响）
        gjd_active = (self.short_tp_dd_pct > 0
                      and bar.datetime.time() >= self.short_tp_time
                      and self.day_open > 0
                      and (self.day_open - bar.close_price) >= self.short_tp_dd_pct / 100 * self.day_open)

        if   bar.datetime.time() < self.exit_time:
            if self.pos == 0:
                self.intra_trade_low = bar.low_price

                self.intra_trade_high = bar.high_price

                # 日内连亏熔断（规则 C）：当天前 daily_loss_limit 个回合全部亏损后，
                # 当天不再挂新开仓单；中途出现盈利/保本回合则当天永不触发。
                # （已有持仓的移动止损与 14:50 强平逻辑不受影响）
                cb_blocked = (self.daily_loss_limit > 0
                              and self.daily_round_count >= self.daily_loss_limit
                              and self.daily_consec_losses >= self.daily_round_count)

                # 盘中振幅触发：当日振幅未达阈值时不挂新开仓单（已有持仓的止损/强平不受影响）
                range_ok = (self.range_trigger_pct <= 0
                            or (self.day_open > 0
                                and (self.day_high - self.day_low) >= self.range_trigger_pct / 100 * self.day_open))

                if self.intraday_trades_count <= self.trade_limit and not cb_blocked and range_ok:
                    if bar.close_price > self.day_open:
                        self.long_entry_price = max(self.day_high,self.long_entry)

                        self.buy(self.long_entry_price, self.fixed_size, stop=True, lock=self.lock)

                    elif not (gjd_active and self.short_tp_ban_reentry):
                        self.short_entry_price = min(self.day_low,self.short_entry)

                        self.short(self.short_entry_price,
                                    self.fixed_size, stop=True, lock=self.lock)

            elif self.pos > 0:
                self.intra_trade_high = max(self.intra_trade_high, bar.high_price)

                long_stop = self.intra_trade_high * (1 - self.trailpercent / 100)

                self.sell(long_stop, abs(self.pos), stop=True, lock=self.lock)


            elif self.pos < 0:
                if gjd_active:
                    # 深跌日定时止盈：市价平空（下一根 bar 开盘成交，同强平语义），优先于移动止损
                    self.cover(bar.close_price * 1.01, abs(self.pos), lock=self.lock)
                    self.write_log(
                        f"[深跌止盈] 当日跌幅 {(self.day_open - bar.close_price) / self.day_open:.2%} "
                        f">= {self.short_tp_dd_pct}%，{bar.datetime.strftime('%H:%M')} 平空 {abs(self.pos)} 手"
                    )
                else:
                    self.intra_trade_low = min(self.intra_trade_low, bar.low_price)

                    short_stop = self.intra_trade_low * (1 + self.trailpercent / 100)

                    self.cover(short_stop, abs(self.pos), stop=True, lock=self.lock)
            
            # 如果上一个bar的仓位是0，那么记录交易一次
            if  self.last_pos != self.pos:
                self.intraday_trades_count +=1
            
            self.last_pos = self.pos # 记录最新仓位，作为下一个bar的仓位参考

        else:
            if self.pos > 0:
                self.sell(bar.close_price * 0.99, abs(self.pos), lock=self.lock)
            elif self.pos < 0:
                self.cover(bar.close_price * 1.01, abs(self.pos), lock=self.lock)

        self.put_event()
        

    def on_order(self, order: OrderData):
        """
        Callback of new order data update.
        """
        pass

    def on_trade(self, trade: TradeData):
        """
        Callback of new trade data update.

        日内连亏熔断（规则 C）的回合跟踪（仅当 daily_loss_limit > 0 时影响下单，
        跟踪本身不改变任何行为）：
        - 空仓 -> 持仓：回合开启，记录开仓成交价与方向
        - 持仓 -> 空仓：回合结束，daily_round_count +1，并按方向判定盈亏
          （多头 exit<entry 为亏，空头 exit>entry 为亏）；亏损则连亏计数 +1，
          盈利/保本则连亏计数清零
        - 熔断判定在 on_bar：daily_round_count >= daily_loss_limit 且
          daily_consec_losses >= daily_round_count，即「当天前 N 个回合全部亏损」
          （consec 遇盈利清零，因此中途出现的连亏不会触发，与规则 C 对齐）
        """
        prev_pos = self.last_cb_pos
        new_pos = self.pos

        if prev_pos == 0 and new_pos != 0:
            self.round_entry_price = trade.price
            self.round_direction = 1 if new_pos > 0 else -1
        elif prev_pos != 0 and new_pos == 0 and self.round_entry_price > 0:
            self.daily_round_count += 1
            is_loss = (
                (self.round_direction > 0 and trade.price < self.round_entry_price)
                or (self.round_direction < 0 and trade.price > self.round_entry_price)
            )
            if is_loss:
                self.daily_consec_losses += 1
                self.write_log(
                    f"[连亏熔断] 回合亏损（{self.round_direction * (trade.price - self.round_entry_price):.2f} 点），"
                    f"当日第 {self.daily_round_count} 回合，开局连亏 {self.daily_consec_losses}/{self.daily_loss_limit}"
                )
            else:
                self.daily_consec_losses = 0

        self.last_cb_pos = self.pos
        self.put_event()
        

    def on_stop_order(self, stop_order: StopOrder):
        """
        Callback of stop order update.
        """
        pass
