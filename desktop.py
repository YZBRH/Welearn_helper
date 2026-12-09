"""Welearn_helper 桌面版启动器。

把原有的 Flask Web 界面装进一个原生窗口(Windows WebView2),
不需要浏览器、不需要黑框控制台。双击 桌面版.bat 或桌面快捷方式即可。

设计要点:
- 复用 web_gui.app,不复制任何业务逻辑;上游更新时本文件无需改动。
- Flask 跑在后台 daemon 线程,窗口关闭即整体退出。
- pythonw 启动时 sys.stdout 为 None,所有输出重定向到本地日志文件。
"""
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request

APP_TITLE = "Welearn Helper beta"
HOST = "127.0.0.1"
BASE_PORT = int(os.environ.get("WELEARN_PORT", "17777"))
DEVTOOLS_PORT = int(os.environ.get("WELEARN_DEVTOOLS_PORT", "17778"))

LOG_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "WelearnHelper"
)
LOG_PATH = os.path.join(LOG_DIR, "desktop.log")
# 窗口图标可选:assets/app.ico 存在就用它,不存在则用系统默认图标。
# 该文件未纳入版本库(二进制资源,体积小但 diff 无法预览),按需自行放置即可。
ICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "app.ico")


def _redirect_streams():
    """pythonw 下 stdout/stderr 为 None,print 会直接抛异常。重定向到日志。"""
    os.makedirs(LOG_DIR, exist_ok=True)
    log = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
    log.write("\n===== %s =====\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
    if sys.stdout is None:
        sys.stdout = log
    if sys.stderr is None:
        sys.stderr = log


def _port_free(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((HOST, port))
        except OSError:
            return False
        return True


def _pick_port(start, span=20):
    """从起始端口往后找空闲端口,避免上次残留进程占着 17777 直接崩。"""
    for port in range(start, start + span):
        if _port_free(port):
            return port
    raise RuntimeError("端口 %d-%d 全部被占用" % (start, start + span - 1))


def _serve(port):
    import web_gui  # 顶层已 create_app(),直接复用同一个 app

    web_gui.app.run(host=HOST, port=port, threaded=True)


def _wait_ready(url, timeout=25.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, ConnectionError, OSError):
            time.sleep(0.2)
    return False


class _SingleInstance:
    """防止重复双击开出多个实例(会各自占一个端口、各自登录)。

    用命名互斥体做互斥;已在运行时直接把已有窗口提到前台。
    """

    NAME = "Local\\WelearnHelper.Desktop"

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32.CreateMutexW.restype = wintypes.HANDLE
        self._kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        self.handle = self._kernel32.CreateMutexW(None, True, self.NAME)
        self.already_running = ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS

    def focus_existing(self):
        """按窗口标题找已运行的实例并激活。

        依次尝试新旧两代标题,避免改名后旧实例唤起失败。
        """
        for title in (APP_TITLE, "Welearn Helper"):
            hwnd = self._user32.FindWindowW(None, title)
            if hwnd:
                self._user32.ShowWindow(hwnd, 9)   # SW_RESTORE
                self._user32.SetForegroundWindow(hwnd)
                return True
        return False


def _install_devtools(window):
    """本地调试接口:用线程安全的 evaluate_js 驱动界面勾选与回读。

    只监听 127.0.0.1,请求需带 X-Devtools 头,且脚本只接受预设动作名
    (不做任意 JS 透传)。不注册任何远程能力,纯本地。
    """
    from flask import Flask, jsonify, request as freq

    api = Flask("welearn_devtools")
    api.logger.disabled = True
    import logging as _logging
    _logging.getLogger("werkzeug").disabled = True

    actions = {
        # 勾选单元(并触发小节懒加载)
        "check_unit": "(function(){var cb=document.querySelector('.unit-cb[data-no=\"__N__\"]');"
                      "if(!cb)return 'no-unit';if(!cb.checked){cb.click();}return 'ok:'+cb.checked;})()",
        # 展开/折叠
        "unit_state": "(function(){var cb=document.querySelector('.unit-cb[data-no=\"__N__\"]');"
                      "if(!cb)return null;var b=document.querySelector('.sec-box[data-no=\"__N__\"]');"
                      "return JSON.stringify({checked:cb.checked,loaded:b?b.dataset.loaded:'',"
                      "secs:b?b.querySelectorAll('.sec-cb').length:0});})()",
        # 勾选某个小节
        "check_sec": "(function(){var cb=document.querySelector('.sec-cb[data-no=\"__N__\"][data-sec=\"__S__\"]');"
                     "if(!cb)return 'no-sec';if(cb.disabled)return 'disabled';if(!cb.checked){cb.click();}return 'ok:'+cb.checked;})()",
        # 当前选择汇总(与界面提交时同一套逻辑)
        "selection": "(function(){try{return JSON.stringify(buildSelection());}catch(e){return 'ERR:'+e;}})()",
        "status_text": "document.getElementById('statusText').textContent",
        # 任务栏:点击刷新任务
        "click_refresh_tasks": "(function(){var b=document.getElementById('taskRefreshBtn');"
                               "if(!b)return 'no-btn';b.click();return 'clicked';})()",
        # 滚到任务栏
        "scroll_task": "(function(){var p=document.getElementById('taskItems');"
                       "if(!p)return 'no-panel';p.scrollIntoView({block:'center'});"
                       "return 'scrolled';})()",
        # 滚到参数栏
        "scroll_params": "(function(){var p=document.querySelector('.panel[data-panel=\"params\"]');"
                         "if(!p)return 'no-panel';p.scrollIntoView({block:'center'});"
                         "return 'scrolled';})()",
        # 面板与任务栏的读取动作
        "panels": "(function(){var out={};document.querySelectorAll('.panel[data-panel]')"
                  ".forEach(function(p){out[p.dataset.panel]=p.classList.contains('collapsed');});"
                  "return JSON.stringify(out);})()",
        "toggle_panel": "(function(){var p=document.querySelector('.panel[data-panel=\"__N__\"]');"
                        "if(!p)return 'no-panel';p.querySelector('.p-head').click();"
                        "return p.classList.contains('collapsed')?'collapsed':'expanded';})()",
        "panel_sums": "(function(){var out={};document.querySelectorAll('.p-sum')"
                      ".forEach(function(e){out[e.dataset.sum]=e.textContent;});"
                      "return JSON.stringify(out);})()",
        "click_start_run": "(function(){var b=document.getElementById('startBtn');"
                           "if(!b)return 'no-btn';b.click();return 'clicked';})()",
        "start_label": "document.getElementById('startBtn').textContent",
        # beta 标记度量(排查样式用)
        "beta_probe": "(function(){var b=document.querySelector('.beta');"
                      "if(!b)return 'no-badge';var h=document.querySelector('.brand h1');"
                      "var cs=getComputedStyle(b),hs=getComputedStyle(h);"
                      "var br=b.getBoundingClientRect(),hr=h.getBoundingClientRect();"
                      "return JSON.stringify({text:b.textContent,fontSize:cs.fontSize,"
                      "h1Size:hs.fontSize,color:cs.color,border:cs.borderColor,"
                      "w:Math.round(br.width),h:Math.round(br.height),"
                      "betaTop:Math.round(br.top),betaBottom:Math.round(br.bottom),"
                      "h1Top:Math.round(hr.top),h1Bottom:Math.round(hr.bottom),"
                      "align:cs.verticalAlign});})()",
        # 学习概况卡片
        "stat_ui": "(function(){return JSON.stringify({"
                   "finished:document.getElementById('statFinished').textContent,"
                   "total:document.getElementById('statTotal').textContent,"
                   "hours:document.getElementById('statHours').textContent,"
                   "acc:document.getElementById('statAccuracy').textContent,"
                   "effort:document.getElementById('statEffort').textContent,"
                   "effortSub:document.getElementById('statEffortSub').textContent,"
                   "cmpFin:document.getElementById('statCompareFinished').textContent,"
                   "cmpTime:document.getElementById('statCompareTime').textContent,"
                   "cmpAcc:document.getElementById('statCompareAcc').textContent});})()",
        "stat_refresh": "(function(){loadRankStats(true);return 'ok';})()",
        # 努力值构成浮层
        "effort_open": "(function(){openEffortModal();"
                       "return document.getElementById('effortModal').hidden?'closed':'opened';})()",
        "effort_close": "(function(){closeEffortModal();"
                        "return document.getElementById('effortModal').hidden?'closed':'opened';})()",
        "effort_ui": "(function(){var m=document.getElementById('effortModal');"
                     "var box=m.querySelector('.modal');"
                     "var btn=document.getElementById('effortHelp');"
                     "var rows=[];document.querySelectorAll('#effortParts .effort-row').forEach(function(r){"
                     "rows.push(r.querySelector('.en').textContent+'='+r.querySelector('.ev').textContent);});"
                     "var br=btn?btn.getBoundingClientRect():{};"
                     "var bx=box?box.getBoundingClientRect():{};"
                     "return JSON.stringify({hidden:m.hidden,"
                     "rows:rows.length,"
                     "btn:[Math.round(br.left),Math.round(br.top),Math.round(br.right),Math.round(br.bottom)],"
                     "box:[Math.round(bx.left),Math.round(bx.top),Math.round(bx.width),Math.round(bx.height)]});})()",
        # 命中测试:问号此刻是否可点(遮罩有没有挡住)
        "effort_hit": "(function(){var b=document.getElementById('effortHelp');"
                      "var r=b.getBoundingClientRect();"
                      "var el=document.elementFromPoint(r.left+r.width/2, r.top+r.height/2);"
                      "return JSON.stringify({isBtn: el===b,"
                      "topEl: el? (el.id||el.className||el.tagName):null,"
                      "bodyCls: document.body.className,"
                      "hidden: document.getElementById('effortModal').hidden});})()",
        # 模拟真实点击问号
        "effort_click": "(function(){var b=document.getElementById('effortHelp');"
                        "b.click();"
                        "return document.getElementById('effortModal').hidden?'closed':'opened';})()",
        # 读取 localStorage 原文(排查持久化脏值)
        "ls_dump": "(function(){var out={};for(var i=0;i<localStorage.length;i++){"
                   "var k=localStorage.key(i);out[k]=localStorage.getItem(k);}"
                   "return JSON.stringify(out);})()",
        # 清空 localStorage 后重载
        "ls_clear": "(function(){localStorage.clear();return 'cleared';})()",
        # 只读:按当前界面状态算出会提交什么(不发起请求,不触发重算)
        "preview_submit": "(function(){"
                          "var t=document.querySelectorAll('.task-cb:checked').length;"
                          "var sel=document.querySelectorAll('.sec-cb:checked').length;"
                          "var units=document.querySelectorAll('.unit-cb:checked').length;"
                          "var allU=!!(document.getElementById('allUnits')||{}).checked;"
                          "var useTask=!!document.getElementById('taskSel').value&&t>0;"
                          "return JSON.stringify({willUseTask:useTask,taskCount:t,"
                          "unitCount:units,secCount:sel,allUnits:allU,"
                          "duration:document.getElementById('duration').value,"
                          "accuracy:document.getElementById('accuracy').value,"
                          "workers:document.getElementById('workers').value,"
                          "label:document.getElementById('startBtn').textContent});})()",
        "task_ui": "(function(){var s=document.getElementById('taskSel');"
                   "return JSON.stringify({sel:!!s,options:s?s.options.length:0,"
                   "value:s?s.value:'',rows:document.querySelectorAll('.task-cb').length,"
                   "start:!!document.getElementById('startTaskBtn'),"
                   "summary:document.getElementById('runSummary').textContent});})()",
        "task_selection": "(function(){try{return JSON.stringify(buildTaskSelection());}"
                          "catch(e){return 'ERR:'+e;}})()",
        # 参数行(时长/正确率):mode = fixed|range|keep
        "param_set": "(function(){var kind='__KIND__',mi='__MODE__';"
                     "var row=document.querySelector('.prow[data-kind=\"'+kind+'\"]');"
                     "if(!row)return 'no-row';"
                     "var b=row.querySelector('.seg button[data-mode=\"'+mi+'\"]');"
                     "if(b&&!b.classList.contains('on'))b.click();"
                     "var lo=row.querySelector('[data-f=\"lo\"]'),hi=row.querySelector('[data-f=\"hi\"]'),"
                     "fx=row.querySelector('[data-f=\"fixed\"]');"
                     "if(mi==='fixed'&&fx){fx.value='__LO__';fx.dispatchEvent(new Event('input'));}"
                     "else if(mi!=='keep'&&lo){lo.value='__LO__';"
                     "if(hi&&'__INSHI__'==='1'){hi.value='__HI__';}"
                     "lo.dispatchEvent(new Event('input'));"
                     "if(hi&&'__INSHI__'==='1'){hi.dispatchEvent(new Event('input'));}}"
                     "return JSON.stringify({kind:kind,mode:mi,"
                     "duration:document.getElementById('duration').value,"
                     "accuracy:document.getElementById('accuracy').value,"
                     "msg:document.getElementById('accNote').textContent,"
                     "sum:document.querySelector('.p-sum[data-sum=\"params\"]').textContent});})()",
        # 参数行原始 DOM 状态(排查用)
        "param_dump": "(function(){var out={};['dur','acc'].forEach(function(k){"
                      "var row=document.querySelector('.prow[data-kind=\"'+k+'\"]');"
                      "if(!row){out[k]='no-row';return;}"
                      "var o={on:(row.querySelector('.seg button.on')||{}).dataset||null,"
                      "fixed:(row.querySelector('[data-f=\"fixed\"]')||{}).value||null,"
                      "lo:(row.querySelector('[data-f=\"lo\"]')||{}).value||null,"
                      "hi:(row.querySelector('[data-f=\"hi\"]')||{}).value||null};"
                      "out[k]=o;});"
                      "out.duration=document.getElementById('duration').value;"
                      "out.accuracy=document.getElementById('accuracy').value;"
                      "var err='';try{refreshParams();}catch(e){err=String(e);}"
                      "out.refreshError=err;out.after=document.getElementById('accuracy').value;"
                      "return JSON.stringify(out);})()",
    }

    @api.route("/js/<name>", methods=["POST"])
    def run(name):
        if freq.headers.get("X-Devtools") != "1":
            return jsonify(ok=False, error="forbidden"), 403
        tpl = actions.get(name)
        if not tpl:
            return jsonify(ok=False, error="unknown action"), 400
        args = freq.get_json(silent=True) or {}
        try:
            n = int(args.get("no", 0))
            s = int(args.get("sec", 0))
            if name == "check_sec":
                script = tpl.replace("__N__", str(n)).replace("__S__", str(s))
            elif name in ("check_unit", "unit_state"):
                script = tpl.replace("__N__", str(n))
            elif name == "toggle_panel":
                script = tpl.replace("__N__", str(args.get("n", "")).strip())
            elif name == "param_set":
                hi = str(args.get("hi", "")).strip()
                script = (tpl.replace("__KIND__", str(args.get("kind", "dur")))
                             .replace("__MODE__", str(args.get("mode", "range")))
                             .replace("__LO__", str(args.get("lo", "")))
                             .replace("__INSHI__", "1" if hi else "0")
                             .replace("__HI__", hi))
            else:
                script = tpl
            result = window.evaluate_js(script)
        except Exception as exc:  # 窗口未就绪等
            return jsonify(ok=False, error=repr(exc)), 500
        return jsonify(ok=True, result=result)

    threading.Thread(
        target=lambda: api.run(host=HOST, port=DEVTOOLS_PORT, threaded=True),
        daemon=True,
    ).start()
    print("devtools on %d" % DEVTOOLS_PORT)


def main():
    _redirect_streams()

    guard = _SingleInstance()
    if guard.already_running:
        if not guard.focus_existing():
            # 已有实例但窗口还没建出来(正在启动),给它一点时间
            for _ in range(10):
                time.sleep(0.5)
                if guard.focus_existing():
                    break
        return 0

    port = _pick_port(BASE_PORT)
    url = "http://%s:%d/" % (HOST, port)

    threading.Thread(target=_serve, args=(port,), daemon=True).start()

    if not _wait_ready(url):
        # 服务没起来也要让用户看见原因,而不是一个空白窗口
        import tkinter
        from tkinter import messagebox

        root = tkinter.Tk()
        root.withdraw()
        messagebox.showerror(
            APP_TITLE,
            "本地服务启动失败,无法打开界面。\n\n日志:%s" % LOG_PATH,
        )
        return 1

    import webview

    window = webview.create_window(
        APP_TITLE,
        url,
        width=1180,
        height=820,
        min_size=(900, 640),
        text_select=True,
    )
    webview.start(
        # 调试接口默认关闭:正式使用不需要,开着只是多一个本地端口。
        # 需要时设 WELEARN_DEVTOOLS=1 再启动。
        func=_install_devtools if os.environ.get("WELEARN_DEVTOOLS") == "1" else None,
        args=(window,) if os.environ.get("WELEARN_DEVTOOLS") == "1" else None,
        gui="edgechromium",
        icon=ICON_PATH if os.path.exists(ICON_PATH) else None,
        # private_mode 默认 True:每次启动都是全新临时 profile,localStorage 会被清空,
        # 面板折叠/参数选择等界面改动因此无法跨次保留。改成持久化并指定存储目录。
        private_mode=False,
        storage_path=os.path.join(LOG_DIR, "webview"),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
