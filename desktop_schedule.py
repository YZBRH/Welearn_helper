"""定时刷课调度器。

设计:不复制任何刷课逻辑,只负责「到点拉起任务」。
- 到开始时间自动调用一次 run,结束后记一次执行
- 到结束时间强制停(stop_event)
- 可选「只刷一次 / 每天重复」
- 状态每次变化都落盘(profile),进程重启后能接着排
- 窗口最小化/关闭到托盘都不影响:这是独立线程,跑在 Flask 进程里
"""
import threading
from datetime import datetime, timedelta
from typing import Callable, Optional


def _parse_hhmm(text: str) -> Optional[tuple]:
    """'21:30' -> (21, 30);容忍 '2130' / '21：30' / 前后空格。"""
    raw = str(text or "").strip().replace("：", ":")
    if not raw:
        return None
    if ":" not in raw and len(raw) in (3, 4):
        raw = raw[:-2] + ":" + raw[-2:]
    try:
        hh, mm = raw.split(":")[:2]
        hh, mm = int(hh), int(mm)
    except (ValueError, TypeError):
        return None
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return hh, mm
    return None


def next_occurrence(start_hhmm: tuple, now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now()
    target = now.replace(hour=start_hhmm[0], minute=start_hhmm[1], second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


class ScheduleSettings:
    def __init__(self, enabled=False, start="", end="", repeat_daily=False,
                 start_kind="units", snapshot=None):
        self.enabled = bool(enabled)
        self.start = start
        self.end = end
        self.repeat_daily = bool(repeat_daily)
        self.start_kind = start_kind or "units"
        self.snapshot = snapshot or {}

    def as_dict(self):
        return {
            "enabled": self.enabled, "start": self.start, "end": self.end,
            "repeatDaily": self.repeat_daily, "startKind": self.start_kind,
            "snapshot": self.snapshot,
        }

    @classmethod
    def from_dict(cls, d):
        d = d or {}
        return cls(d.get("enabled"), d.get("start", ""), d.get("end", ""),
                   d.get("repeatDaily"), d.get("startKind", "units"),
                   d.get("snapshot"))


class Scheduler:
    """一个后台线程,每 5 秒看一次时间。"""

    TICK = 5.0

    def __init__(self, log: Callable[[str], None],
                 launch: Callable[[ScheduleSettings], bool],
                 stop_running: Callable[[], None],
                 is_running: Callable[[], bool],
                 persist: Optional[Callable[[dict], None]] = None):
        self.log = log
        self._launch = launch
        self._stop_running = stop_running
        self._is_running = is_running
        self._persist = persist
        self.settings = ScheduleSettings()
        self._thread: Optional[threading.Thread] = None
        self._wake = threading.Event()
        self._state_lock = threading.Lock()
        self.next_run_at: Optional[datetime] = None
        self.last_fired: Optional[datetime] = None
        self.last_error = ""

    # ------------------------------------------------------------ 控制
    def apply(self, settings: ScheduleSettings) -> str:
        """设置并开始/停止调度。返回给用户看的说明。"""
        with self._state_lock:
            self.settings = settings
        if self._persist:
            self._persist(settings.as_dict())

        if not settings.enabled:
            self.next_run_at = None
            self._wake.set()
            return "定时刷课已关闭"

        st = _parse_hhmm(settings.start)
        if st is None:
            self.next_run_at = None
            return "开始时间格式不对,应为 21:30 这样"
        en = _parse_hhmm(settings.end) if settings.end.strip() else None
        if settings.end.strip() and en is None:
            self.next_run_at = None
            return "结束时间格式不对,应为 23:00 这样"
        if en is not None and en == st:
            self.next_run_at = None
            return "开始和结束时间相同,请改一个"

        self.next_run_at = next_occurrence(st)
        self._ensure_thread()
        self._wake.set()
        tail = f",到 {settings.end} 自动停" if en else ""
        repeat = ",每天重复" if settings.repeat_daily else ",只执行一次"
        return (f"已排定 {settings.start} 开始{tail}{repeat};"
                f"下次触发 {self.next_run_at.strftime('%m-%d %H:%M')}")

    def snapshot(self) -> dict:
        with self._state_lock:
            s = self.settings
        return {
            "enabled": s.enabled, "start": s.start, "end": s.end,
            "repeatDaily": s.repeat_daily, "startKind": s.start_kind,
            "nextRunAt": self.next_run_at.strftime("%Y-%m-%d %H:%M:%S")
            if self.next_run_at else "",
            "lastFired": self.last_fired.strftime("%Y-%m-%d %H:%M:%S")
            if self.last_fired else "",
            "running": self._is_running(),
            "lastError": self.last_error,
        }

    # ------------------------------------------------------------ 线程
    def _ensure_thread(self):
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="welearn-scheduler")
        self._thread.start()

    def _loop(self):
        while True:
            try:
                self._tick()
            except Exception as exc:      # 调度线程不能死
                self.last_error = repr(exc)
                self.log(f"[定时] 调度异常:{exc!r}")
            self._wake.wait(self.TICK)
            self._wake.clear()

    def _tick(self):
        with self._state_lock:
            s = self.settings
        if not s.enabled:
            return

        now = datetime.now()
        st = _parse_hhmm(s.start)
        if st is None:
            return
        en = _parse_hhmm(s.end) if s.end.strip() else None

        # 1) 到点开跑
        if self.next_run_at and now >= self.next_run_at:
            if self._is_running():
                self.log("[定时] 到点了,但已有任务在跑,本轮跳过")
            else:
                self.log(f"[定时] 到达 {s.start},自动开始刷课")
                try:
                    started = self._launch(s)
                except Exception as exc:
                    started = False
                    self.last_error = repr(exc)
                    self.log(f"[定时] 启动失败:{exc!r}")
                if started:
                    self.last_fired = now
                    self.last_error = ""
                else:
                    self.log("[定时] 启动被拒绝(未登录或参数不全),本轮跳过")
            if s.repeat_daily:
                self.next_run_at = next_occurrence(st, now)
                self.log(f"[定时] 下次触发 {self.next_run_at.strftime('%m-%d %H:%M')}")
            else:
                self.next_run_at = None
                with self._state_lock:
                    self.settings.enabled = False     # 单次:跑完就收工
                self._persist and self._persist(self.settings.as_dict())
                self.log("[定时] 单次任务已触发,定时开关自动关闭")

        # 2) 到点强制停
        if en is not None and self._is_running():
            end_at = now.replace(hour=en[0], minute=en[1], second=0, microsecond=0)
            # 结束时间 <= 开始时间(如 23:00 → 01:00)= 跨夜窗口:终点在次日。
            # 判定看"此刻在窗口的哪一侧":还没到今天的开始时刻 → 终点就是今天;
            # 已经过了今天的开始时刻 → 终点是明天。否则 end_at 是当天已过去的点,
            # 一开跑就会被立刻停掉。
            if (en[0], en[1]) <= st and (now.hour, now.minute) >= st:
                end_at += timedelta(days=1)
            if now >= end_at:
                self.log(f"[定时] 到达结束时间 {s.end},自动停止任务")
                self._stop_running()
