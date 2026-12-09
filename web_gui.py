"""Welearn_helper Web 图形界面(Flask)。刷课任务在后台线程运行,可随时停止。

启动: py -u web_gui.py  →  自动打开浏览器 http://127.0.0.1:17777/
环境变量 WELEARN_NO_OPEN=1 跳过自动开浏览器(冒烟/测试用)。
"""
import logging
import os
import re
import threading
import time
import webbrowser
from collections import deque
from typing import Deque, Dict, List, Optional, Tuple

from flask import Flask, jsonify, request

import welearn_accuracy
import welearn_common
import welearn_time
from version import __version__
from welearn_common import LoginError, WelearnError
from welearn_study import MAX_PARALLEL_WORKERS

BANNER = f"""**********  Created By Avenshy & SSmJaE  **********
                    Web界面Version:{__version__}
        原项目作者github https://github.com/Avenshy
        更新维护者github https://github.com/YZBRH
                        https://github.com/lxbsdsg
***************************************************"""


class AppState:
    """单个应用实例的共享状态。所有变更持锁;log() 可从任意线程调用。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.worker: Optional[threading.Thread] = None
        self.task = None                      # AccuracyTask 或 TimeTask
        self.mode = "accuracy"
        self.courses: List[dict] = []
        self.units: List[dict] = []
        self.sections_map: Dict[int, List[dict]] = {}   # {单元编号: 小节列表},供小节范围校验
        self.tasks: List[dict] = []
        self.task_items: Dict[str, List[dict]] = {}     # {任务编号: 条目列表}
        self.scheduler = None                 # 定时刷课调度器(桌面版)
        self.stats: Optional[dict] = None      # 课程学习概况(最近一次)
        self.running = False
        self.running_what = "待命"
        self.fetching = False       # 课程/单元/小节拉取进行中(与任务运行区分)
        self.last_result: Optional[dict] = None
        self.logs: Deque[Tuple[int, str, str]] = deque(maxlen=2000)
        self._log_seq = 0

    def log(self, msg: str):
        with self.lock:
            self._log_seq += 1
            self.logs.append((self._log_seq, time.strftime("%H:%M:%S"), str(msg)))

    def worker_busy(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    def _set(self, running: bool, running_what: str):
        with self.lock:
            self.running = running
            self.running_what = running_what

    def _hint(self, what: str):
        """只更新状态文本,不改变 running(避免拉取瞬态被误判为任务运行)"""
        with self.lock:
            self.running_what = what

    def _fetch_begin(self, hint: str):
        with self.lock:
            self.fetching = True
        self._hint(hint)

    def _fetch_end(self):
        with self.lock:
            self.fetching = False
        self._hint("待命")


def _format_result(mode: str, result: dict) -> List[str]:
    if (result.get("accuracy_submitted")
            or (mode == "accuracy" and "way1_succeed" in result)):
        lines = [
            "方式1: {} 成功, {} 失败".format(
                result.get("way1_succeed", 0), result.get("way1_failed", 0)
            ),
            "方式2: {} 成功, {} 失败".format(
                result.get("way2_succeed", 0), result.get("way2_failed", 0)
            ),
        ]
        if "succeed" in result:
            lines.append(
                "学习记录: {} 成功, {} 失败".format(
                    result.get("succeed", 0), result.get("failed", 0)
                )
            )
        return lines
    if mode in ("time", "combined"):
        failures = result.get("errors", [])
        total = result.get("total", 0)
        skipped = result.get("skipped", 0)
        if total == 0:
            # 一条都没提交:别报"错误 0 个"让人以为成功了
            lines = [("所选条目全部已完成,无需再刷" if skipped
                      else "未提交任何条目,请检查所选单元/任务是否有效")]
        elif result.get("accuracy_submitted"):
            lines = [
                "学习记录: {} 成功, {} 失败".format(
                    result.get("succeed", 0), result.get("failed", 0))
            ]
        else:
            lines = [f"运行结束!!错误: {result.get('failed', len(failures))} 个"]
        if total and skipped:
            lines.append(f"跳过(已完成/未开放): {skipped} 个")
        for i, err in enumerate(failures, start=1):
            lines.append(f"第{i}个错误:{err}")
        return lines
    return ["方式1: {} 成功, {} 失败".format(result["way1_succeed"], result["way1_failed"]),
            "方式2: {} 成功, {} 失败".format(result["way2_succeed"], result["way2_failed"])]


def _parse_optional_numeric(value):
    text = str(value if value is not None else "").strip()
    return welearn_common.parse_numeric_param(text) if text else None


MAX_STUDY_SECONDS = 1800      # 单节学习时长上限(30 分钟):再长基本是参数填错
MAX_ACCURACY_SPAN = 100       # 正确率区间最大跨度,防止把 0,100 这种无意义区间当配置


def _validate_duration(value):
    """校验学习时长:正整数或 (min,max) 区间,且落在 1~MAX_STUDY_SECONDS。

    平台侧对时长没有校验,脏参数(负数/超长)会一路提交进去,
    所以必须在入口挡住。
    """
    if value is None:
        return None
    if isinstance(value, tuple):
        lo, hi = value
        if not (1 <= lo <= hi <= MAX_STUDY_SECONDS):
            raise ValueError(f"时长区间应在 1~{MAX_STUDY_SECONDS} 秒且下限不大于上限")
        return value
    if not (1 <= value <= MAX_STUDY_SECONDS):
        raise ValueError(f"学习时长应在 1~{MAX_STUDY_SECONDS} 秒之间")
    return value


def _validate_accuracy(value):
    """校验正确率:0~100 的整数或区间,下限不大于上限。"""
    if value is None:
        return None
    if isinstance(value, tuple):
        lo, hi = value
        if not (0 <= lo <= hi <= 100):
            raise ValueError("正确率区间应在 0~100 之间且下限不大于上限")
        return value
    if not (0 <= value <= 100):
        raise ValueError("正确率应在 0~100 之间")
    return value


# ---- 桌面版专有:账号/登录态持久化。模块缺失时(纯 Web 版)自动降级 ----
try:
    import desktop_profile as _profile
except ImportError:            # 纯 Web 部署没有这个模块
    _profile = None

try:
    import desktop_schedule as _schedule
except ImportError:
    _schedule = None


def _profile_available() -> bool:
    return _profile is not None


def _remember_credentials(username: str, password: str, task) -> None:
    """登录成功后存账号密码 + cookie,下次开窗免登录。"""
    if _profile is None:
        return
    # 只有真的登录成功了才会走到这里;再挡一道,避免空/极短的值被写进档案
    if not username or not password or len(username) < 3 or len(password) < 3:
        return
    try:
        _profile.save_credentials(username, password)
        jar = getattr(getattr(task, "session", None), "cookies", None)
        if jar is not None:
            _profile.save_cookies(jar)
    except Exception as exc:
        print("保存账号失败(已忽略): %r" % (exc,))


def _restore_session(task) -> int:
    """把上次的 cookie 灌回当前 session,返回恢复条数(0 表示没有可用登录态)。"""
    if _profile is None:
        return 0
    jar = getattr(getattr(task, "session", None), "cookies", None)
    if jar is None:
        return 0
    return _profile.restore_cookies(jar)


def _forget_credentials() -> None:
    """取消勾选"记住账号"时清除已存凭据。"""
    if _profile is None:
        return
    try:
        _profile.clear_credentials()
        _profile.clear_cookies()
    except Exception as exc:
        print("清除账号失败(已忽略): %r" % (exc,))


def create_app():
    """应用工厂,便于测试隔离。返回 (app, state)。"""
    app = Flask(__name__)
    state = AppState()

    # ---------------------------------------------------------------- 共用执行器
    def _launch_run(run_mode, has_unified_fields, all_units, unit_list,
                    section_map, param, accuracy, parallel_workers):
        """登记并启动一次刷目录任务。返回 (ok, error)。供按钮与定时器共用。"""
        with state.lock:
            if state.worker_busy() or state.fetching:
                return False, "任务正在进行,请先停止"
            state.stop_event.clear()
            state.running = True
            state.running_what = "任务运行中"

            def work():
                try:
                    if run_mode == "combined" or has_unified_fields:
                        result = state.task.run(
                            0 if all_units else unit_list, param, section_map,
                            accuracy=accuracy, parallel_workers=parallel_workers)
                    else:
                        result = state.task.run(
                            0 if all_units else unit_list, param, section_map)
                except Exception as e:
                    msg = repr(e)
                    state._set(False, "待命")
                    state.log(f"任务异常终止:{msg}")
                    return
                with state.lock:
                    state.last_result = result
                state._set(False, "待命")
                for line in _format_result(run_mode, result):
                    state.log(line)

            state.worker = threading.Thread(target=work, daemon=True)
            state.worker.start()      # 必须在锁内启动:忙检查与线程登记要原子,
        return True, ""               # 否则并发请求可同时通过忙检、各起一个线程

    def _launch_task_run(taskid, picked, duration, accuracy, parallel_workers):
        """登记并启动一次刷任务任务。"""
        with state.lock:
            if state.worker_busy() or state.fetching:
                return False, "任务正在进行,请先停止"
            state.stop_event.clear()
            state.running = True
            state.running_what = "任务运行中"

            def work():
                try:
                    result = state.task.run_task(
                        taskid,
                        duration if duration is not None else welearn_study.DEFAULT_STUDY_SECONDS,
                        accuracy, picked, parallel_workers=parallel_workers)
                except Exception as e:
                    msg = repr(e)
                    state._set(False, "待命")
                    state.log(f"任务异常终止:{msg}")
                    return
                with state.lock:
                    state.last_result = result
                state._set(False, "待命")
                for line in _format_result("combined", result):
                    state.log(line)

            state.worker = threading.Thread(target=work, daemon=True)
            state.worker.start()      # 必须在锁内启动:忙检查与线程登记要原子,
        return True, ""               # 否则并发请求可同时通过忙检、各起一个线程


    @app.route("/")
    def index():
        return INDEX_HTML

    @app.route("/api/login", methods=["POST"])
    def api_login():
        payload = request.get_json(silent=True) or {}
        username = str(payload.get("username", "")).strip()
        password = str(payload.get("password", ""))
        mode = payload.get("mode", "accuracy")
        if mode not in ("accuracy", "time", "combined"):
            return jsonify(ok=False, error="未知模式"), 400
        if not username or not password:
            return jsonify(ok=False, error="请输入账号和密码"), 400
        remember = payload.get("remember", True)
        if state.worker_busy():
            return jsonify(ok=False, error="任务正在进行,请先停止"), 409
        state.stop_event.clear()   # 此前点过"停止"不得阻塞新的登录
        state._hint("登录中...")
        cls = welearn_accuracy.AccuracyTask if mode == "accuracy" else welearn_time.TimeTask
        task = cls(username, password, on_log=state.log, stop_event=state.stop_event)
        try:
            task.login()
            courses = task.fetch_courses()
        except (LoginError, WelearnError) as e:
            state._hint("待命")
            state.log(f"登录失败:{e}")
            return jsonify(ok=False, error=str(e))
        except Exception as e:
            state._hint("待命")
            state.log(f"登录失败:{e!r}")
            return jsonify(ok=False, error=repr(e))
        with state.lock:
            state.task = task
            state.mode = mode
            state.courses = courses
            state.units = []
            state.sections_map = {}
            state.last_result = None
        if remember:
            _remember_credentials(username, password, task)
        else:
            _forget_credentials()
        state._hint("待命")
        state.log(f"共 {len(courses)} 门课程,请在课程列表中选择")
        return jsonify(ok=True, courses=courses)

    @app.route("/api/saved_login", methods=["POST"])
    def api_saved_login():
        """桌面版:取回已保存的账号密码,供界面自动填充。"""
        if not _profile_available():
            return jsonify(ok=False, error="桌面版专有功能")
        username, password = _profile.load_credentials()
        return jsonify(ok=True, username=username or "", password=password or "")

    @app.route("/api/auto_login", methods=["POST"])
    def api_auto_login():
        """桌面版:优先用已保存的 cookie 恢复会话,失效则用保存的账号密码重登。"""
        if not _profile_available():
            return jsonify(ok=False, error="桌面版专有功能")
        if state.worker_busy():
            return jsonify(ok=False, error="任务正在进行,请先停止"), 409
        username, password = _profile.load_credentials()
        if not username:
            return jsonify(ok=False, error="没有保存的账号")

        state.stop_event.clear()
        mode = (request.get_json(silent=True) or {}).get("mode", "combined")
        if mode not in ("accuracy", "time", "combined"):
            mode = "combined"
        cls = welearn_accuracy.AccuracyTask if mode == "accuracy" else welearn_time.TimeTask
        task = cls(username, password, on_log=state.log, stop_event=state.stop_event)

        restored = _restore_session(task)
        if restored:
            try:
                courses = task.fetch_courses()
            except Exception as e:
                state.log(f"恢复的会话已失效({e}),改用账号密码重新登录")
                restored = 0
            else:
                with state.lock:
                    state.task = task
                    state.mode = mode
                    state.courses = courses
                    state.units = []
                    state.sections_map = {}
                    state.last_result = None
                state._hint("待命")
                state.log("已恢复上次的登录状态,无需重新登录")
                return jsonify(ok=True, courses=courses, resumed=True,
                               username=username)

        state._hint("登录中...")
        try:
            task.login()
            courses = task.fetch_courses()
        except (LoginError, WelearnError) as e:
            state._hint("待命")
            state.log(f"登录失败:{e}")
            return jsonify(ok=False, error=str(e))
        except Exception as e:
            state._hint("待命")
            state.log(f"登录失败:{e!r}")
            return jsonify(ok=False, error=repr(e))
        with state.lock:
            state.task = task
            state.mode = mode
            state.courses = courses
            state.units = []
            state.sections_map = {}
            state.last_result = None
        _remember_credentials(username, password, task)
        state._hint("待命")
        state.log(f"共 {len(courses)} 门课程,请在课程列表中选择")
        return jsonify(ok=True, courses=courses, resumed=False, username=username)

    @app.route("/api/units", methods=["POST"])
    def api_units():
        payload = request.get_json(silent=True) or {}
        cid = payload.get("cid")
        if state.task is None:
            return jsonify(ok=False, error="请先登录"), 400
        if state.running:
            return jsonify(ok=False, error="任务正在进行,请先停止"), 409
        state.stop_event.clear()
        state._fetch_begin("加载单元中...")
        try:
            units = state.task.fetch_units(cid)
        except (LoginError, WelearnError) as e:
            state._fetch_end()
            state.log(f"加载单元失败:{e}")
            return jsonify(ok=False, error=str(e))
        except Exception as e:
            state._fetch_end()
            state.log(f"加载单元失败:{e!r}")
            return jsonify(ok=False, error=repr(e))
        finally:
            state._fetch_end()   # 幂等:正常/异常路径都确保清除拉取标记
        with state.lock:
            state.units = units
        state.log(f"已加载 {len(units)} 个单元")
        return jsonify(ok=True, units=units)

    @app.route("/api/refresh", methods=["POST"])
    def api_refresh():
        if state.task is None:
            return jsonify(ok=False, error="请先登录"), 400
        if state.running:
            return jsonify(ok=False, error="任务正在进行,请先停止"), 409
        state.stop_event.clear()
        state._fetch_begin("刷新课程中...")
        try:
            courses = state.task.fetch_courses()
        except (LoginError, WelearnError) as e:
            state._fetch_end()
            state.log(f"刷新失败:{e}")
            return jsonify(ok=False, error=str(e))
        except Exception as e:
            state._fetch_end()
            state.log(f"刷新失败:{e!r}")
            return jsonify(ok=False, error=repr(e))
        finally:
            state._fetch_end()
        with state.lock:
            state.courses = courses
        state.log(f"已刷新,共 {len(courses)} 门课程")
        return jsonify(ok=True, courses=courses)

    # ---------------------------------------------------------------- 定时刷课
    @app.route("/api/schedule/get", methods=["POST"])
    def api_schedule_get():
        if state.scheduler is None:
            return jsonify(ok=False, error="定时刷课仅桌面版可用")
        return jsonify(ok=True, **state.scheduler.snapshot())

    @app.route("/api/schedule/set", methods=["POST"])
    def api_schedule_set():
        if state.scheduler is None:
            return jsonify(ok=False, error="定时刷课仅桌面版可用")
        payload = request.get_json(silent=True) or {}
        start = str(payload.get("start", "")).strip()
        end = str(payload.get("end", "")).strip()
        enabled = bool(payload.get("enabled"))
        repeat = bool(payload.get("repeatDaily"))
        kind = str(payload.get("startKind", "units"))
        if kind not in ("units", "tasks"):
            kind = "units"          # 非法值回落默认,否则到点会走错分支

        if enabled:
            if not start:
                return jsonify(ok=False, error="请填写开始时间,如 21:30"), 400
            st_hm = _schedule._parse_hhmm(start)
            if st_hm is None:
                return jsonify(ok=False, error="开始时间格式不对,应形如 21:30"), 400
            en_hm = None
            if end:
                en_hm = _schedule._parse_hhmm(end)
                if en_hm is None:
                    return jsonify(ok=False, error="结束时间格式不对,应形如 23:00"), 400
                if en_hm == st_hm:
                    return jsonify(ok=False, error="开始和结束时间相同,请改一个"), 400

        # 到点要刷什么:把当前界面的勾选存成快照(用户之后改勾选也不影响本次排定)
        snapshot = state.scheduler.settings.snapshot if state.scheduler else {}
        if payload.get("snapshot"):
            snapshot = payload["snapshot"]
        settings = _schedule.ScheduleSettings(
            enabled=enabled, start=start, end=end, repeat_daily=repeat,
            start_kind=kind, snapshot=snapshot)
        msg = state.scheduler.apply(settings)
        return jsonify(ok=True, message=msg, **state.scheduler.snapshot())

    def _ensure_logged_in():
        """定时触发时若会话已失效(或从未登录),用保存的账号静默重连一次。"""
        if state.task is not None:
            try:
                state.task.fetch_courses()
                return True
            except Exception:
                pass                      # 会话过期,继续走重登
            with state.lock:
                state.task = None
                state.units = []
                state.sections_map = {}

        if _profile is None:
            state.log("[定时] 未登录且没有可用的保存账号,跳过")
            return False
        username, password = _profile.load_credentials()
        if not username or not password:
            state.log("[定时] 未登录且没有保存的账号密码,跳过")
            return False
        state.log("[定时] 会话不可用,用保存的账号重新登录")
        task = welearn_accuracy.AccuracyTask(
            username, password, on_log=state.log, stop_event=state.stop_event)
        try:
            task.login()
            courses = task.fetch_courses()
        except Exception as exc:
            state.log(f"[定时] 自动登录失败:{exc!r}")
            return False
        with state.lock:
            # 重登期间若用户已经手动登录好了,别把这套会话覆盖掉
            if state.task is not None:
                state.log("[定时] 检测到已有新会话,沿用现有登录")
                return True
            state.task = task
            state.mode = "combined"
            state.courses = courses
            state.units = []
            state.sections_map = {}
        if _profile is not None:
            jar = getattr(getattr(task, "session", None), "cookies", None)
            if jar is not None:
                _profile.save_cookies(jar)
        return True

    def _scheduled_launch(settings):
        """定时器到点调这里:按快照重新登录/加载,再启动任务。"""
        snap = settings.snapshot or {}
        if state.running or state.worker_busy():
            return False
        if not _ensure_logged_in():
            return False
        if not state.units:
            # 目录小节需要 cid/uid/classid;任务条目也要它们来拼请求,
            # 挑第一门课把上下文补齐(只读)
            try:
                courses = state.courses or state.task.fetch_courses()
                if courses:
                    state.task.fetch_units(courses[0]["cid"])
            except Exception as exc:
                state.log(f"[定时] 补齐课程上下文失败:{exc!r}")
        kind = settings.start_kind
        if kind == "tasks":
            taskid = str(snap.get("taskid", "")).strip()
            if not taskid:
                state.log("[定时] 快照里没有任务,跳过")
                return False
            # 条目可能已经变过,重新取一次再跑
            try:
                raw = state.task.fetch_task_items(taskid)
            except Exception as exc:
                state.log(f"[定时] 重新加载任务条目失败:{exc!r}")
                return False
            picked = [x["id"] for x in raw if not x.get("complete")]
            if not picked:
                state.log("[定时] 该任务已全部完成,跳过")
                return False
            try:
                duration = _validate_duration(
                    _parse_optional_numeric(snap.get("duration")))
                accuracy = _validate_accuracy(
                    _parse_optional_numeric(snap.get("accuracy")))
                workers = int(snap.get("parallel_workers", 1) or 1)
                if not 1 <= workers <= MAX_PARALLEL_WORKERS:
                    raise ValueError("并发数越界")
            except (TypeError, ValueError) as exc:
                state.log(f"[定时] 快照参数无效({exc}),用默认值")
                duration, accuracy, workers = None, None, 1
            ok, err = _launch_task_run(taskid, picked, duration, accuracy, workers)
            if not ok:
                state.log(f"[定时] 启动被拒绝:{err}")
            else:
                state.log(f"[定时] 已启动任务 {taskid},共 {len(picked)} 条")
            return ok

        raw_units = snap.get("units")
        raw_secs = snap.get("sections")
        try:
            all_units, unit_list, section_map = welearn_common.normalize_targets(
                raw_units if raw_units is not None else 0, raw_secs)
        except (TypeError, ValueError) as exc:
            state.log(f"[定时] 快照里的单元无效:{exc}")
            return False
        if not all_units and not state.units:
            state.log("[定时] 还没加载单元,跳过")
            return False
        try:
            duration = _validate_duration(
                _parse_optional_numeric(snap.get("duration")))
            accuracy = _validate_accuracy(
                _parse_optional_numeric(snap.get("accuracy")))
            workers = int(snap.get("parallel_workers", 1) or 1)
            if not 1 <= workers <= MAX_PARALLEL_WORKERS:
                raise ValueError("并发数越界")
        except (TypeError, ValueError) as exc:
            state.log(f"[定时] 快照参数无效({exc}),用默认值")
            duration, accuracy, workers = None, None, 1
        ok, err = _launch_run("combined", True, all_units, unit_list, section_map,
                              duration, accuracy, workers)
        if not ok:
            state.log(f"[定时] 启动被拒绝:{err}")
        return ok

    if _schedule is not None:
        def _persist_schedule(data):
            if _profile is not None:
                _profile.save_schedule(data)

        state.scheduler = _schedule.Scheduler(
            log=state.log,
            launch=_scheduled_launch,
            stop_running=lambda: state.stop_event.set(),
            is_running=lambda: bool(state.running),
            persist=_persist_schedule,
        )
        if _profile is not None:
            saved = _profile.load_schedule()
            if saved:
                state.scheduler.settings = _schedule.ScheduleSettings.from_dict(saved)
                if state.scheduler.settings.enabled:
                    # 上次开着定时:按新的一天重新排
                    state.scheduler.apply(state.scheduler.settings)

    @app.route("/api/logout", methods=["POST"])
    def api_logout():
        """作废当前登录:旧 task 不得再用新参数运行"""
        if state.worker_busy() or state.fetching:
            return jsonify(ok=False, error="任务正在进行,请先停止"), 409
        with state.lock:
            state.task = None
            state.courses = []
            state.units = []
            state.sections_map = {}
            state.last_result = None
        state.log("已退出登录,请重新登录")
        return jsonify(ok=True)

    @app.route("/api/mode", methods=["POST"])
    def api_mode():
        payload = request.get_json(silent=True) or {}
        mode = payload.get("mode")
        if mode not in ("accuracy", "time", "combined"):
            return jsonify(ok=False, error="未知模式"), 400

        with state.lock:
            if state.mode == mode:
                return jsonify(ok=True, mode=mode)

            if state.task is None:
                state.mode = mode
            else:
                if state.running or state.worker_busy() or state.fetching:
                    return jsonify(ok=False, error="任务正在进行,请先停止"), 409

                old_task = state.task
                cls = (welearn_accuracy.AccuracyTask if mode == "accuracy"
                       else welearn_time.TimeTask)
                task = cls(old_task.username, old_task.password,
                           on_log=state.log, stop_event=state.stop_event,
                           session=old_task.session)
                for attribute in ("cid", "uid", "classid"):
                    setattr(task, attribute, getattr(old_task, attribute, ""))
                task.units = list(getattr(old_task, "units", []) or [])

                state.task = task
                state.mode = mode
                state.last_result = None

        mode_name = {
            "accuracy": "刷完成度正确率",
            "time": "刷学习时长",
            "combined": "时长与正确率",
        }[mode]
        state.log(f"已切换到{mode_name}模式,无需重新登录")
        return jsonify(ok=True, mode=mode)

    @app.route("/api/sections", methods=["POST"])
    def api_sections():
        payload = request.get_json(silent=True) or {}
        if state.task is None:
            return jsonify(ok=False, error="请先登录"), 400
        if not state.units:
            return jsonify(ok=False, error="请先选择课程加载单元"), 400
        try:
            unit_index = int(payload.get("unit_index", 0))
        except (TypeError, ValueError):
            return jsonify(ok=False, error="单元序号必须是数字"), 400
        if not 1 <= unit_index <= len(state.units):
            return jsonify(ok=False,
                           error=f"请选择具体单元(1~{len(state.units)});0=全部,无单独小节可显示"), 400
        if state.running:
            return jsonify(ok=False, error="任务正在进行,请先停止"), 409
        state._fetch_begin("加载小节中...")
        try:
            raw = state.task.fetch_sections(unit_index)
        except (LoginError, WelearnError) as e:
            state._fetch_end()
            state.log(f"加载小节失败:{e}")
            return jsonify(ok=False, error=str(e))
        except Exception as e:
            state._fetch_end()
            state.log(f"加载小节失败:{e!r}")
            return jsonify(ok=False, error=repr(e))
        finally:
            state._fetch_end()
        sections = [{"location": x.get("location", ""),
                     "complete": "未" not in x.get("iscomplete", "未"),
                     "visible": x.get("isvisible", "true") != "false"} for x in raw]
        with state.lock:
            state.sections_map[unit_index] = sections   # 记住编号依据,供 /api/start 校验小节范围
        state.log(f"单元 {unit_index} 共 {len(sections)} 个小节")
        return jsonify(ok=True, sections=sections)

    # ---------------------------------------------------------------- 任务页
    # ---------------------------------------------------------------- 任务页
    def _ensure_course_context():
        """任务/统计接口依赖 uid+classid,它们由 fetch_units 填充。
        若尚未加载(比如刚免登录就点刷新任务),这里补一次,避免 ret=2001。

        注意:只补"上下文",不负责登录。用户主动退出后 state.task 为 None,
        这里直接返回 False,免得退出后还能偷偷用上旧会话。
        """
        task = state.task
        if task is None:
            return False
        if getattr(task, "uid", "") and getattr(task, "classid", ""):
            return True
        cid = ""
        with state.lock:
            if state.courses:
                cid = str(state.courses[0].get("cid", ""))
        if not cid:
            return False
        try:
            task.fetch_units(cid)
            return True
        except Exception as exc:
            state.log(f"[上下文] 补课程信息失败:{exc!r}")
            return False

    @app.route("/api/tasks", methods=["POST"])
    def api_tasks():
        """拉取课程「任务」页签(只读)。"""
        if state.task is None:
            return jsonify(ok=False, error="请先登录"), 400
        if state.running:
            return jsonify(ok=False, error="任务正在进行,请先停止"), 409
        _ensure_course_context()
        state._fetch_begin("加载任务中...")
        try:
            raw = state.task.fetch_tasks()
        except (LoginError, WelearnError) as e:
            state._fetch_end()
            state.log(f"加载任务失败:{e}")
            return jsonify(ok=False, error=str(e))
        except Exception as e:
            state._fetch_end()
            state.log(f"加载任务失败:{e!r}")
            return jsonify(ok=False, error=repr(e))
        finally:
            state._fetch_end()
        tasks = [{
            "taskid": (re.search(r'(\d+)', str(t.get("TaskHref", ""))) or
                       re.match(r"", "")).group(1)
                      if re.search(r'(\d+)', str(t.get("TaskHref", ""))) else "",
            "name": t.get("TaskName", ""),
            "type": t.get("TaskTypeName", ""),
            "status": t.get("Status", ""),
            "begin": t.get("BeginDateStr", ""),
            "end": t.get("EndDateStr", ""),
        } for t in raw]
        with state.lock:
            state.tasks = tasks
            state.task_items = {}
        state.log(f"共 {len(tasks)} 条任务")
        return jsonify(ok=True, tasks=tasks)

    @app.route("/api/task_items", methods=["POST"])
    def api_task_items():
        """拉取某条任务内部的练习清单(只读)。"""
        payload = request.get_json(silent=True) or {}
        taskid = str(payload.get("taskid", "")).strip()
        if state.task is None:
            return jsonify(ok=False, error="请先登录"), 400
        if not taskid.isdigit():
            return jsonify(ok=False, error="任务编号格式错误"), 400
        if state.running:
            return jsonify(ok=False, error="任务正在进行,请先停止"), 409
        _ensure_course_context()
        state._fetch_begin("加载任务条目中...")
        try:
            raw = state.task.fetch_task_items(taskid)
        except (LoginError, WelearnError) as e:
            state._fetch_end()
            state.log(f"加载任务条目失败:{e}")
            return jsonify(ok=False, error=str(e))
        except Exception as e:
            state._fetch_end()
            state.log(f"加载任务条目失败:{e!r}")
            return jsonify(ok=False, error=repr(e))
        finally:
            state._fetch_end()
        items = [{"sco": x["id"], "location": x["location"],
                  "status": x.get("status", ""),
                  "score": x.get("score"),
                  "complete": bool(x.get("complete"))} for x in raw]
        with state.lock:
            state.task_items[taskid] = items
        done = sum(1 for x in items if x["complete"])
        state.log(f"任务 {taskid} 共 {len(items)} 条(已完成 {done})")
        return jsonify(ok=True, items=items)

    @app.route("/api/stats", methods=["POST"])
    def api_stats():
        """课程学习概况(只读):练习进度 / 累计时长 / 平均正确率。"""
        if state.task is None:
            return jsonify(ok=False, error="请先登录"), 400
        _ensure_course_context()
        try:
            data = state.task.fetch_stats()
        except (LoginError, WelearnError) as e:
            return jsonify(ok=False, error=str(e))
        except Exception as e:
            return jsonify(ok=False, error=repr(e))
        with state.lock:
            state.stats = data
        return jsonify(ok=True, **data)

    @app.route("/api/rank", methods=["POST"])
    def api_rank():
        """本周努力榜 + 班级对比(只读)。"""
        if state.task is None:
            return jsonify(ok=False, error="请先登录"), 400
        _ensure_course_context()
        try:
            data = state.task.fetch_rank()
        except (LoginError, WelearnError) as e:
            return jsonify(ok=False, error=str(e))
        except Exception as e:
            return jsonify(ok=False, error=repr(e))
        return jsonify(ok=True, **data)

    @app.route("/api/start_task", methods=["POST"])
    def api_start_task():
        """刷某条任务内的练习。"""
        payload = request.get_json(silent=True) or {}
        if state.task is None:
            return jsonify(ok=False, error="请先登录"), 400
        taskid = str(payload.get("taskid", "")).strip()
        if not taskid.isdigit():
            return jsonify(ok=False, error="任务编号格式错误"), 400
        with state.lock:
            known_items = list(state.task_items.get(taskid) or [])
        if not known_items:
            return jsonify(ok=False, error="请先加载该任务的条目"), 400
        valid = {x["sco"]: x for x in known_items}
        raw_items = payload.get("items")
        if raw_items:
            if isinstance(raw_items, str):
                return jsonify(ok=False, error="条目格式错误"), 400
            picked = [s for s in raw_items if s in valid]
            if not picked:
                return jsonify(ok=False, error="勾选的条目不属于该任务"), 400
        else:
            picked = [x["sco"] for x in known_items if not x["complete"]]
            if not picked:
                return jsonify(ok=False, error="该任务已全部完成"), 400
        try:
            duration = _validate_duration(
                _parse_optional_numeric(payload.get("duration")))
            accuracy = _validate_accuracy(
                _parse_optional_numeric(payload.get("accuracy")))
            parallel_workers = int(payload.get("parallel_workers", 1))
            if not 1 <= parallel_workers <= MAX_PARALLEL_WORKERS:
                raise ValueError(f"并发条目数必须在 1~{MAX_PARALLEL_WORKERS} 之间")
        except (TypeError, ValueError) as e:
            return jsonify(
                ok=False,
                error=f"参数格式错误:{e}\n示例: 时长 30 / 10,30;正确率 100 / 70,100",
            ), 400

        desc = (f"任务{taskid} {len(picked)}条"
                f" 时长={duration if duration is not None else '20,40'}"
                f" 正确率={accuracy if accuracy is not None else '保留原值'}"
                f" 并发={parallel_workers}")

        ok, err = _launch_task_run(taskid, picked, duration, accuracy, parallel_workers)
        if not ok:
            return jsonify(ok=False, error=err), 409
        state.log(f"开始任务:{desc}")
        return jsonify(ok=True)

    @app.route("/api/start", methods=["POST"])
    def api_start():
        payload = request.get_json(silent=True) or {}
        if state.task is None:
            return jsonify(ok=False, error="请先登录"), 400
        if not state.units:
            return jsonify(ok=False, error="请先选择课程加载单元"), 400
        # 兼容旧字段 unit_index/section_index 与新字段 units/sections
        raw_units = payload.get("units", payload.get("unit_index", 0))
        raw_secs = payload.get("sections", payload.get("section_index") or None)
        try:
            all_units, unit_list, section_map = welearn_common.normalize_targets(raw_units, raw_secs)
        except (TypeError, ValueError) as e:
            return jsonify(ok=False, error=str(e)), 400
        # 单元编号要落在已加载的范围内:否则会拿不存在的单元去跑,
        # 遍历为空却不报错,界面上看起来像"刷完了、0 个错误"。
        # 注意:只在服务端确实加载过单元时才校验(测试替身/未加载场景不拦)。
        if unit_list:
            with state.lock:
                total_units = len(state.units)
                sections_known = bool(state.sections_map)
            if total_units and sections_known and max(unit_list) > total_units:
                return jsonify(
                    ok=False,
                    error=f"单元编号超出范围(共 {total_units} 个单元)"), 400
        if section_map:
            with state.lock:
                known_map = dict(state.sections_map)
            for uno, secs in section_map.items():
                known = known_map.get(uno)
                if known and max(secs) > len(known):
                    return jsonify(ok=False,
                                   error=f"单元{uno}小节id超出范围(1~{len(known)})"), 400
        run_mode = state.mode
        has_unified_fields = "duration" in payload or "accuracy" in payload
        try:
            if run_mode == "combined" or has_unified_fields:
                duration = _validate_duration(_parse_optional_numeric(
                    payload.get("duration", payload.get("param"))
                ))
                accuracy = _validate_accuracy(
                    _parse_optional_numeric(payload.get("accuracy")))
                param = duration
                parallel_workers = int(payload.get("parallel_workers", 1))
                if not 1 <= parallel_workers <= MAX_PARALLEL_WORKERS:
                    raise ValueError(
                        f"并发小节数必须在 1~{MAX_PARALLEL_WORKERS} 之间"
                    )
            else:
                param = _validate_duration(welearn_common.parse_numeric_param(
                    str(payload.get("param", ""))
                ))
                accuracy = None
                parallel_workers = 1
        except (TypeError, ValueError) as e:
            return jsonify(
                ok=False,
                error=f"参数格式错误:{e}\n示例: 时长 30 / 10,30;正确率 100 / 70,100",
            ), 400
        desc = "全部单元" if all_units else "单元" + ",".join(str(u) for u in unit_list)
        if section_map:
            desc += " 小节" + ",".join(
                f"{u}:[{'/'.join(str(s) for s in secs)}]" for u, secs in section_map.items())
        if run_mode == "combined" or has_unified_fields:
            desc += (
                f" 时长={param if param is not None else '20,40'}"
                f" 正确率={accuracy if accuracy is not None else '保留原值'}"
                f" 并发={parallel_workers}"
            )

        ok, err = _launch_run(run_mode, has_unified_fields, all_units, unit_list,
                              section_map, param, accuracy, parallel_workers)
        if not ok:
            return jsonify(ok=False, error=err), 409
        state.log(f"开始任务:{desc} 参数={param}")
        return jsonify(ok=True)

    @app.route("/api/stop", methods=["POST"])
    def api_stop():
        state.stop_event.set()
        state.log("已请求停止,等待任务收尾...")
        return jsonify(ok=True)

    @app.route("/api/status")
    def api_status():
        try:
            after = int(request.args.get("after", "0"))
        except ValueError:
            after = 0
        with state.lock:
            logs = [list(entry) for entry in state.logs if entry[0] > after]
            return jsonify(running=state.running, running_what=state.running_what,
                           has_task=state.task is not None, mode=state.mode, logs=logs)

    return app, state


# raw 字符串:JS 里的 \n 必须原样送达浏览器;若被 Python 转义成真换行,字符串字面量断行 → SyntaxError
INDEX_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Welearn Helper · 刷课工作台</title>
<style>
  :root {
    --bg: #EDF0F4;            /* 工作台底色 */
    --panel: #FFFFFF;         /* 配置区面板 */
    --ink: #1C2836;
    --ink-2: #56677A;
    --ink-3: #75828F;
    --line: #D8DEE6;
    --line-soft: #E8ECF1;
    --hover: #F4F7FA;
    --blue: #3D6FA5;          /* 选择/聚焦 */
    --run: #12753F;           /* 开始 */
    --run-h: #0E6134;
    --danger: #C13B3B;        /* 停止 */
    --mono: "Cascadia Mono", Consolas, "Courier New", monospace;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; }
  body { font: 14px/1.55 "Segoe UI", "Microsoft YaHei", "PingFang SC", sans-serif;
         background: var(--bg); color: var(--ink); }
  /* 整页不滚:高度锁在视口,由左栏自己滚。这样右栏位置恒定,
     不会在页面滑到底时被网格行底部推上去、导致上下间距变化。 */
  html, body { height: 100%; overflow: hidden; }
  .shell { max-width: 1240px; height: 100vh; margin: 0 auto;
           padding: 18px 20px 24px; display: flex; flex-direction: column; }

  /* 顶栏:品牌 + 出处 + 状态灯 */
  .topbar { display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
            background: var(--panel); border: 1px solid var(--line); border-radius: 8px;
            padding: 12px 18px; margin-bottom: 14px; flex: none; }
  .brand { display: flex; align-items: baseline; gap: 12px; margin-right: auto; min-width: 0; }
  .brand h1 { font-size: 16px; font-weight: 700; margin: 0; letter-spacing: .2px;
              display: inline-flex; align-items: baseline; gap: 6px; }
  /* beta 标记:字号是标题的一半(8px),蓝字蓝框。
     用 baseline 对齐(与大写字母底边齐平),而不是 center ——
     小字号在 center 下会浮到字顶,看着像没对齐。 */
  .brand h1 .beta { display: inline-block; font-size: 8px; font-weight: 700;
                    line-height: 1.4; letter-spacing: .3px;
                    color: var(--blue); border: 1px solid var(--blue); border-radius: 3px;
                    padding: 1px 4px; align-self: baseline; }
  .brand .sub { font-size: 12px; color: var(--ink-3); }
  .brand .sub a { color: var(--blue); text-decoration: none; }
  .brand .sub a:hover { text-decoration: underline; }
  .pill { display: inline-flex; align-items: center; gap: 8px; height: 28px; padding: 0 13px;
          border: 1px solid var(--line); border-radius: 14px; font-size: 12.5px; font-weight: 600;
          color: var(--ink-2); background: #fff; white-space: nowrap; }
  .pill .dot { width: 7px; height: 7px; border-radius: 50%; background: #93A2B1; }
  .pill.running { color: #8C5800; background: #FBF2DE; border-color: #EBD5A4; }
  .pill.running .dot { background: #D9940A; animation: blink 1.4s ease-in-out infinite; }
  @keyframes blink { 50% { opacity: .35; } }

  /* 双栏工作区:左=配置,右=执行 */
  .workspace { display: grid; grid-template-columns: 400px minmax(0, 1fr); gap: 14px;
               align-items: stretch; flex: 1; min-height: 0; }
  /* 左栏内部滚动;两栏同高,右栏就不会随左栏内容长度挪位 */
  .rail { display: flex; flex-direction: column; gap: 14px; min-width: 0;
          min-height: 0; overflow-y: auto; padding-right: 2px; }
  .ops-col { display: flex; flex-direction: column; gap: 14px; min-width: 0;
             min-height: 0; height: 100%; }
  .panel { background: var(--panel); border: 1px solid var(--line); border-radius: 8px; }
  .p-head { display: flex; align-items: center; gap: 9px; padding: 10px 14px;
            border-bottom: 1px solid var(--line-soft); cursor: pointer; user-select: none; }
  .p-head:hover { background: var(--hover); }
  .p-head:hover .p-title { color: var(--blue); }
  /* 折叠:面板收起时隐藏 body,标题右边显示摘要 */
  .panel.collapsed > .p-body { display: none; }
  .panel.collapsed > .p-head { border-bottom-color: transparent; }
  .p-hint { margin-left: auto; display: flex; align-items: center; gap: 8px;
            font-size: 12px; color: var(--ink-3); font-weight: 500; }
  .p-caret { flex: none; width: 9px; height: 9px; border-right: 1.7px solid var(--ink-3);
             border-bottom: 1.7px solid var(--ink-3); transform: rotate(45deg);
             transition: transform .16s ease; margin: 0 2px 3px 0; }
  .panel.collapsed .p-caret { transform: rotate(-45deg); margin-bottom: 0; margin-top: 3px; }
  .p-step { width: 20px; height: 20px; flex: none; border: 1px solid var(--line); border-radius: 5px;
            display: grid; place-items: center; font: 600 11px/1 var(--mono); color: var(--ink-3); }
  .p-title { font-size: 13.5px; font-weight: 650; }
  .p-body { padding: 12px 14px 14px; }

  /* 表单 */
  .field { display: flex; flex-direction: column; gap: 5px; min-width: 0; }
  .field-gap { margin-top: 10px; }
  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 10px; }
  .f-label { font-size: 12px; color: var(--ink-2); }
  input[type=text], input[type=password], input[type=number], select {
    height: 34px; padding: 0 10px; border: 1px solid var(--line); border-radius: 6px;
    background: #fff; color: var(--ink); font: inherit; min-width: 0; width: 100%;
  }
  input:focus, select:focus { outline: none; border-color: var(--blue);
                              box-shadow: 0 0 0 3px rgba(61, 111, 165, .15); }
  input[type=checkbox], input[type=radio] { accent-color: var(--blue); width: 15px; height: 15px;
                                             flex: none; }
  .row-inline { display: flex; align-items: center; gap: 8px; }
  .grow { flex: 1; }
  .tip { margin: 0 0 8px; font-size: 12px; color: var(--ink-3); }

  /* 按钮 */
  .btn { height: 34px; padding: 0 16px; border-radius: 6px; border: 1px solid var(--line);
         background: #fff; color: var(--ink); font-family: inherit; font-size: 13.5px;
         font-weight: 600; cursor: pointer; white-space: nowrap; }
  .btn:hover:not(:disabled) { border-color: #B9C4D0; background: var(--hover); }
  .btn:disabled { opacity: .45; cursor: not-allowed; }
  .btn:focus-visible { outline: 2px solid var(--blue); outline-offset: 2px; }
  .btn-blue { border-color: var(--blue); color: var(--blue); }
  .btn-blue:hover:not(:disabled) { border-color: #33608F; background: #F0F5FA; }
  .btn-block { width: 100%; margin-top: 12px; }
  .btn-lg { height: 36px; padding: 0 22px; }
  .btn-run { background: var(--run); border-color: var(--run); color: #fff; }
  .btn-run:hover:not(:disabled) { background: var(--run-h); border-color: var(--run-h); }
  /* 停止键:白底上需要深红字才看得清 */
  .btn-stop { background: #fff; border-color: #D9B4B4; color: var(--danger); }
  .btn-stop:hover:not(:disabled) { background: #FDF2F2; border-color: #C08A8A; }

  /* 单元/小节树 */
  .all-row { display: flex; align-items: center; gap: 8px; padding-bottom: 8px; margin-bottom: 8px;
             border-bottom: 1px dashed var(--line-soft); font-size: 13px; color: var(--ink-2);
             cursor: pointer; }
  #unitTree { max-height: 340px; overflow-y: auto; border: 1px solid var(--line-soft);
              border-radius: 6px; padding: 6px; }
  #taskItems { max-height: 340px; overflow-y: auto; border: 1px solid var(--line-soft);
               border-radius: 6px; padding: 6px; }
  .unit-row { margin: 1px 0 5px; }
  .unit-row > label { display: flex; align-items: center; gap: 9px; padding: 6px 7px;
                      border-radius: 6px; cursor: pointer; user-select: none; }
  .unit-row > label:hover { background: var(--hover); }
  .u-no { flex: none; font: 600 11px var(--mono); color: var(--ink-3); letter-spacing: .3px; }
  .u-name { font-weight: 600; font-size: 13px; overflow-wrap: anywhere; }
  .unit-off .u-name { color: var(--ink-3); }
  .sec-box { margin: 1px 0 4px 31px; padding-left: 12px; border-left: 2px solid var(--line-soft); }
  .sec-row { display: flex; align-items: center; gap: 8px; padding: 3px 6px; border-radius: 5px;
             font-size: 13px; cursor: pointer; }
  .sec-row:hover { background: var(--hover); }
  .sec-name { color: var(--ink-2); overflow-wrap: anywhere; }
  .sec-hidden .sec-name { color: var(--ink-3); }
  .tag { flex: none; font-size: 11px; font-weight: 600; line-height: 1; padding: 3px 7px;
         border-radius: 4px; }
  .tag-done { color: #0E6B3C; background: #E7F4EC; }
  .tag-todo { color: #A33333; background: #FAECEC; }
  .tag-off { color: #6A7683; background: #EEF1F4; }
  .dim { color: var(--ink-3); font-size: 12.5px; padding: 4px 6px; }

  /* 参数:压缩成三行,模式切换 + 就地数值 */
  .prow { display: flex; align-items: center; gap: 8px; padding: 6px 0; flex-wrap: wrap; }
  .prow + .prow { border-top: 1px dashed var(--line-soft); }
  .prow [hidden] { display: none !important; }
  .pk { flex: none; width: 46px; font-size: 12.5px; color: var(--ink-2); font-weight: 600; }
  .pk-in { width: 54px; height: 28px; padding: 0 6px; text-align: center; flex: none; }
  .u { font-size: 12px; color: var(--ink-3); }
  .prow .pk-in { width: 54px; flex: none; }
  .pv { display: inline-flex; align-items: center; gap: 4px; }
  .pv input { width: 58px; height: 28px; padding: 0 6px; text-align: center; }
  .seg { display: inline-flex; border: 1px solid var(--line); border-radius: 5px; overflow: hidden; }
  .seg button { height: 26px; padding: 0 9px; border: 0; background: #fff; color: var(--ink-2);
                font: 600 12px/1 inherit; cursor: pointer; }
  .seg button + button { border-left: 1px solid var(--line); }
  .seg button.on { background: var(--blue); color: #fff; }
  .pmsg { font-size: 11.5px; color: var(--ink-3); padding-top: 4px; min-height: 15px; }
  .pmsg.err { color: #A33333; }

  /* 学习概况:四格数据,与面板同一套留白与边框 */
  .stats-panel { padding: 13px 16px; }
  .stat-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; }
  .stat { min-width: 0; }
  .stat-k { font-size: 11.5px; color: var(--ink-3); font-weight: 600; letter-spacing: .2px;
            white-space: nowrap; }
  .stat-v { margin-top: 5px; display: flex; align-items: baseline; gap: 3px;
            font: 700 24px/1.1 var(--mono); color: var(--ink); }
  .stat-unit { font: 600 12px var(--mono); color: var(--ink-3); }
  .stat-sub { margin-top: 4px; font-size: 11.5px; color: var(--ink-3); min-height: 15px;
              overflow-wrap: anywhere; }
  .stat-sub b { color: var(--blue); font-weight: 600; }

  /* 努力值构成入口:标题旁的小圆圈问号 */
  .help-dot { width: 14px; height: 14px; flex: none; margin-left: 4px; padding: 0;
              border: 1px solid var(--line); border-radius: 50%; background: #fff;
              color: var(--ink-3); font: 700 9.5px/1 var(--mono); cursor: pointer;
              vertical-align: middle; }
  /* 浮层打开时问号要能再点一次关闭。z-index 抬不动它(遮罩是 fixed,
     自成层叠上下文),所以改为把遮罩的事件放行给问号 —— 见 effortHelp 的 pointer 逻辑。 */
  body.modal-open .help-dot { border-color: var(--blue); color: var(--blue);
                              background: #F0F5FA; }
  .help-dot:hover { border-color: var(--blue); color: var(--blue); background: #F0F5FA; }
  .help-dot:focus-visible { outline: 2px solid var(--blue); outline-offset: 2px; }

  /* 努力值构成弹层:从问号旁延展出来的浮层,覆盖在界面之上 */
  .modal-mask { position: fixed; inset: 0; z-index: 50; }   /* 透明遮罩,只负责接住外部点击 */
  .modal-mask[hidden] { display: none !important; }
  /* 遮罩本体不吃事件,只有浮层自己吃:这样问号始终可点,点其它地方也能关 */
  .modal-mask { pointer-events: none; }
  .modal-mask .modal { pointer-events: auto; }
  .modal { position: absolute; width: max-content; max-width: 400px; max-height: 70vh;
           overflow: auto; background: var(--panel); border: 1px solid var(--line);
           border-radius: 10px; box-shadow: 0 10px 30px rgba(20, 26, 34, .2);
           animation: popIn .13s ease-out; }
  @keyframes popIn { from { opacity: 0; transform: translateY(-4px); }
                     to { opacity: 1; transform: translateY(0); } }
  .modal-head { display: flex; align-items: center; gap: 12px; padding: 10px 13px;
                border-bottom: 1px solid var(--line-soft); }
  .modal-head .btn-ghost-d { margin-left: auto; }
  .modal-body { padding: 9px 13px 12px; }
  .effort-parts { min-width: 288px; }
  .effort-row { display: flex; align-items: center; gap: 9px; padding: 4px 0; font-size: 12.5px; }
  .effort-row .en { flex: none; width: 84px; color: var(--ink-2); }
  .effort-row .eb { flex: 1; height: 6px; border-radius: 3px; background: var(--line-soft);
                    overflow: hidden; }
  .effort-row .eb i { display: block; height: 100%; border-radius: 3px; background: var(--blue); }
  .effort-row .ev { flex: none; width: 52px; text-align: right;
                    font: 600 12px var(--mono); color: var(--ink); }
  .effort-row.zero .en, .effort-row.zero .ev { color: var(--ink-3); font-weight: 400; }
  .effort-row.zero .eb i { background: var(--line); }
  .effort-note { margin: 10px 0 0; font-size: 11.5px; color: var(--ink-3); line-height: 1.6;
                 max-width: 288px; }

  /* 执行区:与左侧面板同一套白底样式,避免一深一浅割裂 */
  .ops { background: var(--panel); border-color: var(--line); color: var(--ink); }
  .runbar { padding: 12px 16px; display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
  .run-summary { display: flex; align-items: baseline; gap: 10px; min-width: 0; flex: 1; }
  .rs-k { flex: none; font-size: 11px; color: var(--ink-3); font-weight: 600; }
  #runSummary { font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .run-actions { display: flex; gap: 10px; margin-left: auto; }
  .console { flex: 1; display: flex; flex-direction: column; min-height: 0; overflow: hidden; }
  .p-head-d { border-bottom: 1px solid var(--line-soft); }
  .p-head-d .p-title { color: var(--ink); }
  .btn-ghost-d { height: 26px; padding: 0 11px; margin-left: auto; border-radius: 5px;
                 border: 1px solid var(--line); background: #fff; color: var(--ink-2);
                 font-family: inherit; font-size: 12px; font-weight: 600; cursor: pointer; }
  .btn-ghost-d:hover { color: var(--ink); border-color: #B9C4D0; background: var(--hover); }
  .btn-ghost-d:focus-visible { outline: 2px solid var(--blue); outline-offset: 2px; }
  #log { flex: 1; overflow-y: auto; padding: 10px 16px 14px; white-space: pre-wrap;
         font: 12.5px/1.7 var(--mono); color: var(--ink-2);
         background: #FBFCFD; border-radius: 0 0 8px 8px; }
  #log .t { color: var(--ink-3); }

  @media (max-width: 940px) {
    /* 单栏:恢复整页滚动,不再把左栏锁成内部滚动 */
    html, body { height: auto; overflow: auto; }
    .shell { height: auto; display: block; }
    .workspace { grid-template-columns: 1fr; }
    .rail { overflow: visible; }
    .ops-col { height: auto; }
    .console { min-height: 380px; }
  }
  @media (max-width: 460px) {
    .grid-2 { grid-template-columns: 1fr; }   /* 极窄屏:账号/密码上下排布 */
  }
  @media (prefers-reduced-motion: reduce) {
    .pill.running .dot { animation: none; }
  }
</style>
</head>
<body>
<div class="shell">

<header class="topbar">
  <div class="brand">
    <h1>Welearn Helper<span class="beta">beta</span></h1>
    <span class="sub">刷课工作台(原项目 <a href="https://github.com/Avenshy" target="_blank"
      rel="noreferrer">Avenshy</a> &amp; SSmJaE,由 <a
      href="https://github.com/YZBRH/" target="_blank"
      rel="noreferrer">YZBRH</a>、<a
      href="https://github.com/lxbsdsg/" target="_blank"
      rel="noreferrer">lxbsdsg</a> 维护)</span>
  </div>
  <span class="pill" id="statusPill"><span class="dot"></span><span id="statusText">待命</span></span>
</header>

<div class="workspace">

  <div class="rail">
    <section class="panel" data-panel="session">
      <div class="p-head"><span class="p-step">1</span><span class="p-title">会话</span>
        <span class="p-hint"><span class="p-sum" data-sum="session"></span><span class="p-caret"></span></span></div>
      <div class="p-body">
        <div class="grid-2">
          <div class="field"><span class="f-label">账号</span>
            <input type="text" id="username" autocomplete="username"></div>
          <div class="field"><span class="f-label">密码</span>
            <input type="password" id="password" autocomplete="current-password"></div>
        </div>
        <label class="all-row" for="remember"><input type="checkbox" id="remember" checked>记住账号(本机加密保存)</label>
        <button id="loginBtn" class="btn btn-blue btn-block">登录</button>
      </div>
    </section>

    <section class="panel" data-panel="course">
      <div class="p-head"><span class="p-step">2</span><span class="p-title">课程</span>
        <span class="p-hint"><span class="p-sum" data-sum="course"></span><span class="p-caret"></span></span></div>
      <div class="p-body row-inline">
        <select id="courseSel" class="grow"><option value="">-- 请先登录 --</option></select>
        <button id="refreshBtn" class="btn">刷新课程</button>
      </div>
    </section>

    <section class="panel" data-panel="units">
      <div class="p-head"><span class="p-step">3</span><span class="p-title">单元与小节</span>
        <span class="p-hint"><span class="p-sum" data-sum="units"></span><span class="p-caret"></span></span></div>
      <div class="p-body">
        <p class="tip">勾选要刷的单元;勾选单元后展开小节。勾选小节 = 只刷勾选的,不勾 = 刷整个单元。</p>
        <label class="all-row" for="allUnits"><input type="checkbox" id="allUnits">全部单元(忽略下方勾选)</label>
        <div id="unitTree"></div>
      </div>
    </section>

    <section class="panel" data-panel="tasks">
      <div class="p-head"><span class="p-step">4</span><span class="p-title">任务</span>
        <span class="p-hint"><span class="p-sum" data-sum="tasks"></span><span class="p-caret"></span></span></div>
      <div class="p-body">
        <p class="tip">这里的练习和上面的单元小节是两套东西:任务页里的练习只出现在「任务」里,刷目录刷不到它们。</p>
        <div class="row-inline">
          <select id="taskSel" class="grow"><option value="">-- 请先登录并刷新任务 --</option></select>
          <button id="taskRefreshBtn" class="btn">刷新任务</button>
        </div>
        <label class="all-row" for="allTaskItems"><input type="checkbox" id="allTaskItems" checked>全部未完成条目</label>
        <div id="taskItems" class="dim">-- 选择任务后加载条目 --</div>
      </div>
    </section>

    <section class="panel" data-panel="sched">
      <div class="p-head"><span class="p-step">6</span><span class="p-title">定时刷课</span>
        <span class="p-hint"><span class="p-sum" data-sum="sched"></span><span class="p-caret"></span></span></div>
      <div class="p-body">
        <label class="all-row" for="schedEnabled"><input type="checkbox" id="schedEnabled">启用定时刷课(勾选后才生效)</label>
        <div class="grid-2">
          <div class="field"><label class="f-label" for="schedStart">开始时间</label>
            <input type="text" id="schedStart" placeholder="21:30"></div>
          <div class="field"><label class="f-label" for="schedEnd">结束时间(可留空)</label>
            <input type="text" id="schedEnd" placeholder="23:00"></div>
        </div>
        <label class="all-row" for="schedRepeat"><input type="checkbox" id="schedRepeat">每天重复(不勾 = 只执行一次)</label>
        <div class="field field-gap"><label class="f-label" for="schedKind">到点刷什么</label>
          <select id="schedKind">
            <option value="units">按上面勾选的单元/小节</option>
            <option value="tasks">按上面选中的任务条目(全量未完成)</option>
          </select></div>
        <p class="tip" id="schedHint">到点自动开始;窗口最小化也照常运行。勾选的那一套会存成快照,之后改勾选不影响已排定的这次。</p>
      </div>
    </section>

    <section class="panel" data-panel="params">
      <div class="p-head"><span class="p-step">5</span><span class="p-title">任务参数</span>
        <span class="p-hint"><span class="p-sum" data-sum="params"></span><span class="p-caret"></span></span></div>
      <div class="p-body">
        <div class="prow" data-kind="dur">
          <span class="pk">时长</span>
          <div class="seg">
            <button type="button" data-mode="fixed">固定</button>
            <button type="button" data-mode="range" class="on">随机</button>
          </div>
          <span class="pv" data-fixed-row hidden>
            <input type="number" min="1" step="1" data-f="fixed" value="30"><span class="u">秒</span>
          </span>
          <span class="pv" data-range-row>
            <input type="number" min="1" step="1" data-f="lo" value="20"><span class="u">秒</span>
            <span class="tilde">~</span>
            <input type="number" min="1" step="1" data-f="hi" value="40"><span class="u">秒</span>
          </span>
          <input type="hidden" id="duration" value="20,40">
        </div>

        <div class="prow" data-kind="acc">
          <span class="pk">正确率</span>
          <div class="seg">
            <button type="button" data-mode="keep" class="on">不动</button>
            <button type="button" data-mode="fixed">固定</button>
            <button type="button" data-mode="range">随机</button>
          </div>
          <span class="pv" data-fixed-row hidden>
            <input type="number" min="0" max="100" step="1" data-f="fixed" value="100"><span class="u">%</span>
          </span>
          <span class="pv" data-range-row hidden>
            <input type="number" min="0" max="100" step="1" data-f="lo" value="70"><span class="u">%</span>
            <span class="tilde">~</span>
            <input type="number" min="0" max="100" step="1" data-f="hi" value="100"><span class="u">%</span>
          </span>
          <input type="hidden" id="accuracy" value="">
        </div>

        <div class="prow" data-kind="wk">
          <span class="pk">并发</span>
          <input type="number" id="workers" min="1" max="4" step="1" value="1" class="pk-in">
          <span class="u">路(1~4,越高越容易被风控)</span>
        </div>

        <div class="pmsg" id="accNote"></div>
      </div>
    </section>
  </div>

  <div class="ops-col">
    <section class="panel ops runbar">
      <div class="run-summary">
        <span class="rs-k">目标</span>
        <span id="runSummary">未选择单元</span>
      </div>
      <div class="run-actions">
        <button id="startBtn" class="btn btn-lg btn-run" disabled>开始任务</button>
        <button id="stopBtn" class="btn btn-lg btn-stop" disabled>停止</button>
      </div>
    </section>

    <section class="panel stats-panel">
      <div class="stat-grid">
        <div class="stat">
          <div class="stat-k">已完成练习</div>
          <div class="stat-v"><span id="statFinished">--</span><span class="stat-unit" id="statTotal"></span></div>
          <div class="stat-sub" id="statCompareFinished"></div>
        </div>
        <div class="stat">
          <div class="stat-k">累计学习时长</div>
          <div class="stat-v"><span id="statHours">--</span><span class="stat-unit">小时</span></div>
          <div class="stat-sub" id="statCompareTime"></div>
        </div>
        <div class="stat">
          <div class="stat-k">平均正确率</div>
          <div class="stat-v"><span id="statAccuracy">--</span></div>
          <div class="stat-sub" id="statCompareAcc"></div>
        </div>
        <div class="stat">
          <div class="stat-k">本周努力值
            <button id="effortHelp" class="help-dot" type="button"
                    title="努力值构成" aria-label="查看努力值构成">?</button>
          </div>
          <div class="stat-v"><span id="statEffort">--</span><span class="stat-unit">点</span></div>
          <div class="stat-sub" id="statEffortSub">--</div>
        </div>
      </div>
    </section>

    <section class="panel ops console">
      <div class="p-head p-head-d">
        <span class="p-title">运行日志</span>
        <button id="clearBtn" class="btn-ghost-d" type="button">清空</button>
      </div>
      <div id="log"></div>
    </section>
  </div>

  <div id="effortModal" class="modal-mask" hidden>
    <div class="modal" role="dialog" aria-modal="true" aria-labelledby="effortModalTitle">
      <div class="modal-head">
        <span class="p-title" id="effortModalTitle">努力值构成</span>
      </div>
      <div class="modal-body">
        <div id="effortParts" class="effort-parts"><div class="dim">加载中…</div></div>
        <p class="effort-note" id="effortNote"></p>
      </div>
    </div>
  </div>

</div>
</div>

<script>
'use strict';
var lastSeq = 0;
var courses = [];
window.__hasTask = false;
var $ = function (id) { return document.getElementById(id); };

function apiPost(path, body) {
  return fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json'},
                      body: JSON.stringify(body || {})})
    .then(function (r) { return r.json(); });
}

function setControls(running) {
  var busy = running;
  $('loginBtn').disabled = busy;
  $('refreshBtn').disabled = busy;
  $('startBtn').disabled = busy || !window.__hasTask;
  $('stopBtn').disabled = !busy;
  $('statusPill').classList.toggle('running', busy);
  updateStartLabel();
}

/* 按钮文字跟目标走,避免"不知道该刷哪边" */
function updateStartLabel() {
  var btn = $('startBtn');
  if (!btn) return;
  var tRows = document.querySelectorAll('.task-cb:checked').length;
  var s = buildSelection();
  var unitSel = s.allUnits ? '全部单元' : (s.units.length ? s.units.length + ' 单元' : '');
  var unitCnt = document.querySelectorAll('.sec-cb:checked').length;
  if ($('taskSel').value && tRows > 0) {
    btn.textContent = '开始刷任务(' + tRows + ' 条)';
  } else if (s.allUnits || s.units.length) {
    btn.textContent = '开始刷' + unitSel + (unitCnt ? ' · ' + unitCnt + ' 小节' : '');
  } else {
    btn.textContent = '开始任务';
  }
}

function fillCourses(list, keepSelection) {
  courses = list || [];
  var sel = $('courseSel');
  var prev = keepSelection ? sel.value : '';
  sel.innerHTML = '';
  if (!courses.length) {
    sel.appendChild(new Option('-- 无课程 --', ''));
    return;
  }
  for (var i = 0; i < courses.length; i++) {
    var c = courses[i];
    sel.appendChild(new Option('完成度' + c.per + '%  ' + c.name, String(c.cid)));
  }
  if (prev) {   // 刷新后恢复原选择,避免用户重新点一遍
    for (var k = 0; k < sel.options.length; k++) {
      if (sel.options[k].value === prev) { sel.value = prev; break; }
    }
  }
}

function tag(text, cls) {
  var s = document.createElement('span');
  s.className = 'tag ' + cls;
  s.textContent = text;
  return s;
}

function renderTree(units) {
  var tree = $('unitTree');
  tree.innerHTML = '';
  var list = units || [];
  if (!list.length) {
    var hint = document.createElement('div');
    hint.className = 'dim';
    hint.textContent = '-- 请先选择课程加载单元 --';
    tree.appendChild(hint);
    updateSummary();
    return;
  }
  for (var i = 0; i < list.length; i++) {
    var u = list[i];
    var no = i + 1;
    var visible = String(u.visible || 'true').toLowerCase() === 'true';
    var row = document.createElement('div');
    row.className = 'unit-row';
    var label = document.createElement('label');
    if (!visible) label.className = 'unit-off';   // 未开放单元灰显,仍可勾(其小节会被跳过)
    var cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.className = 'unit-cb';
    cb.dataset.no = String(no);
    cb.addEventListener('change', function () { onUnitToggled(this); });
    label.appendChild(cb);
    var noSpan = document.createElement('span');
    noSpan.className = 'u-no';
    noSpan.textContent = 'NO.' + no;
    label.appendChild(noSpan);
    if (!visible) label.appendChild(tag('未开放', 'tag-off'));
    var nameSpan = document.createElement('span');
    nameSpan.className = 'u-name';
    nameSpan.textContent = u.unitname + ' ' + u.name;
    label.appendChild(nameSpan);
    var secBox = document.createElement('div');
    secBox.className = 'sec-box';
    secBox.dataset.no = String(no);
    secBox.style.display = 'none';
    row.appendChild(label);
    row.appendChild(secBox);
    tree.appendChild(row);
  }
  updateSummary();
}

function renderSecs(no, sections) {
  var box = document.querySelector('.sec-box[data-no="' + no + '"]');
  if (!box) return;
  box.innerHTML = '';
  if (!sections || !sections.length) {
    var d = document.createElement('div');
    d.className = 'dim';
    d.textContent = '-- 该单元无小节数据 --';
    box.appendChild(d);
    return;
  }
  for (var i = 0; i < sections.length; i++) {
    var s = sections[i];
    var secNo = i + 1;   // 编号即小节参数依据
    var label = document.createElement('label');
    label.className = 'sec-row ' + (!s.visible ? 'sec-hidden'
                                     : (s.complete ? 'sec-done' : 'sec-todo'));
    var cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.className = 'sec-cb';
    cb.dataset.no = String(no);
    cb.dataset.sec = String(secNo);
    if (!s.visible) { cb.disabled = true; cb.dataset.baseDisabled = '1'; }   // 未开放小节不可刷
    cb.addEventListener('change', updateSummary);
    label.appendChild(cb);
    var noSpan = document.createElement('span');
    noSpan.className = 'u-no';
    noSpan.textContent = secNo + '.';
    label.appendChild(noSpan);
    label.appendChild(tag(!s.visible ? '未开放' : (s.complete ? '已完成' : '未完成'),
                          !s.visible ? 'tag-off' : (s.complete ? 'tag-done' : 'tag-todo')));
    var nameSpan = document.createElement('span');
    nameSpan.className = 'sec-name';
    nameSpan.textContent = s.location;
    label.appendChild(nameSpan);
    box.appendChild(label);
  }
  updateSummary();
}

/* 勾选单元时懒加载其小节;done 回调用于恢复勾选场景(加载完成后再打勾)。
   加载中重复调用会把 done 入队,由同一次请求返回后统一触发——
   若按"有子节点即已完成"判断,先到的无回调调用会让后到的 done 在
   "加载中"占位符上空跑,勾选恢复静默失效 */
function ensureSecs(no, done) {
  var box = document.querySelector('.sec-box[data-no="' + no + '"]');
  if (!box) { if (done) done(); return; }
  if (box.dataset.loaded === '1') { if (done) done(); return; }
  if (done) {
    if (!box._pendingDones) box._pendingDones = [];
    box._pendingDones.push(done);
  }
  if (box.dataset.loading === '1') return;
  box.dataset.loading = '1';
  var loading = document.createElement('div');
  loading.className = 'dim';
  loading.textContent = '-- 小节加载中... --';
  box.appendChild(loading);
  var flush = function () {
    var q = box._pendingDones || [];
    box._pendingDones = [];
    q.forEach(function (fn) { fn(); });
  };
  apiPost('/api/sections', {unit_index: no})
    .then(function (j) {
      box.dataset.loading = '';
      if (!j.ok) {
        box.innerHTML = '';
        appendLocal('加载小节失败:' + j.error);
      } else {
        renderSecs(no, j.sections);
        applyAllUnits();
        box.dataset.loaded = '1';
      }
      flush();
    })
    .catch(function (err) {
      box.dataset.loading = '';
      box.innerHTML = '';
      appendLocal('请求失败:' + err);
      flush();
    });
}

function onUnitToggled(cb) {
  var box = document.querySelector('.sec-box[data-no="' + cb.dataset.no + '"]');
  if (!box) return;
  if (cb.checked) {
    box.style.display = '';
    ensureSecs(Number(cb.dataset.no));
  } else {
    box.style.display = 'none';
  }
  updateSummary();
}

function applyAllUnits() {
  var on = $('allUnits').checked;
  document.querySelectorAll('.unit-cb').forEach(function (cb) { cb.disabled = on; });
  document.querySelectorAll('.sec-cb').forEach(function (sc) {
    sc.disabled = on || sc.dataset.baseDisabled === '1';
  });
  $('unitTree').style.opacity = on ? '0.5' : '';
  updateSummary();
}

/* 运行条摘要:实时反映勾选目标与参数(纯展示,选择仍以 buildSelection 为准) */
function updateSummary() {
  var el = $('runSummary');
  if (!el) return;
  if (typeof updateStartLabel === 'function') updateStartLabel();

  // 目标栏只说"刷什么"。时长/正确率/并发是参数面板的事,不在这里重复,
  // 否则一行塞不下会被截断成省略号。
  var taskSel = $('taskSel');
  var tRows = document.querySelectorAll('.task-cb').length;
  var tPicked = document.querySelectorAll('.task-cb:checked').length;
  if (taskSel && taskSel.value && tPicked > 0) {
    el.textContent = '任务 ' + tPicked + '/' + tRows + ' 条';
    updatePanelSums();
    return;
  }

  if ($('allUnits').checked) {
    el.textContent = '全部单元';
    updatePanelSums();
    return;
  }
  var byNo = {};
  var unitCount = 0;
  document.querySelectorAll('.unit-cb').forEach(function (cb) {
    if (cb.checked) { byNo[cb.dataset.no] = true; unitCount++; }
  });
  if (!unitCount) {
    el.textContent = tRows ? '未勾选条目' : '未选择';
    updatePanelSums();
    return;
  }
  var secCount = 0;
  document.querySelectorAll('.sec-cb:checked').forEach(function (sc) {
    if (!sc.disabled && byNo[sc.dataset.no]) secCount++;
  });
  el.textContent = unitCount + ' 单元' + (secCount ? ' · ' + secCount + ' 小节' : '');
  updatePanelSums();
}

/* ---------------- 参数:模式与数值都记住,下次打开沿用 ---------------- */
var PARAM_KEY = 'welearn.params';

function loadParams() {
  try { return JSON.parse(localStorage.getItem(PARAM_KEY) || '{}') || {}; }
  catch (e) { return {}; }
}

function saveParams() {
  try {
    localStorage.setItem(PARAM_KEY, JSON.stringify({
      durMode: durMode, accMode: accMode,
      durFixed: field('dur', 'fixed'), durLo: field('dur', 'lo'), durHi: field('dur', 'hi'),
      accFixed: field('acc', 'fixed'), accLo: field('acc', 'lo'), accHi: field('acc', 'hi'),
      workers: $('workers').value
    }));
  } catch (e) {}
}

function restoreParams() {
  var p = loadParams();
  if (p.durMode) durMode = p.durMode;
  if (p.accMode) accMode = p.accMode;
  // 校验后再写:localStorage 可能是旧版本/脏数据(单位错、范围越界),
  // 直接灌进输入框会让界面显示与真正提交的参数不一致。
  // 上限与后端 MAX_STUDY_SECONDS(1800)保持一致,否则脏值仍能溜进来。
  var okNum = function (v, lo, hi) {
    var n = Number(v);
    return isFinite(n) && n >= lo && n <= hi ? String(Math.round(n)) : null;
  };
  var setv = function (kind, name, val) {
    if (val === null || val === undefined) return;
    var el = rowOf(kind).querySelector('[data-f="' + name + '"]');
    if (el) el.value = val;
  };
  setv('dur', 'fixed', okNum(p.durFixed, 1, 1800));
  setv('dur', 'lo', okNum(p.durLo, 1, 1800));
  setv('dur', 'hi', okNum(p.durHi, 1, 1800));
  setv('acc', 'fixed', okNum(p.accFixed, 0, 100));
  setv('acc', 'lo', okNum(p.accLo, 0, 100));
  setv('acc', 'hi', okNum(p.accHi, 0, 100));
  var wk = okNum(p.workers, 1, 4);
  if (wk) $('workers').value = wk;
  // 按钮高亮跟上模式
  [['dur', durMode], ['acc', accMode]].forEach(function (pair) {
    var row = rowOf(pair[0]);
    row.querySelectorAll('.seg button').forEach(function (b) {
      b.classList.toggle('on', b.dataset.mode === pair[1]);
    });
  });
}

var PANEL_KEY = 'welearn.panels';

function loadPanelState() {
  try { return JSON.parse(localStorage.getItem(PANEL_KEY) || '{}') || {}; }
  catch (e) { return {}; }
}

function savePanelClosed(name, closed) {
  var st = loadPanelState();
  st[name] = closed;
  try { localStorage.setItem(PANEL_KEY, JSON.stringify(st)); } catch (e) {}
}

function setPanel(name, closed) {
  var panel = document.querySelector('.panel[data-panel="' + name + '"]');
  if (!panel) return;
  panel.classList.toggle('collapsed', !!closed);
  savePanelClosed(name, !!closed);
}

function initPanels() {
  var st = loadPanelState();
  document.querySelectorAll('.panel[data-panel]').forEach(function (panel) {
    var name = panel.dataset.panel;
    if (st[name]) panel.classList.add('collapsed');
    var head = panel.querySelector('.p-head');
    if (head) {
      head.addEventListener('click', function (ev) {
        // 标题栏里的按钮/勾选框不触发折叠
        if (ev.target.closest('button, input, select, a')) return;
        setPanel(name, !panel.classList.contains('collapsed'));
      });
    }
  });
  updatePanelSums();
}

/* 标题右侧摘要:折叠时也能看到关键信息 */
function updatePanelSums() {
  var set = function (name, text) {
    var el = document.querySelector('.p-sum[data-sum="' + name + '"]');
    if (el) el.textContent = text || '';
  };
  var user = $('username').value.trim();
  set('session', user ? (window.__hasTask ? user + ' 已登录' : user) : '未登录');

  var cSel = $('courseSel');
  var cText = cSel.value ? cSel.options[cSel.selectedIndex].textContent : '未选择';
  set('course', cText.replace(/^完成度\d+%\s*/, ''));

  var unitCount = 0;
  document.querySelectorAll('.unit-cb').forEach(function (cb) { if (cb.checked) unitCount++; });
  var secCount = document.querySelectorAll('.sec-cb:checked').length;
  if ($('allUnits').checked) set('units', '全部单元');
  else if (unitCount) set('units', unitCount + ' 单元' + (secCount ? ' / ' + secCount + ' 小节' : ''));
  else set('units', '未选择');

  var tSel = $('taskSel');
  var tRows = document.querySelectorAll('.task-cb').length;
  var tPicked = document.querySelectorAll('.task-cb:checked').length;
  if (tSel.value) set('tasks', tPicked + '/' + tRows + ' 条');
  else set('tasks', '未选择');

  var accText = $('accuracy').value.trim();
  set('params', ($('duration').value.trim() || '20,40').replace(',', '~') + ' 秒'
    + (accText
        ? ' / ' + (accMode === 'range' ? '随机 ' + accText.replace(',', '~') + '%' : accText + '%')
        : ' / 保留正确率'));

  if ($('schedEnabled') && $('schedEnabled').checked) {
    set('sched', ($('schedStart').value.trim() || '--')
      + ' → ' + ($('schedEnd').value.trim() || '自动结束')
      + ($('schedRepeat').checked ? ' 每天' : ' 单次'));
  } else {
    set('sched', '未启用');
  }
}

/* 从界面收集任务目标:{allUnits, units:[编号], sections:{编号:[小节编号]}} */
function buildSelection() {
  var sel = {allUnits: $('allUnits').checked, units: [], sections: {}};
  if (sel.allUnits) return sel;
  var byNo = {};
  document.querySelectorAll('.unit-cb').forEach(function (cb) {
    if (cb.checked) { byNo[cb.dataset.no] = true; sel.units.push(Number(cb.dataset.no)); }
  });
  document.querySelectorAll('.sec-cb').forEach(function (sc) {
    if (!sc.checked || sc.disabled) return;
    if (!byNo[sc.dataset.no]) return;   // 单元未勾选时其小节勾选无效
    if (!sel.sections[sc.dataset.no]) sel.sections[sc.dataset.no] = [];
    sel.sections[sc.dataset.no].push(Number(sc.dataset.sec));
  });
  return sel;
}

/* 刷新/重登后恢复勾选:单元直接打勾,小节需重新拉取后再打勾 */
function restoreSelection(sel) {
  if (!sel) return;
  $('allUnits').checked = !!sel.allUnits;
  applyAllUnits();
  var want = {};
  (sel.units || []).forEach(function (no) { want[no] = true; });
  document.querySelectorAll('.unit-cb').forEach(function (cb) {
    cb.checked = !!want[cb.dataset.no];
    if (cb.checked) onUnitToggled(cb);
  });
  var secs = sel.sections || {};
  Object.keys(secs).forEach(function (noStr) {
    var cb = document.querySelector('.unit-cb[data-no="' + noStr + '"]');
    if (!cb || !cb.checked) return;
    ensureSecs(Number(noStr), function () {
      document.querySelectorAll('.sec-cb[data-no="' + noStr + '"]').forEach(function (sc) {
        sc.checked = secs[noStr].indexOf(Number(sc.dataset.sec)) >= 0;
      });
      updateSummary();
    });
  });
}

function appendLogs(entries) {
  if (!entries || !entries.length) return;   // 服务端异常时可能是 undefined,别让它炸掉轮询
  var box = $('log');
  var autoscroll = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
  for (var i = 0; i < entries.length; i++) {
    var e = entries[i];
    if (e[0] > lastSeq) lastSeq = e[0];
    var line = document.createElement('div');
    var t = document.createElement('span');
    t.className = 't';
    t.textContent = '[' + e[1] + '] ';
    line.appendChild(t);
    line.appendChild(document.createTextNode(e[2]));
    box.appendChild(line);
  }
  if (autoscroll) box.scrollTop = box.scrollHeight;
}

/* 本地提示行:不经过 appendLogs,避免伪造序号污染 lastSeq 导致后续服务端日志全部丢失 */
function appendLocal(text) {
  var box = $('log');
  var line = document.createElement('div');
  line.textContent = text;
  box.appendChild(line);
  box.scrollTop = box.scrollHeight;
}

/* 刷新课程(保留选择);若已选课程则连单元一起刷新并恢复单元/小节勾选 */
function refreshAll(kind) {
  var prevSel = buildSelection();
  apiPost('/api/refresh', {})
    .then(function (j) {
      if (!j.ok) { if (kind === 'manual') alert('刷新失败\n' + j.error); return; }
      fillCourses(j.courses, true);
      if (!$('courseSel').value) { renderTree([]); return; }
      apiPost('/api/units', {cid: Number($('courseSel').value)})
        .then(function (j2) {
          if (!j2.ok) { renderTree([]); return; }
          renderTree(j2.units);
          restoreSelection(prevSel);
        })
        .catch(function () {});
    })
    .catch(function (err) {
      if (kind === 'manual') alert('请求失败:' + err);
    });
}

/* ---------------- 任务页:与单元小节相互独立的一套勾选 ---------------- */
var taskItemsCache = [];

function renderTaskItems(items) {
  var box = $('taskItems');
  box.innerHTML = '';
  box.className = '';
  taskItemsCache = items || [];
  if (!taskItemsCache.length) {
    box.className = 'dim';
    box.textContent = '-- 该任务没有条目 --';
    updateSummary();
    return;
  }
  for (var i = 0; i < taskItemsCache.length; i++) {
    var it = taskItemsCache[i];
    // 完成状态来自后端解析好的 complete;status 是正确率文本('100%')或'未完成'
    var done = !!it.complete;
    var label = document.createElement('label');
    label.className = 'sec-row ' + (done ? 'sec-done' : 'sec-todo');
    var cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.className = 'task-cb';
    cb.dataset.sco = it.sco;
    if (done) cb.checked = false;
    else cb.checked = $('allTaskItems').checked;
    cb.addEventListener('change', updateSummary);   // 勾选条目要让目标栏跟着变
    label.appendChild(cb);
    var noSpan = document.createElement('span');
    noSpan.className = 'u-no';
    noSpan.textContent = (i + 1) + '.';
    label.appendChild(noSpan);
    var tagText = done
      ? (typeof it.score === 'number' ? it.score + '%' : '已完成')
      : '未完成';
    label.appendChild(tag(tagText, done ? 'tag-done' : 'tag-todo'));
    var nameSpan = document.createElement('span');
    nameSpan.className = 'sec-name';
    nameSpan.textContent = it.location;
    label.appendChild(nameSpan);
    box.appendChild(label);
  }
  updateSummary();   // 渲染完成后同步目标栏
}

function loadTaskItems(taskid) {
  if (!taskid) { renderTaskItems([]); return; }
  $('taskItems').className = 'dim';
  $('taskItems').textContent = '-- 条目加载中... --';
  apiPost('/api/task_items', {taskid: Number(taskid)})
    .then(function (j) {
      if (!j.ok) { renderTaskItems([]); appendLocal('加载任务条目失败:' + j.error); return; }
      renderTaskItems(j.items);
    })
    .catch(function (err) { renderTaskItems([]); appendLocal('请求失败:' + err); });
}

function fillTasks(tasks) {
  var sel = $('taskSel');
  sel.innerHTML = '';
  if (!tasks || !tasks.length) {
    sel.innerHTML = '<option value="">-- 没有任务 --</option>';
    renderTaskItems([]);
    return;
  }
  for (var i = 0; i < tasks.length; i++) {
    var t = tasks[i];
    var op = document.createElement('option');
    op.value = t.taskid;
    op.textContent = t.name + '  [' + t.type + ' / ' + t.status + ']';
    sel.appendChild(op);
  }
}

function buildTaskSelection() {
  var boxes = document.querySelectorAll('.task-cb');
  var picked = [];
  for (var i = 0; i < boxes.length; i++) {
    if (boxes[i].checked) picked.push(boxes[i].dataset.sco);
  }
  return picked;
}

$('taskRefreshBtn').addEventListener('click', function () {
  apiPost('/api/tasks', {})
    .then(function (j) {
      if (!j.ok) { alert('刷新任务失败\n' + j.error); return; }
      fillTasks(j.tasks);
      var first = $('taskSel').value;
      if (first) loadTaskItems(first);
    })
    .catch(function (err) { alert('请求失败:' + err); });
});

$('taskSel').addEventListener('change', function () {
  loadTaskItems(this.value);
});

$('allTaskItems').addEventListener('change', function () {
  var boxes = document.querySelectorAll('.task-cb');
  for (var i = 0; i < boxes.length; i++) {
    if (boxes[i].closest('.sec-done')) continue;   // 已完成的不自动勾
    boxes[i].checked = this.checked;
  }
  updateSummary();
});

/* ---------------- 学习概况:练习 / 时长 / 正确率 / 排名 ---------------- */
function renderStats(d) {
  if (!d) return;
  var fin = Number(d.finished) || 0;
  var tot = Number(d.total) || 0;
  $('statFinished').textContent = fin;
  $('statTotal').textContent = tot ? '/ ' + tot : '';

  var secs = Number(d.seconds) || 0;
  var hours = secs / 3600;
  $('statHours').textContent = hours >= 10 ? Math.round(hours) : hours.toFixed(1);

  var acc = Number(d.accuracy);
  $('statAccuracy').textContent = isFinite(acc) ? acc + '%' : '--';
}

/* 把 "比35%同学更快" 里的数字高亮出来 */
function compareText(text) {
  if (!text) return '';
  var m = String(text).match(/(\d+(?:\.\d+)?)\s*%/);
  if (!m) return text;
  return text.replace(m[0], '<b>' + m[0] + '</b>');
}

function renderCompare(cmp) {
  if (!cmp) return;
  $('statCompareFinished').innerHTML = compareText((cmp.finished || {}).text || '');
  $('statCompareTime').innerHTML = compareText((cmp.time || {}).text || '');
  $('statCompareAcc').innerHTML = compareText((cmp.accuracy || {}).text || '');
}

function renderRank(data) {
  if (!data) return;
  var rows = data.rows || [];
  var me = rows.filter(function (r) { return r.ismine; })[0];
  var eff = data.effort || {};

  // 大数字放努力值总分(积分),排名与超越比例放副行
  if (eff && typeof eff.total === 'number') {
    $('statEffort').textContent = eff.total;
    var sub = [];
    if (me) sub.push('第 <b>' + me.rank + '</b> 名');
    if (typeof eff.beat_percent === 'number') {
      sub.push('超过本班 <b>' + eff.beat_percent + '%</b>');
    }
    $('statEffortSub').innerHTML = sub.join(' · ') || '--';
    return;
  }

  // 拿不到努力值时退回显示榜单时长
  if (me) {
    $('statEffort').textContent = me.hours;
    $('statEffortSub').innerHTML = '第 <b>' + me.rank + '</b> 名';
  } else {
    $('statEffort').textContent = '--';
    $('statEffortSub').textContent = rows.length ? '本周未上榜' : '暂无排行';
  }
}

var rankAt = 0;
var rankBusy = false;
function loadRankStats(force) {
  var now = Date.now();
  if (rankBusy) return;                          // 上一次还没回来就别叠加请求
  if (!force && now - rankAt < 60000) return;    // 榜单变化慢,一分钟一次足够
  rankAt = now;
  rankBusy = true;
  var pending = 2;
  var done = function () { if (--pending <= 0) rankBusy = false; };

  // 两个接口互不依赖,并行发出;任何一个失败都不影响另一个
  apiPost('/api/stats', {})
    .then(function (j) { if (j.ok) renderStats(j); })
    .catch(function () {})
    .then(done);
  apiPost('/api/rank', {})
    .then(function (j) {
      if (!j.ok) return;
      renderRank(j);
      renderCompare(j.compare);
      lastEffort = {
        effort: j.effort,
        me: (j.rows || []).filter(function (r) { return r.ismine; })[0],
        rows: j.rows
      };
    })
    .catch(function () {})
    .then(done);
}


var lastEffort = null;

function renderEffortParts(eff, me) {
  var box = $('effortParts');
  var parts = (eff && eff.parts) || {};

  var list = Object.keys(parts).map(function (k) {
    return { name: k, val: Number(parts[k]) || 0 };
  }).sort(function (a, b) { return b.val - a.val; });

  box.innerHTML = '';
  if (!list.length) {
    box.innerHTML = '<div class="dim">暂无分项数据</div>';
  } else {
    var max = Math.max.apply(null, list.map(function (x) { return x.val; })) || 1;
    list.forEach(function (it) {
      var row = document.createElement('div');
      row.className = 'effort-row' + (it.val ? '' : ' zero');
      var n = document.createElement('span');
      n.className = 'en';
      n.textContent = it.name;
      var bar = document.createElement('span');
      bar.className = 'eb';
      var fill = document.createElement('i');
      fill.style.width = (it.val / max * 100) + '%';
      bar.appendChild(fill);
      var v = document.createElement('span');
      v.className = 'ev';
      v.textContent = it.val ? it.val + ' 点' : '0';
      row.appendChild(n); row.appendChild(bar); row.appendChild(v);
      box.appendChild(row);
    });
  }

  var meta = [];
  if (me) meta.push('第 ' + me.rank + ' 名');
  if (eff && typeof eff.beat_percent === 'number') meta.push('超过本班 ' + eff.beat_percent + '%');
  if (eff && eff.updated) meta.push('统计于 ' + eff.updated);
  $('effortNote').textContent = eff
    ? (meta.length ? meta.join(' · ') + '。' : '')
      + '努力值由平台按各项学习行为累加得出,「练习正确率」占比最高。'
      + '数字由平台统计,本工具只做展示,不参与计算。'
    : '未取到努力值数据,请先登录后再试。';
}

/* 问号按钮切换明细浮层;浮层贴着问号展开(左下角对齐问号),并自动避开视口边缘 */
function positionEffortModal() {
  var btn = $('effortHelp');
  var box = $('effortModal').querySelector('.modal');
  if (!btn || !box) return;
  var r = btn.getBoundingClientRect();
  var w = box.offsetWidth, h = box.offsetHeight;
  var gap = 6;
  var margin = 10;

  // 水平:默认从问号左边缘起,向右展开;右边放不下就改为右对齐
  var left = r.left - 6;
  if (left + w > window.innerWidth - margin) {
    left = Math.max(margin, r.right - w);
  }
  // 垂直:默认在问号下方;下方放不下就翻到上方
  var top = r.bottom + gap;
  if (top + h > window.innerHeight - margin) {
    top = Math.max(margin, r.top - h - gap);
  }
  box.style.left = Math.round(left) + 'px';
  box.style.top = Math.round(top) + 'px';
}

function openEffortModal() {
  var mask = $('effortModal');
  mask.hidden = false;
  document.body.classList.add('modal-open');   // 把问号提到遮罩上层
  positionEffortModal();

  if (lastEffort) {
    renderEffortParts(lastEffort.effort, lastEffort.me);
    positionEffortModal();          // 内容填好后高度变了,重新定位
  } else {
    $('effortParts').innerHTML = '<div class="dim">加载中…</div>';
    apiPost('/api/rank', {}).then(function (j) {
      if (!j.ok) {
        $('effortParts').innerHTML = '<div class="dim">加载失败:' + j.error + '</div>';
        positionEffortModal();
        return;
      }
      var me = (j.rows || []).filter(function (r) { return r.ismine; })[0];
      lastEffort = { effort: j.effort, me: me, rows: j.rows };
      renderEffortParts(j.effort, me);
      positionEffortModal();
    }).catch(function () {
      $('effortParts').innerHTML = '<div class="dim">加载失败,请稍后重试</div>';
      positionEffortModal();
    });
  }
}

function closeEffortModal() {
  $('effortModal').hidden = true;
  document.body.classList.remove('modal-open');
}


/* ---------------- 参数行:固定 / 随机,时长与正确率同一套 ---------------- */
var durMode = 'range';
var accMode = 'keep';

function rowOf(kind) {
  return document.querySelector('.prow[data-kind="' + kind + '"]');
}

function field(kind, name) {
  var el = rowOf(kind).querySelector('[data-f="' + name + '"]');
  return el ? el.value : '';
}

/* 固定与随机各存一份值,切换模式只改显示,不互相覆盖 */
var DUR_MAX = 1800;   // 与后端 MAX_STUDY_SECONDS 一致

function readDuration() {
  if (durMode === 'fixed') {
    var f = Math.round(Number(field('dur', 'fixed')));
    if (!isFinite(f) || f < 1 || f > DUR_MAX) {
      return { value: '', ok: false, msg: '时长要在 1~' + DUR_MAX + ' 秒之间' };
    }
    return { value: String(f), ok: true };
  }
  var lo = Math.round(Number(field('dur', 'lo')));
  var hi = Math.round(Number(field('dur', 'hi')));
  if (!isFinite(lo) || !isFinite(hi) || lo < 1 || hi < 1) {
    return { value: '', ok: false, msg: '秒数要大于 0' };
  }
  if (hi > DUR_MAX) {
    return { value: '', ok: false, msg: '时长不能超过 ' + DUR_MAX + ' 秒' };
  }
  if (lo > hi) return { value: '', ok: false, msg: '左边应不大于右边' };
  return { value: lo + ',' + hi, ok: true };
}

function readAccuracy() {
  if (accMode === 'keep') {
    return { value: '', ok: true, msg: '不改动正确率,沿用平台已有成绩' };
  }
  if (accMode === 'fixed') {
    var f = Math.round(Number(field('acc', 'fixed')));
    if (!isFinite(f) || f < 0 || f > 100) return { value: '', ok: false, msg: '正确率要在 0~100 之间' };
    return { value: String(f), ok: true, msg: '每节都提交 ' + f + '%' };
  }
  var lo = Math.round(Number(field('acc', 'lo')));
  var hi = Math.round(Number(field('acc', 'hi')));
  if (!isFinite(lo) || !isFinite(hi) || lo < 0 || hi > 100) {
    return { value: '', ok: false, msg: '正确率要在 0~100 之间' };
  }
  if (lo > hi) return { value: '', ok: false, msg: '左边应不大于右边' };
  return { value: lo + ',' + hi, ok: true, msg: '每节独立随机 ' + lo + '~' + hi + '%' };
}

function refreshParams() {
  var dRow = rowOf('dur');
  dRow.querySelector('[data-fixed-row]').hidden = durMode !== 'fixed';
  dRow.querySelector('[data-range-row]').hidden = durMode !== 'range';

  var aRow = rowOf('acc');
  aRow.querySelector('[data-fixed-row]').hidden = accMode !== 'fixed';
  aRow.querySelector('[data-range-row]').hidden = accMode !== 'range';

  var dur = readDuration(), acc = readAccuracy();
  $('duration').value = dur.value;
  $('accuracy').value = acc.value;

  var note = $('accNote');
  note.textContent = !dur.ok ? '时长:' + dur.msg : (!acc.ok ? '正确率:' + acc.msg : acc.msg);
  note.className = 'pmsg' + ((!dur.ok || !acc.ok) ? ' err' : '');
  saveParams();
  updateSummary();   // 内部已包含 updateStartLabel,不再重复调用
}

/* 两套按钮共用:点自己那一行里的 seg */
['dur', 'acc'].forEach(function (kind) {
  rowOf(kind).querySelector('.seg').addEventListener('click', function (ev) {
    var btn = ev.target.closest('button[data-mode]');
    if (!btn) return;
    if (kind === 'dur') durMode = btn.dataset.mode; else accMode = btn.dataset.mode;
    Array.prototype.forEach.call(this.querySelectorAll('button'), function (b) {
      b.classList.toggle('on', b === btn);
    });
    refreshParams();
  });
});

/* 每个数值输入框直接绑定:不依赖事件冒泡到行容器 */
document.querySelectorAll('.prow[data-kind="dur"] [data-f], .prow[data-kind="acc"] [data-f]')
  .forEach(function (el) {
    el.addEventListener('input', refreshParams);
    el.addEventListener('change', refreshParams);
  });

$('workers').addEventListener('input', refreshParams);


function currentSnapshot() {
  var sel = buildSelection();
  var snap = {
    units: sel.allUnits ? 0 : sel.units,
    sections: sel.allUnits ? null : sel.sections,
    taskid: $('taskSel').value || '',
    duration: $('duration').value,
    accuracy: $('accuracy').value,
    parallel_workers: Number($('workers').value || 1)
  };
  return snap;
}

function renderSchedule(j) {
  if (!j) return;
  // 直接赋值:留空也要清掉旧值,不能只在有值时覆盖
  $('schedStart').value = j.start || '';
  $('schedEnd').value = j.end || '';
  $('schedEnabled').checked = !!j.enabled;
  $('schedRepeat').checked = !!j.repeatDaily;
  if (j.startKind) $('schedKind').value = j.startKind;
  var extra = j.nextRunAt ? '下次触发 ' + j.nextRunAt.slice(5, 16) : '未排定';
  $('schedHint').textContent = j.enabled
    ? '已启用:' + extra + ';结束' + (j.end ? ' ' + j.end + ' 自动停' : '时间未设,将按任务自然结束')
    : '到点自动开始;窗口最小化也照常运行。勾选的那一套会存成快照,之后改勾选不影响已排定的这次。';
  updatePanelSums();
}

function pushSchedule() {
  var body = {
    enabled: $('schedEnabled').checked,
    start: $('schedStart').value.trim(),
    end: $('schedEnd').value.trim(),
    repeatDaily: $('schedRepeat').checked,
    startKind: $('schedKind').value,
    snapshot: currentSnapshot()
  };
  apiPost('/api/schedule/set', body)
    .then(function (j) {
      if (!j.ok) {
        alert('定时设置失败\n' + j.error);
        // 回到服务端的真实状态,别把无效时间留在界面上
        apiPost('/api/schedule/get', {}).then(function (g) {
          if (g.ok) renderSchedule(g);
        });
        return;
      }
      appendLocal('[定时] ' + (j.message || '已更新'));
      renderSchedule(j);
    })
    .catch(function (err) { alert('请求失败:' + err); });
}

['schedStart', 'schedEnd'].forEach(function (id) {
  $(id).addEventListener('change', pushSchedule);
});
['schedEnabled', 'schedRepeat', 'schedKind'].forEach(function (id) {
  $(id).addEventListener('change', pushSchedule);
});

$('loginBtn').addEventListener('click', function () {
  var username = $('username').value.trim();
  var password = $('password').value;
  if (!username || !password) { alert('请输入账号和密码'); return; }
  var prevCourse = $('courseSel').value;
  var prevSel = buildSelection();
  apiPost('/api/login', {username: username, password: password, mode: 'combined',
                         remember: $('remember') ? $('remember').checked : true})
    .then(function (j) {
      if (!j.ok) { alert('登录失败\n' + j.error); return; }
      hydrateAfterLogin(j.courses, prevCourse).then(function () {
        /* 重新登录且课程未变时,把之前的单元/小节勾选恢复回去 */
        if (prevCourse && $('courseSel').value === prevCourse
            && (prevSel.units.length || prevSel.allUnits)) {
          restoreSelection(prevSel);
        }
      });
    })
    .catch(function (err) { alert('请求失败:' + err); });
});

$('refreshBtn').addEventListener('click', function () {
  refreshAll('manual');
});

$('courseSel').addEventListener('change', function () {
  var cid = $('courseSel').value;
  if (!cid) return;
  apiPost('/api/units', {cid: Number(cid)})
    .then(function (j) {
      if (!j.ok) { alert('加载单元失败\n' + j.error); renderTree([]); return; }
      renderTree(j.units);
    })
    .catch(function (err) { alert('请求失败:' + err); });
});

$('allUnits').addEventListener('change', applyAllUnits);
$('workers').addEventListener('input', updateSummary);
$('clearBtn').addEventListener('click', function () { $('log').innerHTML = ''; });

/* 努力值构成:点问号弹出,再点一次关闭;点其它地方也关闭 */
$('effortHelp').addEventListener('click', function (ev) {
  ev.stopPropagation();
  if ($('effortModal').hidden) openEffortModal();
  else closeEffortModal();
});
/* 遮罩不吃事件(pointer-events:none),所以在 document 上判断点击落点:
   既不在浮层里、也不是问号,就关掉 */
document.addEventListener('click', function (ev) {
  var mask = $('effortModal');
  if (!mask || mask.hidden) return;
  if (ev.target.closest('#effortModal')) return;     // 点浮层内部:不关
  if (ev.target.closest('#effortHelp')) return;      // 点问号:交给它自己的 handler
  closeEffortModal();
});
document.addEventListener('keydown', function (ev) {
  if (ev.key === 'Escape' && !$('effortModal').hidden) closeEffortModal();
});
window.addEventListener('resize', function () {
  if (!$('effortModal').hidden) positionEffortModal();
});

/* 唯一的启动入口:按当前勾选决定刷「单元小节」还是「任务条目」。
   两种目标互斥——任务条目全部勾选时按刷任务处理,否则按刷单元处理。 */
$('startBtn').addEventListener('click', function () {
  var taskPicked = buildTaskSelection();
  var useTask = !!$('taskSel').value && taskPicked.length > 0;
  var sel = buildSelection();
  var useUnits = sel.allUnits || sel.units.length > 0;

  if (useTask && useUnits) {
    if (!confirm('你同时勾选了单元和任务条目。\n\n确定 = 刷任务(' + taskPicked.length + ' 条)\n取消 = 刷单元')) {
      useTask = false;
      useUnits = true;
    }
  }
  if (!useTask && !useUnits) {
    alert('请先勾选单元小节,或在「任务」栏勾选条目');
    return;
  }
  var body, url;
  if (useTask) {
    body = {taskid: Number($('taskSel').value), items: taskPicked,
            duration: $('duration').value, accuracy: $('accuracy').value,
            parallel_workers: Number($('workers').value || 1)};
    url = '/api/start_task';
  } else {
    body = {units: sel.allUnits ? 0 : sel.units,
            sections: sel.allUnits ? null : sel.sections,
            duration: $('duration').value, accuracy: $('accuracy').value,
            parallel_workers: Number($('workers').value || 1)};
    url = '/api/start';
  }
  // 防重复点击:请求在途时按钮先禁掉,失败再放开
  var btn = this;
  // 提交前用输入框重算一次,不信任隐藏域:避免界面显示与实际参数脱节
  refreshParams();
  var durNow = readDuration(), accNow = readAccuracy();
  if (!durNow.ok) { alert('学习时长有误:' + durNow.msg); return; }
  if (!accNow.ok) { alert('正确率有误:' + accNow.msg); return; }
  body.duration = durNow.value;
  body.accuracy = accNow.value;
  body.parallel_workers = Number($('workers').value || 1);
  if (!(body.parallel_workers >= 1 && body.parallel_workers <= 4)) {
    alert('并发数只能是 1~4');
    return;
  }
  btn.disabled = true;
  apiPost(url, body)
    .then(function (j) {
      if (!j.ok) { btn.disabled = false; alert(j.error); return; }
      setControls(true);
      $('statusText').textContent = '任务运行中';
    })
    .catch(function (err) { btn.disabled = false; alert('请求失败:' + err); });
});

$('stopBtn').addEventListener('click', function () {
  apiPost('/api/stop', {}).catch(function (err) { alert('请求失败:' + err); });
});

var wasRunning = false;

/* 右栏高度由 CSS sticky + 100vh 决定,不再跟着左栏高度算。
   左栏再长也只会让页面滚动,右栏始终停在视口里。 */
function poll() {
  fetch('/api/status?after=' + lastSeq)
    .then(function (r) { return r.json(); })
    .then(function (j) {
      appendLogs(j.logs);
      if (wasRunning && !j.running) {
        /* 任务刚结束:课程完成度、小节状态、任务正确率都变了,一起刷新 */
        appendLocal('[界面] 任务结束,同步刷新课程/任务/统计...');
        refreshAll('task-end');                  // 课程 + 单元 + 小节
        if ($('taskSel').value) {
          loadTaskItems($('taskSel').value);     // 任务条目的正确率
        }
        apiPost('/api/tasks', {})                // 任务列表本身的状态
          .then(function (r) { if (r.ok) fillTasks(r.tasks); })
          .catch(function () {});
        loadRankStats(true);
      }
      wasRunning = j.running;
      window.__hasTask = j.has_task;
      $('statusText').textContent = j.running_what;
      setControls(j.running);
      if (j.has_task) loadRankStats(false);   // 内部限流,不会每秒打接口
    })
    .catch(function () { /* 服务未就绪或已关闭,下轮重试 */ });
}

/* 登录成功后统一补齐后续数据:课程 → 单元 → 任务 → 任务条目。
   这些请求彼此独立,并行发出,避免串成一长串等半天。 */
function hydrateAfterLogin(courses, cid, opts) {
  opts = opts || {};
  window.__hasTask = true;
  if (courses) fillCourses(courses, true);
  setControls(false);

  var cidNow = cid || $('courseSel').value;
  var jobs = [];

  // 单元必须最先完成:任务接口依赖 uid/classid,而它们由 fetch_units 填充。
  // 并行会让任务请求带着空 uid 出去,平台回 ret=2001。
  var unitsJob = cidNow
    ? apiPost('/api/units', {cid: Number(cidNow)})
        .then(function (j) { renderTree(j.ok ? j.units : []); })
        .catch(function () { renderTree([]); })
    : Promise.resolve();

  // 任务依赖单元完成,所以挂在 unitsJob 之后;统计与它无关,可并行
  var tasksJob = unitsJob.then(function () {
    return apiPost('/api/tasks', {}).then(function (j) {
      if (!j.ok) return;
      var keep = $('taskSel').value;
      fillTasks(j.tasks);
      if (keep) {
        for (var k = 0; k < $('taskSel').options.length; k++) {
          if ($('taskSel').options[k].value === keep) { $('taskSel').value = keep; break; }
        }
      }
      var first = $('taskSel').value;
      if (first) {
        return apiPost('/api/task_items', {taskid: Number(first)})
          .then(function (j2) { renderTaskItems(j2.ok ? j2.items : []); })
          .catch(function () { renderTaskItems([]); });
      }
    });
  }).catch(function () {});

  jobs.push(unitsJob, tasksJob, Promise.resolve(loadRankStats(true)));

  return Promise.all(jobs).then(function () {
    updateSummary();
    if (opts.log) appendLocal(opts.log);
  });
}


/* 桌面版:开窗时取回已保存账号自动填充,并尝试免登录恢复会话。
   纯 Web 版没有 desktop_profile,两个接口都返回 ok:false,静默跳过。 */
function bootstrapSavedAccount() {
  apiPost('/api/saved_login', {})
    .then(function (j) {
      if (!j.ok || !j.username) return;
      if (!$('username').value) $('username').value = j.username;
      if (!$('password').value) $('password').value = j.password;
      appendLocal('[界面] 已自动填入上次保存的账号,正在尝试免登录...');
      return apiPost('/api/auto_login', {mode: 'combined'}).then(function (r) {
        if (!r.ok) {
          appendLocal('[界面] 免登录未通过(' + r.error + '),请点"登录"');
          return;
        }
        hydrateAfterLogin(r.courses, null, {
          log: r.resumed ? '[界面] 登录状态已恢复,课程/单元/任务已就绪'
                         : '[界面] 已用保存的账号自动登录'
        });
      });
    })
    .catch(function () { /* 没有保存的账号或纯 Web 版,忽略 */ });
}

renderTree([]);
poll();
setInterval(poll, 1000);
initPanels();
restoreParams();
refreshParams();
bootstrapSavedAccount();
apiPost('/api/schedule/get', {}).then(function (j) {
  if (j.ok) renderSchedule(j);
}).catch(function () {});
</script>
</body>
</html>
"""


class _QuietStatusPoll(logging.Filter):
    """控制台隐藏 /api/status 轮询访问行(每秒一条会刷屏),其余访问行保留"""

    def filter(self, record):
        return "/api/status" not in record.getMessage()


def main():
    logging.getLogger("werkzeug").addFilter(_QuietStatusPoll())
    port = int(os.environ.get("WELEARN_PORT", "17777"))
    url = f"http://127.0.0.1:{port}/"
    print(BANNER)
    print(f"Web 界面地址: {url}  (Ctrl+C 退出)")
    if os.environ.get("WELEARN_NO_OPEN") != "1":
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=port, threaded=True)


app, state = create_app()

if __name__ == '__main__':
    main()
