# -*- coding: utf-8 -*-
"""Android 平台数据目录适配层 + 本机多账号数据隔离。

安卓上应用没有文件系统任意写权限，__file__ 所在目录也是只读的，
必须把数据文件放到应用私有目录（App.user_data_dir）。

多账号：注册登录后调用 set_current_user(username)，此后 get_out_path()
会把商品快照、成交缓存、历史、主题、巡检配置等全部路由到
<可写根目录>/users/<username>/ 下，实现按账号隔离。
"""
import os
import sys

IS_ANDROID = sys.platform == "android" or "ANDROID_ARGUMENT" in os.environ or "ANDROID_ENTRYPOINT" in os.environ

_current_user = None


def set_current_user(username):
    """设置当前登录账号；传 None 表示退出登录回到全局/旧路径模式。"""
    global _current_user
    _current_user = username or None


def get_current_user():
    return _current_user


def get_data_dir():
    """返回安卓端可写数据目录；非安卓平台返回 None（调用方沿用原路径）。"""
    if not IS_ANDROID:
        return None
    try:
        from jnius import autoclass

        Activity = autoclass("org.kivy.android.PythonActivity")
        return Activity.mActivity.getFilesDir().getAbsolutePath()
    except Exception:
        # python-for-android 也提供环境变量兜底
        home = os.environ.get("HOME") or os.environ.get("ANDROID_APP_PATH")
        if home:
            return home
        return None


def get_base_dir():
    """返回可写根目录：安卓为应用私有 files 目录，桌面调试为 android_app 目录。"""
    data_dir = get_data_dir()
    if data_dir:
        return data_dir
    return os.path.dirname(os.path.abspath(__file__))


def get_global_path(filename):
    """账号表 / 会话等全局文件（不与具体用户绑定）。"""
    return os.path.join(get_base_dir(), filename)


def get_user_dir(username=None):
    """返回指定账号的独立数据目录；未指定则取当前登录账号。"""
    u = username if username is not None else _current_user
    if not u:
        return None
    safe = "".join(ch for ch in str(u) if ch.isalnum() or ch in "_-")
    if not safe:
        return None
    return os.path.join(get_base_dir(), "users", safe)


def get_legacy_path(filename):
    """旧的单用户路径查找逻辑（仅兼容旧数据/首次迁移用）。"""
    data_dir = get_data_dir()
    if data_dir is not None:
        target = os.path.join(data_dir, filename)
        if os.path.exists(target):
            return target
        # 若可写目录暂无，检查 APK 解包出的 app 只读资源目录
        app_dir = os.path.dirname(os.path.abspath(__file__))
        app_target = os.path.join(app_dir, filename)
        if os.path.exists(app_target):
            return app_target
        return target
    if os.path.exists(filename):
        return os.path.abspath(filename)
    parent_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", filename)
    if os.path.exists(parent_path):
        return os.path.abspath(parent_path)
    return filename


def get_out_path(filename):
    """按平台与当前账号返回数据文件绝对路径。

    - 已登录账号：数据全部落在该账号独立目录（目录不存在则自动创建）；
    - 未登录 / 旧版本：沿用原单用户路径逻辑。
    """
    if _current_user:
        user_dir = get_user_dir(_current_user)
        if user_dir:
            os.makedirs(user_dir, exist_ok=True)
            return os.path.join(user_dir, filename)
    return get_legacy_path(filename)
