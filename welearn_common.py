"""Welearn_helper 共享核心:异常、登录加密、参数解析、登录与课程查询(CLI 与 GUI 共用)。"""
import base64
import re
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple, Union

import tls_client

AJAX_BASE = "https://welearn.sflep.com"


class LoginError(Exception):
    """账号密码错误或登录流程失败"""


class WelearnError(Exception):
    """业务流程异常(响应异常、空课程列表、被用户停止等)"""


def new_session() -> tls_client.Session:
    return tls_client.Session(client_identifier="chrome_120", debug=False)


def to_hex_byte_array(byte_array) -> str:
    return ''.join([f'{byte:02x}' for byte in byte_array])


def generate_cipher_text(password: str, now_ms: Optional[int] = None) -> Tuple[str, int]:
    # 获取当前时间戳(毫秒级);不清楚原因,网站和本地间有延迟,需手动补齐延迟
    T0 = int(round(now_ms if now_ms is not None else time.time() * 1000))
    # 模拟TextEncoder.encode
    P = password.encode('utf-8')
    V = (T0 >> 16) & 0xFF
    for byte in P:
        V ^= byte
    remainder = V % 100
    T1 = int((T0 / 100) * 100 + remainder)
    P1 = to_hex_byte_array(P)
    S = f"{T1}*" + P1
    S_encoded = S.encode('utf-8')
    # 模拟btoa
    E = base64.b64encode(S_encoded).decode('utf-8')
    return E, T1


def parse_numeric_param(text: str) -> Union[int, Tuple[int, int]]:
    """解析 '30' -> 30;'10,30' -> (10, 30);其余抛 ValueError(替代原 eval 用法)。"""
    text = text.strip()
    if ',' in text:
        parts = text.split(',')
        if len(parts) != 2:
            raise ValueError(f"格式异常: {text!r}(区间格式为 最小值,最大值)")
        lo, hi = int(parts[0]), int(parts[1])
        if lo > hi:
            raise ValueError(f"格式异常: {text!r}(下限大于上限)")
        return lo, hi
    return int(text)


def _noop(msg):
    pass


def login(session, user: str, pwd: str,
          on_log: Callable[[str], None] = _noop,
          stop_event: Optional[threading.Event] = None) -> None:
    """在传入的 session 上完成登录;密码错误抛 LoginError,被停止抛 WelearnError。"""
    while True:
        if stop_event is not None and stop_event.is_set():
            raise WelearnError("已停止")
        try:
            response = session.get(
                "https://welearn.sflep.com/user/prelogin.aspx?loginret=http://welearn.sflep.com/user/loginredirect.aspx")
            rurl = response.headers.get('Location')

            code_challenge = rurl.split("&")[4].split("=")[1]
            state = rurl.split("&")[6].split("=")[1]

            rturl = (f"/connect/authorize/callback?client_id=welearn_web"
                     f"&redirect_uri=https%3A%2F%2Fwelearn.sflep.com%2Fsignin-sflep"
                     f"&response_type=code&scope=openid%20profile%20email%20phone%20address"
                     f"&code_challenge={code_challenge}&code_challenge_method=S256"
                     f"&state={state}&x-client-SKU=ID_NET472&x-client-ver=6.32.1.0")
            on_log("登录中...")
            while True:
                if stop_event is not None and stop_event.is_set():
                    raise WelearnError("已停止")
                enpwd = generate_cipher_text(pwd)

                form_data = {
                    "rturl": rturl,
                    "account": user,
                    "pwd": str(enpwd[0]),
                    "ts": str(enpwd[1])
                }

                response = session.post("https://sso.sflep.com/idsvr/account/login", data=form_data)

                rt_json = response.json()
                code = rt_json.get("code", -1)

                if code == -1:
                    continue

                if code == 1:
                    raise LoginError("帐号或密码错误!")

                next_url = "https://sso.sflep.com/idsvr" + rt_json.get("data")

                while True:
                    resp = session.get(next_url)
                    if resp.status_code in (301, 302, 303, 307, 308):
                        next_url = resp.headers.get("Location", None)
                        if not next_url:
                            break
                    else:
                        break

                if code == 0:
                    on_log("登录成功!")
                    return
        except (LoginError, WelearnError):
            raise
        except Exception as e:
            raise LoginError(f"错误返回,登录失败!错误信息:{e}")


def fetch_courses(session) -> List[dict]:
    response = session.get(
        'https://welearn.sflep.com/ajax/authCourse.aspx?action=gmc',
        headers={'Referer': 'https://welearn.sflep.com/2019/student/index.aspx'})
    clist = response.json().get('clist', [])
    if not clist:
        raise WelearnError('发生错误!!!可能是登录错误或没有课程!!!')
    return clist


def get_course_ids(session, cid: str, html: Optional[str] = None) -> Tuple[str, str]:
    """取 uid / classid。

    html 传入已下载的 course_info 页面可省一次请求 —— 那个页面接近 1MB,
    重复抓两次纯属浪费(原先 fetch_units 就是这么做的)。
    """
    text = html
    if text is None:
        response = session.get(
            f"https://welearn.sflep.com/student/course_info.aspx?cid={cid}")
        text = response.text
    m_uid = re.search('"uid":(.*?),', text)
    m_cls = re.search('"classid":"(.*?)"', text)
    if not m_uid or not m_cls:
        raise WelearnError('课程页面解析失败(未找到 uid/classid)')
    return m_uid.group(1), m_cls.group(1)


def fetch_units(session, cid: str, uid: str) -> List[dict]:
    response = session.get(
        'https://welearn.sflep.com/ajax/StudyStat.aspx',
        params={'action': 'courseunits', 'cid': cid, 'uid': uid},
        headers={'Referer': 'https://welearn.sflep.com/2019/student/course_info.aspx'})
    return response.json()['info']


def normalize_targets(units, sections=None) -> Tuple[bool, Optional[List[int]], Optional[Dict[int, List[int]]]]:
    """解析任务目标为 (是否全部单元, 单元编号列表, {单元编号: [小节编号]})。

    units:   0/None=全部单元; 正整数=单个单元; 非空列表=多个单元
    sections: None/{}=整单元; 正整数=该单元单个小节; {单元编号: [小节编号]}=按单元多选
    非法输入抛 ValueError(界面直接展示给用户)。
    """
    if isinstance(units, str):
        raise ValueError("单元编号格式错误(不支持字符串)")   # "12"会被逐字符迭代成[1,2]
    all_units = units in (0, None)
    if all_units:
        unit_list = None
    elif isinstance(units, int):
        if units < 1:
            raise ValueError("单元编号从1开始")
        unit_list = [units]
    else:
        try:
            unit_list = sorted({int(u) for u in units})
        except (TypeError, ValueError):
            raise ValueError("单元编号格式错误")
        if not unit_list:
            raise ValueError("未选择任何单元(勾选单元或选择全部单元)")
        if unit_list[0] < 1:
            raise ValueError("单元编号从1开始")

    if isinstance(sections, str):
        raise ValueError("小节编号格式错误(不支持字符串)")
    if sections in (None, {}, 0):
        return all_units, unit_list, None
    if all_units:
        raise ValueError("指定小节时请选择具体单元(不能与全部单元同用)")

    if isinstance(sections, dict):
        section_map: Dict[int, List[int]] = {}
        for u, secs in sections.items():
            if isinstance(secs, str):
                raise ValueError("小节编号格式错误(不支持字符串)")
            try:
                uno, sec_list = int(u), [int(s) for s in secs]
            except (TypeError, ValueError):
                raise ValueError("小节编号格式错误")
            sec_list = sorted(set(sec_list))
            if sec_list and sec_list[0] < 1:
                raise ValueError("小节编号从1开始")
            if sec_list:
                section_map[uno] = sec_list
    else:
        try:
            sec = int(sections)
        except (TypeError, ValueError):
            raise ValueError("小节编号格式错误")
        if sec < 1:
            raise ValueError("小节编号从1开始")
        section_map = {u: [sec] for u in unit_list or []}

    if not section_map:
        return all_units, unit_list, None
    for uno in section_map:
        if uno not in (unit_list or []):
            raise ValueError(f"单元{uno}未在选择的单元内,不能为其指定小节")
    return all_units, unit_list, section_map


def fetch_sections(session, cid: str, uid: str, unitidx: int, classid: str) -> List[dict]:
    """只读拉取指定单元的小节列表(scoLeaves,与刷课遍历同一接口;不提交任何数据)"""
    response = session.get(
        f'https://welearn.sflep.com/ajax/StudyStat.aspx?action=scoLeaves&cid={cid}&uid={uid}&unitidx={unitidx}&classid={classid}',
        headers={'Referer': f'https://welearn.sflep.com/2019/student/course_info.aspx?cid={cid}'})
    if "异常" in response.text or "出错了" in response.text:
        raise WelearnError('单元不存在或已到末尾!!!')
    return response.json()["info"]


# ------------------------------------------------------------------ 任务页
# 课程主页「任务」页签的数据源:/ajax/task.aspx?action=gettasklist
# 每条任务点开是 TaskSco.aspx?taskid=...,里面按行列出练习(带 ITEM-GUID 的 SCORM 条目),
# 与目录小节的 id 同一格式,因此刷课内核可以直接复用。

TASK_LIST_URL = "https://welearn.sflep.com/ajax/task.aspx"
TASK_SCO_URL = "https://welearn.sflep.com/student/TaskSco.aspx"
STUDY_STAT_URL = "https://welearn.sflep.com/ajax/StudyStat.aspx"


def fetch_course_stats(session, cid: str, uid: str) -> dict:
    """只读拉取课程学习概况(与网页「学习情况」页签同源)。

    返回:
        total      练习总数
        finished   已完成练习数
        accuracy   平均正确率(百分数,整数)
        seconds    累计学习时长(秒)
    """
    response = session.get(
        STUDY_STAT_URL,
        params={'action': 'scogeneral', 'cid': cid, 'stuid': uid,
                'nocache': time.time()},
        headers={'Referer': f'https://welearn.sflep.com/student/course_info.aspx?cid={cid}'})
    try:
        data = response.json()
    except Exception:
        raise WelearnError('学习统计返回异常')
    if data.get('ret') != 0:
        raise WelearnError(f"学习统计返回错误:ret={data.get('ret')}")

    def _int(key, default=0):
        try:
            return int(float(data.get(key, default) or default))
        except (TypeError, ValueError):
            return default

    rate_raw = str(data.get('ExAvgRate', '') or '').strip().rstrip('%')
    try:
        accuracy = int(float(rate_raw))
    except (TypeError, ValueError):
        accuracy = 0

    return {
        'total': _int('Totalcount'),
        'finished': _int('Finishcount'),
        'accuracy': accuracy,
        'seconds': _int('Hour') * 3600 + _int('Minute') * 60,
    }


def fetch_effort(session, cid: str, uid: str, classid: str) -> dict:
    """只读拉取「努力值」汇总(与课程页「努力值」页签同源)。

    这是积分,不是学习时长。返回:
        all       努力值总分
        paiming   超过本班百分之多少的同学
        各项明细   scoscore/ClassActivityScore/LearnCountScore...
    """
    response = session.get(
        STUDY_STAT_URL,
        params={'action': 'studentrankscoredetail', 'cid': cid,
                'stuid': uid, 'classid': classid, 'nocache': time.time()},
        headers={'Referer': f'https://welearn.sflep.com/student/course_info.aspx?cid={cid}'})
    try:
        data = response.json()
    except Exception:
        raise WelearnError('努力值返回异常')
    if data.get('ret') != 0:
        raise WelearnError(f"努力值返回错误:ret={data.get('ret')}")

    def _n(key):
        try:
            return int(float(data.get(key) or 0))
        except (TypeError, ValueError):
            return 0

    return {
        'total': _n('all'),
        'beat_percent': _n('paiming'),
        'updated': str(data.get('lastCalculateTime') or ''),
        'parts': {
            '练习正确率': _n('scoscore'),
            '学习时长': _n('learntime'),
            '学习次数': _n('LearnCountScore'),
            '学习频度': _n('FrequencyScore'),
            '学习时段': _n('LearnPeriodScore'),
            '课堂活动': _n('ClassActivityScore'),
            '问答': _n('discuss'),
            '笔记': _n('note'),
            '测试': _n('task_test'),
            '作业': _n('task_homework'),
            '奖励': _n('AwardScore'),
        },
    }


def fetch_rank_list(session, cid: str, uid: str, classid: str) -> List[dict]:
    """只读拉取「本周努力榜」(与课程页同源),返回 [{uid,name,time,rank,ismine}]。"""
    response = session.get(
        'https://welearn.sflep.com/ajax/Info.aspx',
        params={'action': 'gslc', 'courseid': cid, 'classid': classid,
                'nocache': time.time()},
        headers={'Referer': f'https://welearn.sflep.com/student/course_info.aspx?cid={cid}'})
    try:
        data = response.json()
    except Exception:
        raise WelearnError('努力榜返回异常')
    if data.get('ret') != 0:
        raise WelearnError(f"努力榜返回错误:ret={data.get('ret')}")
    out = []
    me = str(uid)
    for i, item in enumerate(data.get('sllist') or [], start=1):
        try:
            hours = float(item.get('time') or 0)
        except (TypeError, ValueError):
            hours = 0.0
        out.append({
            'rank': i,
            'uid': item.get('uid'),
            'name': item.get('name', ''),
            'hours': hours,
            'ismine': str(item.get('uid')) == me,
        })
    return out


def fetch_class_compare(session, cid: str) -> dict:
    """只读解析学习情况页里的班级对比文案。

    页面结构:
        <span class="name">已完成练习</span>
        <span class="chart chart1">28<span>个</span></span>
        <span class="desc">比<span class="key-point">35%</span>同学更快</span>

    返回 {'finished':'比35%同学更快', 'time':..., 'accuracy':...}
    """
    response = session.get(
        f'https://welearn.sflep.com/student/course_info.aspx?cid={cid}',
        headers={'Referer': 'https://welearn.sflep.com/2019/student/index.aspx'})
    page = response.text
    keys = {'已完成练习': 'finished', '学习时长': 'time', '平均正确率': 'accuracy'}
    out = {}
    for label, key in keys.items():
        # desc 里含有 <span class="key-point">,先把整段抠出来再剥标签,
        # 否则嵌套标签会把文案截断成 "比35%"
        m = re.search(
            re.escape(label) + r'</span>\s*<span class="chart[^"]*">(.*?)</span>\s*'
            r'<span class="desc">(.*?)</span>\s*</div>', page, re.S)
        if not m:
            continue
        raw_val = re.sub(r'<[^>]+>', ' ', m.group(1))
        desc = re.sub(r'<[^>]+>', '', m.group(2))
        desc = re.sub(r'\s+', '', desc).strip()
        pct = re.search(r'(\d+(?:\.\d+)?)\s*%', desc)
        out[key] = {
            'text': desc,
            'percent': float(pct.group(1)) if pct else None,
            'value': ' '.join(raw_val.split()),
        }
    return out


def fetch_tasks(session, cid: str, uid: str, classid: str,
                page_size: int = 20, page_index: int = 0) -> List[dict]:
    """只读拉取课程的任务列表(与网页「任务」页签同源)。"""
    response = session.get(
        TASK_LIST_URL,
        params={'action': 'gettasklist', 'cid': cid, 'classid': classid,
                'uid': uid, 's': page_size, 'pi': page_index,
                'nocache': time.time()},
        headers={'Referer': f'https://welearn.sflep.com/student/course_info.aspx?cid={cid}'})
    try:
        data = response.json()
    except Exception:
        raise WelearnError('任务列表返回异常(可能未登录或课程不可用)')
    if data.get('ret') != 0:
        raise WelearnError(f"任务列表返回错误:ret={data.get('ret')}")
    return data.get('list') or []


def _task_items_from_html(html: str) -> List[dict]:
    """从 TaskSco.aspx 的表格里解析出练习行。

    注意第二列的含义:它不是"已完成/未完成"的文字状态,而是**正确率**——
    刷过之后显示 "100%" / "65%" 这样的百分比,没刷过才是 "未完成"。
    所以判断"是否完成"要看这一列是不是百分比,不能只看字面文字。
    """
    m = re.search(r'<tbody>(.*?)</tbody>', html, re.S)
    body = m.group(1) if m else html
    items = []
    for row in re.findall(r'<tr[^>]*>(.*?)</tr>', body, re.S):
        sco = re.search(r"StartSCO\('([^']+)'", row)
        if not sco:
            continue
        name = re.search(r'>([^<]+)</a>', row)
        # 只取第一个 span:那是状态/正确率列,后面的 span 是别的单元格
        cells = re.findall(r'<td[^>]*>(.*?)</td>', row, re.S)
        raw_status = ""
        for cell in cells[1:]:
            sp = re.search(r'<span[^>]*>([^<]*)</span>', cell)
            if sp:
                raw_status = sp.group(1).strip()
                break
        score = _parse_percent(raw_status)
        items.append({
            'id': sco.group(1),
            'location': (name.group(1).strip() if name else ''),
            'status': raw_status,
            'score': score,             # None=未完成;数字=已提交的正确率
            'complete': score is not None,
        })
    return items


def _parse_percent(text: str):
    """'100%' -> 100;'65%' -> 65;'未完成'/'' -> None。"""
    m = re.search(r'(\d+(?:\.\d+)?)\s*%', str(text or ''))
    return float(m.group(1)) if m else None


def fetch_task_items(session, cid: str, taskid: str) -> List[dict]:
    """只读拉取某条任务内部的练习清单。"""
    response = session.get(
        TASK_SCO_URL,
        params={'taskid': taskid},
        headers={'Referer': f'https://welearn.sflep.com/student/course_info.aspx?cid={cid}'})
    if response.status_code != 200:
        raise WelearnError(f'任务页打开失败(HTTP {response.status_code})')
    items = _task_items_from_html(response.text)
    if not items:
        raise WelearnError('该任务内没有可练习的条目(可能不是练习类任务)')
    return items

