"""账号与登录态持久化(桌面版内部模块)。

Windows 上用 DPAPI(CryptProtectData)加密后落盘,只有当前 Windows 用户
能解开;换机器或换用户都解不开。文件位置:
    %LOCALAPPDATA%\\WelearnHelper\\profile.bin

存两样东西:
1. 账号 + 密码 → 下次打开自动填好、可一键登录
2. Cookie jar  → 打开时先试「恢复会话」,有效就不必重新登录

任何一步失败都静默降级为「没有保存」,不影响正常使用。
"""
import json
import os

CONFIG_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "WelearnHelper"
)
PROFILE_PATH = os.path.join(CONFIG_DIR, "profile.bin")
_ENTROPY = b"WelearnHelper.Desktop.v1"


# ---------------------------------------------------------------- DPAPI


def _dpapi(protect: bool, data: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    def _blob(buf):
        blob = DATA_BLOB()
        blob.cbData = len(buf)
        blob.pbData = ctypes.cast(
            ctypes.create_string_buffer(buf, len(buf)), ctypes.POINTER(ctypes.c_char)
        )
        return blob

    src = _blob(data)
    ent = _blob(_ENTROPY)
    out = DATA_BLOB()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    if protect:
        ok = fn(ctypes.byref(src), None, ctypes.byref(ent), None, None, 0, ctypes.byref(out))
    else:
        ok = fn(ctypes.byref(src), None, ctypes.byref(ent), None, None, 0, ctypes.byref(out))
    if not ok:
        raise OSError("DPAPI 调用失败: %d" % ctypes.get_last_error())
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def _read_profile() -> dict:
    """读取档案。用 JSON 而非 pickle:pickle 反序列化可执行任意代码,
    而这个文件虽在本机,也没必要留这种风险。"""
    try:
        with open(PROFILE_PATH, "rb") as fh:
            raw = _dpapi(False, fh.read())
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_profile(data: dict) -> None:
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        blob = _dpapi(True, json.dumps(data, ensure_ascii=False).encode("utf-8"))
        tmp = PROFILE_PATH + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(blob)
        os.replace(tmp, PROFILE_PATH)
    except Exception as exc:
        print("保存账号失败(忽略): %r" % (exc,))


# ------------------------------------------------------------- 对外接口


def save_credentials(username: str, password: str) -> None:
    # 明显无效的值不落盘:短用户名/空密码只会让下次自动登录失败
    if not username or not password or len(str(username)) < 3 or len(str(password)) < 3:
        return
    data = _read_profile()
    data["username"] = username
    data["password"] = password
    _write_profile(data)


def load_credentials():
    data = _read_profile()
    u, p = data.get("username"), data.get("password")
    return (u, p) if u and p else (None, None)


def clear_credentials() -> None:
    data = _read_profile()
    data.pop("username", None)
    data.pop("password", None)
    _write_profile(data)


def save_cookies(jar) -> None:
    """把 tls_client 的 cookie jar 存下来(跨进程恢复登录态)。"""
    try:
        cookies = [
            {
                "name": c.name,
                "value": c.value,
                "domain": c.domain,
                "path": c.path or "/",
                "secure": bool(c.secure),
            }
            for c in jar
        ]
        data = _read_profile()
        data["cookies"] = cookies
        data["cookies_at"] = _now()
        _write_profile(data)
    except Exception as exc:
        print("保存登录态失败(忽略): %r" % (exc,))


def restore_cookies(jar) -> int:
    """把存下来的 cookie 灌回 jar,返回恢复条数。"""
    try:
        cookies = _read_profile().get("cookies") or []
        for c in cookies:
            jar.set(c["name"], c["value"], domain=c["domain"], path=c.get("path") or "/")
        return len(cookies)
    except Exception as exc:
        print("恢复登录态失败(忽略): %r" % (exc,))
        return 0


def clear_cookies() -> None:
    data = _read_profile()
    data.pop("cookies", None)
    data.pop("cookies_at", None)
    _write_profile(data)


def save_schedule(data: dict) -> None:
    """保存定时刷课设置(含到点时刷什么的快照)。"""
    try:
        prof = _read_profile()
        prof["schedule"] = data
        _write_profile(prof)
    except Exception as exc:
        print("保存定时设置失败(忽略): %r" % (exc,))


def load_schedule() -> dict:
    try:
        return _read_profile().get("schedule") or {}
    except Exception:
        return {}



def _now() -> str:
    import time

    return time.strftime("%Y-%m-%d %H:%M:%S")
