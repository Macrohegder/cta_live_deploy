from datetime import time, timedelta

from vnpy.trader.object import BarData, TickData, TradeData
from vnpy_ctastrategy import BarGenerator, CtaTemplate


RANGE_FULL = 0
RANGE_DAY = 1
RANGE_NIGHT = 2
TRADE_ALL = 0
TRADE_DAY = 1
TRADE_NIGHT = 2

DAY_SESSIONS = (
    (time(9, 0), time(10, 14)),
    (time(10, 30), time(11, 29)),
    (time(13, 30), time(14, 59)),
)
INDEX_DAY_SESSIONS = (
    (time(9, 30), time(11, 29)),
    (time(13, 0), time(14, 59)),
)
INDEX_DAY_PRODUCTS = frozenset({"IF", "IC", "IH", "IM"})
NIGHT_SESSION_2300_PRODUCTS = frozenset({"P", "PP", "EB", "L", "FU", "OP", "PR", "SO", "CM"})
NIGHT_SESSION_0100_PRODUCTS = frozenset({"CU", "AL", "ZN", "PB", "NI", "SN", "SS", "AO", "BC", "AD"})


def product_from_vt_symbol(vt_symbol) -> str:
    symbol = str(vt_symbol or "").split(".", 1)[0]
    return "".join(char for char in symbol if char.isalpha()).upper()


def is_commodity_day_session(dt) -> bool:
    current = dt.time()
    return any(start <= current <= end for start, end in DAY_SESSIONS)


def is_commodity_night_session(dt, vt_symbol=None) -> bool:
    current = dt.time()
    if current < time(21, 0) and current > time(2, 29):
        return False
    product = product_from_vt_symbol(vt_symbol)
    if product in NIGHT_SESSION_2300_PRODUCTS:
        return time(21, 0) <= current < time(23, 0)
    if product in NIGHT_SESSION_0100_PRODUCTS:
        return current >= time(21, 0) or current <= time(0, 59)
    return True


def is_index_day_product(vt_symbol) -> bool:
    return product_from_vt_symbol(vt_symbol) in INDEX_DAY_PRODUCTS


def commodity_session_kind(dt, vt_symbol=None):
    if is_index_day_product(vt_symbol):
        current = dt.time()
        if any(start <= current <= end for start, end in INDEX_DAY_SESSIONS):
            return "day"
        return None
    if is_commodity_day_session(dt):
        return "day"
    if is_commodity_night_session(dt, vt_symbol):
        return "night"
    return None


def night_session_key(dt):
    if dt.time() <= time(2, 29):
        return (dt - timedelta(days=1)).date()
    return dt.date()


def night_elapsed_minutes(dt) -> int:
    current = dt.time()
    minutes = current.hour * 60 + current.minute
    if current >= time(21, 0):
        return minutes - 21 * 60
    return 180 + minutes


def hhmm_to_time(value: int) -> time:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"HHMM 必须为整数: {value!r}")
    hour, minute = value // 100, value % 100
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        raise ValueError(f"无效 HHMM: {value}")
    return time(hour=hour, minute=minute)


def night_hhmm_to_elapsed(value: int) -> int:
    exit_time = hhmm_to_time(value)
    if exit_time >= time(21, 0):
        return exit_time.hour * 60 + exit_time.minute - 21 * 60
    elapsed = 180 + exit_time.hour * 60 + exit_time.minute
    if elapsed > 329:
        raise ValueError(f"夜盘强平时间必须在 21:00~02:29 内: {value}")
    return elapsed


class CompletedSessionRangeTracker:
    def __init__(self, vt_symbol=None):
        self.vt_symbol = vt_symbol
        self.active_kind = None
        self.active_key = None
        self.active_high = 0.0
        self.active_low = 0.0
        self.completed = {"full": None, "day": None, "night": None}
        self.pending_night = None

    def update(self, bar: BarData):
        kind = commodity_session_kind(bar.datetime, self.vt_symbol)
        if kind is None:
            return

        key = night_session_key(bar.datetime) if kind == "night" else bar.datetime.date()
        if kind != self.active_kind or key != self.active_key:
            self._complete_active(kind)
            self.active_kind = kind
            self.active_key = key
            self.active_high = bar.high_price
            self.active_low = bar.low_price
        else:
            self.active_high = max(self.active_high, bar.high_price)
            self.active_low = min(self.active_low, bar.low_price)

    def _complete_active(self, next_kind):
        if self.active_kind is None:
            return

        current = (self.active_high, self.active_low)
        previous_kind = self.active_kind
        self.completed[previous_kind] = current

        if previous_kind == "night":
            self.pending_night = current
            if next_kind == "night":
                self.completed["full"] = None
            return

        if self.pending_night is None:
            self.completed["full"] = None
        else:
            night_high, night_low = self.pending_night
            day_high, day_low = current
            self.completed["full"] = (
                max(night_high, day_high),
                min(night_low, day_low),
            )
        self.pending_night = None

    def get(self, range_session: int):
        name = {RANGE_FULL: "full", RANGE_DAY: "day", RANGE_NIGHT: "night"}[range_session]
        return self.completed[name]


class CrossSessionLimitedDualThrustStrategy(CtaTemplate):
    author = "Quant"

    k1 = 0.4
    k2 = 0.6
    fixed_size = 1
    trailpercent = 0.5
    range_cap = 2.0
    need_lock = 0
    range_session = RANGE_FULL
    trade_session = TRADE_ALL
    day_exit_hhmm = 1450
    night_exit_hhmm = 220
    trade_limit = 30

    session_aligned_window = True
    audit_session_mode = "day_night"
    audit_session_param = "trade_session"
    audit_session_mode_map = {
        TRADE_ALL: "day_night",
        TRADE_DAY: "day",
        TRADE_NIGHT: "night",
    }
    parameters = [
        "k1", "k2", "fixed_size", "trailpercent", "range_cap",
        "need_lock", "range_session", "trade_session",
        "day_exit_hhmm", "night_exit_hhmm",
    ]
    variables = [
        "day_open", "day_range", "long_entry", "short_entry",
        "intraday_trades_count", "active_session_kind",
    ]

    def __init__(self, cta_engine, strategy_name, vt_symbol, setting):
        super().__init__(cta_engine, strategy_name, vt_symbol, setting)

        if self.range_session not in (RANGE_FULL, RANGE_DAY, RANGE_NIGHT):
            raise ValueError(f"未知 range_session: {self.range_session}")
        if self.trade_session not in (TRADE_ALL, TRADE_DAY, TRADE_NIGHT):
            raise ValueError(f"未知 trade_session: {self.trade_session}")
        if isinstance(self.fixed_size, bool) or not isinstance(self.fixed_size, int) or self.fixed_size <= 0:
            raise ValueError(f"fixed_size 必须为正整数: {self.fixed_size}")

        self.day_exit_time = hhmm_to_time(self.day_exit_hhmm)
        if not time(9, 0) <= self.day_exit_time <= time(14, 59):
            raise ValueError(f"日盘强平时间必须在 09:00~14:59 内: {self.day_exit_hhmm}")
        self.night_exit_elapsed = night_hhmm_to_elapsed(self.night_exit_hhmm)

        self.lock = bool(self.need_lock)
        self.bg = BarGenerator(self._process_bar)
        self.range_tracker = CompletedSessionRangeTracker(vt_symbol)

        self.active_session_kind = None
        self.active_session_key = None
        self.day_open = 0.0
        self.session_high = 0.0
        self.session_low = 0.0
        self.day_range = 0.0
        self.long_entry = 0.0
        self.short_entry = 0.0
        self.long_entry_price = 0.0
        self.short_entry_price = 0.0
        self.intra_trade_high = 0.0
        self.intra_trade_low = 0.0
        self.intraday_trades_count = 0
        self.last_pos = 0

    def on_init(self):
        self.write_log("策略初始化")
        self.load_bar(30)

    def on_start(self):
        self.write_log("策略启动")

    def on_stop(self):
        self.write_log("策略停止")

    def on_bar(self, bar: BarData):
        if commodity_session_kind(bar.datetime, self.vt_symbol) is None:
            return
        self._process_bar(bar)

    def on_tick(self, tick: TickData):
        if commodity_session_kind(tick.datetime, self.vt_symbol) is None:
            return
        self.bg.update_tick(tick)

    def _start_or_update_session(self, bar: BarData, kind: str):
        key = night_session_key(bar.datetime) if kind == "night" else bar.datetime.date()
        if kind == self.active_session_kind and key == self.active_session_key:
            self.session_high = max(self.session_high, bar.high_price)
            self.session_low = min(self.session_low, bar.low_price)
            return

        self.active_session_kind = kind
        self.active_session_key = key
        self.intraday_trades_count = 0
        self.day_open = bar.open_price
        self.session_high = bar.high_price
        self.session_low = bar.low_price
        self.intra_trade_high = bar.high_price
        self.intra_trade_low = bar.low_price

        completed = self.range_tracker.get(self.range_session)
        self.day_range = 0.0
        self.long_entry = 0.0
        self.short_entry = 0.0
        if completed is not None:
            range_high, range_low = completed
            if range_high >= range_low and range_low > 0:
                self.day_range = min(
                    range_high - range_low,
                    self.range_cap / 100 * range_low,
                )
                self.long_entry = bar.open_price + self.k1 * self.day_range
                self.short_entry = bar.open_price - self.k2 * self.day_range

        self.write_log(
            f"[{bar.datetime}] {kind} range={self.day_range:.4f}, "
            f"long={self.long_entry:.2f}, short={self.short_entry:.2f}"
        )

    def _is_before_exit_time(self, kind: str, dt) -> bool:
        if kind == "day":
            return dt.time() < self.day_exit_time
        return night_elapsed_minutes(dt) < self.night_exit_elapsed

    def _entries_allowed(self, kind: str) -> bool:
        if self.trade_session == TRADE_DAY:
            return kind == "day"
        if self.trade_session == TRADE_NIGHT:
            return kind == "night"
        return True

    def _process_bar(self, bar: BarData):
        self.cancel_all()
        self.range_tracker.update(bar)
        kind = commodity_session_kind(bar.datetime, self.vt_symbol)
        self._start_or_update_session(bar, kind)

        if not self._is_before_exit_time(kind, bar.datetime):
            if self.pos > 0:
                self.sell(bar.close_price * 0.99, abs(self.pos), lock=self.lock)
            elif self.pos < 0:
                self.cover(bar.close_price * 1.01, abs(self.pos), lock=self.lock)
            self.put_event()
            return

        if self.pos > 0:
            self.intra_trade_high = max(self.intra_trade_high, bar.high_price)
            long_stop = self.intra_trade_high * (1 - self.trailpercent / 100)
            self.sell(long_stop, abs(self.pos), stop=True, lock=self.lock)
        elif self.pos < 0:
            self.intra_trade_low = min(self.intra_trade_low, bar.low_price)
            short_stop = self.intra_trade_low * (1 + self.trailpercent / 100)
            self.cover(short_stop, abs(self.pos), stop=True, lock=self.lock)
        elif self._entries_allowed(kind) and self.day_range > 0:
            self.intra_trade_high = self.session_high
            self.intra_trade_low = self.session_low
            if self.intraday_trades_count <= self.trade_limit:
                if bar.close_price > self.day_open:
                    self.long_entry_price = max(self.session_high, self.long_entry)
                    self.buy(self.long_entry_price, self.fixed_size, stop=True, lock=self.lock)
                else:
                    self.short_entry_price = min(self.session_low, self.short_entry)
                    self.short(self.short_entry_price, self.fixed_size, stop=True, lock=self.lock)

        self.put_event()

    def on_trade(self, trade: TradeData):
        if self.last_pos == 0 and self.pos != 0:
            self.intraday_trades_count += 1
        self.last_pos = self.pos
        self.put_event()
