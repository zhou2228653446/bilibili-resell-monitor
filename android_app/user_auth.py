# -*- coding: utf-8 -*-
"""手机 App 本机账号体系：注册 / 登录 / 会话 / 多用户数据隔离。

- 账号表 users.json 与会话 session.json 存放在应用全局可写目录；
- 密码使用 PBKDF2-HMAC-SHA256 + 随机盐哈希，不存明文；
- 每个账号拥有独立数据目录 users/<用户名>/，切换账号自动切换数据视图；
- 首次注册的新账号会自动迁入旧版单用户数据（如存在）。
"""
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import sys
import time

import android_compat

USERS_FILE = "users.json"
SESSION_FILE = "session.json"
PBKDF2_ITERATIONS = 120_000
USERNAME_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff]{2,20}$")
LEGACY_DATA_FILES = [
    "3c_products.json",
    "3c_products.csv",
    "3c_products_history.csv",
    "deals_cache.json",
    "theme_config.json",
    "schedule_config.json",
    "pushed_alerts.json",
]


# ---------------------------------------------------------------- 存储基础
def _global_path(filename):
    return android_compat.get_global_path(filename)


def _atomic_write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _read_json(path, default):
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        print(f"[Auth] 读取 {os.path.basename(path)} 失败: {e}", file=sys.stderr)
    return default


def _load_users_doc():
    doc = _read_json(_global_path(USERS_FILE), {})
    if not isinstance(doc, dict) or not isinstance(doc.get("users"), dict):
        doc = {"users": {}}
    return doc


def _save_users_doc(doc):
    _atomic_write_json(_global_path(USERS_FILE), doc)


def _hash_password(password, salt_hex):
    salt = bytes.fromhex(salt_hex)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return digest.hex()


# ---------------------------------------------------------------- 账号操作
def list_users():
    """返回已注册用户名列表（按创建时间排序）。"""
    doc = _load_users_doc()
    users = doc.get("users", {})
    return sorted(users.keys(), key=lambda u: users[u].get("created_at", 0))


def username_exists(username):
    return username in _load_users_doc().get("users", {})


def validate_username(username):
    if not isinstance(username, str) or not USERNAME_RE.match(username):
        return "用户名需为 2-20 位字母/数字/中文/下划线/短横线"
    return None


def validate_password(password):
    if not isinstance(password, str) or len(password) < 4:
        return "密码至少 4 位"
    if len(password) > 64:
        return "密码不能超过 64 位"
    return None


def register(username, password):
    """注册账号。成功返回 (True, 用户名)，失败返回 (False, 错误信息)。"""
    username = (username or "").strip()
    err = validate_username(username) or validate_password(password)
    if err:
        return False, err

    doc = _load_users_doc()
    if username in doc["users"]:
        return False, "该用户名已被注册"

    is_first_user = len(doc["users"]) == 0
    salt = secrets.token_hex(16)
    doc["users"][username] = {
        "salt": salt,
        "hash": _hash_password(password, salt),
        "iterations": PBKDF2_ITERATIONS,
        "created_at": time.time(),
    }
    _save_users_doc(doc)
    os.makedirs(android_compat.get_user_dir(username), exist_ok=True)

    # 旧版单用户数据迁移：仅首个账号自动继承
    if is_first_user:
        _migrate_legacy_data(username)

    return True, username


def _migrate_legacy_data(username):
    """把旧版单用户数据复制到新账号目录（不删除旧文件，保留兜底）。"""
    target_dir = android_compat.get_user_dir(username)
    if not target_dir:
        return
    for name in LEGACY_DATA_FILES:
        if android_compat.IS_ANDROID:
            src = android_compat.get_legacy_path(name)
        else:
            # 桌面预览只取 android_app 自身目录，避免误抓仓库根目录的看板大数据
            src = os.path.join(android_compat.get_base_dir(), name)
        if not src or not os.path.isfile(src):
            continue
        dst = os.path.join(target_dir, name)
        if os.path.abspath(src) == os.path.abspath(dst) or os.path.exists(dst):
            continue
        try:
            shutil.copy2(src, dst)
        except Exception as e:
            print(f"[Auth] 迁移旧数据 {name} 失败: {e}", file=sys.stderr)


def verify_login(username, password):
    """校验用户名密码，不修改会话。返回 (True, 用户名) 或 (False, 错误信息)。"""
    username = (username or "").strip()
    if not username or not password:
        return False, "请输入用户名和密码"
    users = _load_users_doc().get("users", {})
    rec = users.get(username)
    if not rec:
        return False, "账号不存在，请先注册"
    salt = rec.get("salt", "")
    expected = rec.get("hash", "")
    try:
        actual = _hash_password(password, salt)
    except Exception:
        return False, "账号数据异常，请重新注册"
    if not hmac.compare_digest(actual, expected):
        return False, "密码不正确"
    return True, username


# ---------------------------------------------------------------- 会话与当前用户
def get_session_user():
    """读取持久化会话中的用户名（不校验是否仍存在）。"""
    data = _read_json(_global_path(SESSION_FILE), {})
    if isinstance(data, dict):
        return data.get("username") or None
    return None


def restore_session():
    """启动时恢复登录态：会话有效则设为当前用户并返回用户名。"""
    username = get_session_user()
    if not username:
        return None
    if not username_exists(username):
        clear_session()
        return None
    android_compat.set_current_user(username)
    return username


def login(username, password):
    """校验并登录：写会话、切换当前用户数据目录。成功返回 (True, 用户名)。"""
    ok, result = verify_login(username, password)
    if not ok:
        return False, result
    username = result
    _atomic_write_json(_global_path(SESSION_FILE), {
        "username": username,
        "login_at": time.time(),
    })
    android_compat.set_current_user(username)
    os.makedirs(android_compat.get_user_dir(username), exist_ok=True)
    return True, username


def logout():
    """退出登录：清会话、解除当前用户数据目录绑定。"""
    clear_session()
    android_compat.set_current_user(None)


def clear_session():
    path = _global_path(SESSION_FILE)
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception as e:
        print(f"[Auth] 清除会话失败: {e}", file=sys.stderr)



# ---------------------------------------------------------------- VIP 会员（本地模拟）
VIP_DEFAULT_DAYS = 30


def _get_username(username=None):
    return username or android_compat.get_current_user()


def get_vip_status(username=None):
    """返回当前账号的 VIP 状态（本地模拟会员，无真实支付）。"""
    username = _get_username(username)
    result = {
        "is_vip": False,
        "expires_at": 0.0,
        "days_left": 0,
        "plan": "",
    }
    if not username:
        return result
    rec = _load_users_doc().get("users", {}).get(username)
    if not rec:
        return result
    expires_at = float(rec.get("vip_expires_at", 0) or 0)
    now = time.time()
    if expires_at > now:
        result["is_vip"] = True
        result["expires_at"] = expires_at
        result["days_left"] = max(1, int(math.ceil((expires_at - now) / 86400.0)))
        result["plan"] = rec.get("vip_plan") or "VIP 会员"
    return result


def is_vip(username=None):
    return get_vip_status(username)["is_vip"]


def activate_vip(username=None, days=VIP_DEFAULT_DAYS):
    """模拟开通/续费 VIP：直接叠加有效期，不涉及任何支付流程。"""
    username = _get_username(username)
    if not username:
        return False, "未登录"
    doc = _load_users_doc()
    rec = doc.get("users", {}).get(username)
    if not rec:
        return False, "账号不存在"
    now = time.time()
    base = max(now, float(rec.get("vip_expires_at", 0) or 0))
    rec["vip_expires_at"] = base + int(days) * 86400
    rec["vip_plan"] = f"模拟 VIP 会员 · {int(days)} 天"
    _save_users_doc(doc)
    return True, f"VIP 会员已开通（{int(days)} 天）"


def cancel_vip(username=None):
    """取消 VIP（测试用，立即恢复普通用户状态）。"""
    username = _get_username(username)
    if not username:
        return False, "未登录"
    doc = _load_users_doc()
    rec = doc.get("users", {}).get(username)
    if not rec:
        return False, "账号不存在"
    rec["vip_expires_at"] = 0
    rec["vip_plan"] = ""
    _save_users_doc(doc)
    return True, "已取消 VIP"

def change_password(username, old_password, new_password):
    """修改密码。成功返回 (True, 提示)，失败返回 (False, 错误)。"""
    ok, result = verify_login(username, old_password)
    if not ok:
        return False, "原密码不正确"
    err = validate_password(new_password)
    if err:
        return False, err
    doc = _load_users_doc()
    rec = doc.get("users", {}).get(username)
    if not rec:
        return False, "账号不存在"
    salt = secrets.token_hex(16)
    rec["salt"] = salt
    rec["hash"] = _hash_password(new_password, salt)
    rec["iterations"] = PBKDF2_ITERATIONS
    _save_users_doc(doc)
    return True, "密码已修改"


def delete_account(username, password):
    """注销账号并删除其独立数据目录（需密码确认）。"""
    ok, result = verify_login(username, password)
    if not ok:
        return False, "密码不正确，无法注销"
    doc = _load_users_doc()
    rec = doc.get("users", {}).pop(username, None)
    if not rec:
        return False, "账号不存在"
    _save_users_doc(doc)
    user_dir = android_compat.get_user_dir(username)
    if user_dir and os.path.isdir(user_dir):
        try:
            shutil.rmtree(user_dir)
        except Exception as e:
            print(f"[Auth] 删除账号数据目录失败: {e}", file=sys.stderr)
    if get_session_user() == username:
        logout()
    return True, "账号已注销"
