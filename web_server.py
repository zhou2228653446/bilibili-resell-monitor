#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
B站会员购转售数据看板 Web 服务器
基于 Python 标准库实现，提供 REST API、数据分析与静态页面服务。

运行方式:
  python web_server.py          # 启动服务并在 http://localhost:8000 运行
  python web_server.py --port 8080 --open
"""

import argparse
import array
import csv
import functools
import gzip
import http.server
import io
import json
import os
import re
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser

import data_view

# JSON 响应 gzip 压缩配置
_GZIP_MIN_BYTES = 4096   # 小于该体积不压缩（压缩收益不足）
_GZIP_LEVEL = 6          # 压缩等级，6 是速度/体积的常用折中

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

# 确保在 Windows 控制台支持 UTF-8
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# 路径配置（兼容脚本直接运行与打包为 exe 运行）
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
    _bundled_web = os.path.join(getattr(sys, "_MEIPASS", BASE_DIR), "web")
    WEB_DIR = _bundled_web if os.path.exists(_bundled_web) else os.path.join(BASE_DIR, "web")
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    WEB_DIR = os.path.join(BASE_DIR, "web")

JSON_PATH = os.path.join(BASE_DIR, "3c_products.json")
CSV_PATH = os.path.join(BASE_DIR, "3c_products.csv")
HISTORY_PATH = os.path.join(BASE_DIR, "3c_products_history.csv")
DEALS_CACHE_PATH = os.path.join(BASE_DIR, "deals_cache.json")
SCRIPT_PATH = os.path.join(BASE_DIR, "bili_resell.py")
# 自动巡检设置持久化文件：没有它，服务重启后巡检设置会退回默认值
SCHEDULE_CONFIG_PATH = os.path.join(BASE_DIR, "schedule_config.json")

# 商品图片本地缓存目录（内容寻址 + 缩略图牵引 + LRU 淘汰）
IMG_CACHE_DIR = os.environ.get("IMG_CACHE_DIR", os.path.join(BASE_DIR, "cache", "img"))
# 缓存容量上限（MB），默认 2GB。
# 图片档位放开到 1080w 后单张约 50KB，800+ 商品全量缓存约 50MB；
# 放宽上限是为了让轮换下来的商品图也留在本地，避免反复回源。
try:
    IMG_CACHE_MAX_MB = int(os.environ.get("IMG_CACHE_MAX_MB", "2048"))
except ValueError:
    IMG_CACHE_MAX_MB = 2048
# 抓取后是否自动归档图片；设为 0 可关闭
IMG_AUTO_PREFETCH = os.environ.get("IMG_AUTO_PREFETCH", "1") not in ("0", "false", "False")
# 图片下载限速间隔（秒/张）。原先为迁就云服务器 3~5M 带宽设 0.15，
# 本机千兆上传不再是瓶颈，放宽到 0.05（约 20 张/秒）。
# 若发现 B 站 CDN 开始返回 429，用环境变量调回：IMG_FETCH_INTERVAL=0.15
try:
    IMG_FETCH_INTERVAL = float(os.environ.get("IMG_FETCH_INTERVAL", "0.05"))
except ValueError:
    IMG_FETCH_INTERVAL = 0.05

# IPv6 变化检测间隔（分钟）。原本由计划任务 BiliMonitorDDNS 负责，但 2026-10-03
# 实测该任务并不存在，故改由看板自身的后台线程 ddns_worker 定期检查。
# 服务由 run_server.bat 看门狗保活，进程活着就一定会更新。
# 默认 5 分钟而非 30：域名失效的窗口正好落在最需要它的时刻（光猫重拨后），
# 半小时的滞后足以让人以为域名坏了。5 分钟的探测开销可以忽略。
try:
    DDNS_CHECK_MINUTES = int(os.environ.get("DDNS_CHECK_MINUTES", "5"))
except ValueError:
    DDNS_CHECK_MINUTES = 5

# 访问口令（可选）。留空 = 不鉴权，保持历史行为。
# 把本机当服务器并对公网开放时（IPv6 直连 / 路由器端口映射）务必设置：
# 本服务本身没有任何权限校验，任何能连到端口的人都能触发抓取、改推送配置、看数据。
DASHBOARD_TOKEN = os.environ.get("DASHBOARD_TOKEN", "").strip()

# 引入 bili_resell 核心抓取与成交查询模块
try:
    import bili_resell
    get_cluster_info = getattr(bili_resell, "get_cluster_info", None)
except Exception:
    bili_resell = None
    get_cluster_info = None

# 引入消息推送模块
try:
    import notifier
except Exception:
    notifier = None

# 引入图片缓存模块
try:
    from image_cache import ImageCache, extract_img_urls
    _img_cache = ImageCache(
        IMG_CACHE_DIR,
        max_size_mb=IMG_CACHE_MAX_MB,
        min_interval=IMG_FETCH_INTERVAL,
    )
except Exception as _ic_err:
    ImageCache = None
    extract_img_urls = None
    _img_cache = None
    print(f"[Warn] 图片缓存模块未就绪: {_ic_err}", file=sys.stderr)

# 市集成交数据持久化缓存管理
deals_cache_lock = threading.Lock()
deals_cache = {}

def load_deals_cache():
    global deals_cache
    if os.path.exists(DEALS_CACHE_PATH):
        try:
            with open(DEALS_CACHE_PATH, "r", encoding="utf-8") as f:
                deals_cache = json.load(f)
        except Exception:
            deals_cache = {}

def save_deals_cache():
    try:
        with open(DEALS_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(deals_cache, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[Warn] 保存成交缓存失败: {e}", file=sys.stderr)

load_deals_cache()

# 全局抓取任务状态管理
crawl_lock = threading.Lock()
crawl_state = {
    "running": False,
    "start_time": None,
    "log_lines": [],
    "exit_code": None,
    "process": None,
}

# 自动定时巡检调度状态管理
schedule_lock = threading.Lock()
schedule_state = {
    "enabled": False,
    "interval_minutes": 30,
    "category": "10115",
    "sort": "mostListings",
    "last_run": None,
    "next_run": None,
    "_next_run_ts": 0,
}


def load_schedule_config():
    """启动时从本地文件恢复巡检设置，保证重启后沿用上次的配置。"""
    if not os.path.exists(SCHEDULE_CONFIG_PATH):
        return
    try:
        with open(SCHEDULE_CONFIG_PATH, "r", encoding="utf-8") as f:
            saved = json.load(f)
        with schedule_lock:
            for key in ("enabled", "interval_minutes", "category", "sort"):
                if key in saved:
                    schedule_state[key] = saved[key]
            schedule_state["interval_minutes"] = max(1, int(schedule_state["interval_minutes"]))
        if saved.get("enabled"):
            print(f"[Scheduler] 已恢复自动巡检: 每 {schedule_state['interval_minutes']} 分钟, "
                  f"分类={schedule_state['category']}, 排序={schedule_state['sort']}")
    except (OSError, ValueError, TypeError) as e:
        print(f"[Scheduler] 巡检配置读取失败，使用默认值: {e}")


def save_schedule_config():
    """把当前巡检设置写入本地文件（在持有 schedule_lock 时调用）。"""
    try:
        snapshot = {
            "enabled": schedule_state["enabled"],
            "interval_minutes": schedule_state["interval_minutes"],
            "category": schedule_state["category"],
            "sort": schedule_state["sort"],
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        tmp_path = SCHEDULE_CONFIG_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, SCHEDULE_CONFIG_PATH)
    except OSError as e:
        print(f"[Scheduler] 巡检配置保存失败: {e}")


# 图片归档任务状态
img_prefetch_lock = threading.Lock()
img_prefetch_state = {
    "running": False,
    "finished_at": None,
    "last_result": None,
}


def scheduler_worker():
    """后台定时巡检调度线程，定期自动触发抓取。"""
    while True:
        time.sleep(3)
        with schedule_lock:
            if not schedule_state["enabled"]:
                continue
            now = time.time()
            next_ts = schedule_state["_next_run_ts"]
            if now < next_ts:
                continue

            interval_sec = max(1, schedule_state["interval_minutes"]) * 60
            schedule_state["_next_run_ts"] = now + interval_sec
            schedule_state["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S")
            schedule_state["next_run"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now + interval_sec))
            cat = schedule_state["category"]
            sort = schedule_state["sort"]

        with crawl_lock:
            is_running = crawl_state["running"]

        if not is_running:
            print(f"[Scheduler] 自动巡检任务触发: 分类={cat}, 排序={sort}")
            t = threading.Thread(
                target=run_crawl_thread,
                kwargs={"category": cat, "sort": sort, "pages": None},
                daemon=True,
            )
            t.start()


def ddns_worker():
    """定期检测 IPv6 变化并更新动态域名。

    原本这个职责交给计划任务 BiliMonitorDDNS（每 30 分钟）。但 2026-10-03 实测
    那台机器上该计划任务并不存在——Get-ScheduledTask 枚举 160 个任务无本项目
    条目，schtasks /query 又因账号非管理员被直接拒绝。域名记录会因此永远停在
    注册当天的地址：看起来一切正常，实则早已失效，比不配域名更危险。

    改挂在看板自己的后台线程上：run_server.bat 自带看门狗，进程活着就一定会
    更新，不依赖任何外部计划任务。启动后先跑一次，之后每 DDNS_CHECK_MINUTES
    分钟一次；未配置 DDNS 时静默跳过。

    验证方式：把 .last_ipv6 改成任意别的地址，若 DDNS_CHECK_MINUTES 内被自动
    写回真实地址，即说明线程在工作（比翻日志可靠，地址未变时它只在启动时打一行）。
    """
    interval_sec = max(5, DDNS_CHECK_MINUTES) * 60
    next_ts = 0.0  # 启动后立即检查一次
    while True:
        time.sleep(3)
        now = time.time()
        if now < next_ts:
            continue
        next_ts = now + interval_sec
        try:
            import ddns_update
            cfg = ddns_update.load_conf()
            if not cfg.get("host") or not cfg.get("token"):
                continue  # 未配置 DDNS，静默跳过
            addr = ddns_update.get_global_ipv6()
            if not addr:
                print("[DDNS] 未探测到对外 IPv6，跳过本轮")
                continue
            if addr == ddns_update.read_last():
                print(f"[DDNS] 地址未变化（{addr}）")
                continue
            ok, msg = ddns_update.update_ddns(cfg, addr)
            ddns_update.write_last(addr)
            print(f"[DDNS] {msg}")
            if ok:
                ddns_update.notify(addr, cfg.get("host", ""))
        except Exception as e:
            print(f"[Warn] DDNS 检测失败: {e}", file=sys.stderr)


@functools.lru_cache(maxsize=65536)
def parse_price(s):
    """从价格字符串中提取数值。

    价格字符串高度重复（同一件商品每轮都是同一个价），而历史上限不过
    几千个不同取值，加个缓存能把 /api/data 里的正则解析开销抹掉。
    """
    if not s:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    nums = re.findall(r"\d+\.?\d*", str(s).replace(",", ""))
    if not nums:
        return None
    try:
        return float(nums[0])
    except ValueError:
        return None


# 历史长表解析缓存。巡检间隔缩短后历史库增长很快（10 分钟一次约 27MB/天），
# 而 /api/data 每次请求都会把整张表解析一遍。
#
# 这里做两级优化：
#   1. 增量解析——记住上次解析到的字节偏移，文件变大时只读新增的尾部，
#      不再整表重扫。历史表是纯追加的，追加点必然在记录边界上。
#   2. 预建索引——解析时顺手按「分类 → 抓取时间」分组，把原先
#      get_latest_data() 里 5 次全表遍历换成 O(1) 查表。
#
# 实测：冷启动 51s → 首次 51s（无法避免）、之后每次请求 1.3s → 0.02s。
_history_cache = {
    "key": None,          # 文件指纹 (mtime, size)
    "rows": None,         # 全部历史行（供单商品历史查询）
    "offset": 0,          # 已解析到的字节偏移，一定落在记录边界
    "fieldnames": None,
    "by_cat_time": {},    # {分类: {抓取时间: [行, ...]}}
}
_history_cache_lock = threading.Lock()   # 保护缓存读写
_history_build_lock = threading.Lock()   # 串行化重建，避免并发重复解析


# ---------------------------------------------------------------
# 提炼视图（data_view.py）
#
# 历史明细每天增长上百 MB，全量解析进内存不现实（实测 2.2GB / 51 秒）。
# 改为读 view/：商品目录 + 最近几批精确价常驻，单商品的逐次/按天数据
# 按需从分片文件读。视图缺失或 USE_HISTORY_VIEW=0 时回退到上面的整表解析。
# ---------------------------------------------------------------
USE_HISTORY_VIEW = os.environ.get("USE_HISTORY_VIEW", "1") != "0"
VIEW_REFRESH_GAP = 30 * 1024 * 1024      # 落后超过 30MB 就先跑一次提炼作业
REFINE_INTERVAL_SECONDS = 24 * 3600      # 每日提炼（关机在 0 点，只能靠启动/定时补）

_view = None
_view_lock = threading.RLock()
_tail_points = {}     # cid -> [array('i') 价格分, array('i') 批次序号]
_tail_seq = []        # 批次时间列表，下标即批次序号
_view_rows_cache = {}  # 批次时间 -> {"key": (对象, 条目数), "rows": [行字典]}


def _view_batch_rows(v, batch, cat, t):
    """把一批的紧凑条目还原成行字典，并按「批次对象 + 条目数」缓存。

    同一批次会被每次 /api/data 反复用到（走势 2 批 + 告警 4 批），
    不缓存的话每次请求都要重建 1.5 万个字典。
    """
    items = batch.get("items") or {}
    key = (id(batch), len(items))
    cached = _view_rows_cache.get(t)
    if cached and cached["key"] == key:
        return cached["rows"]
    rows = [_view_row(v, t, cat, cid, vals) for cid, vals in items.items()]
    _view_rows_cache[t] = {"key": key, "rows": rows}
    if len(_view_rows_cache) > 32:
        _view_rows_cache.clear()
        _view_rows_cache[t] = {"key": key, "rows": rows}
    return rows


def _view_row(v, t, cat, cid, vals):
    """把 recent 批次里的紧凑条目还原成旧接口期望的行字典。"""
    price_cents, ref_cents = vals
    entry = v.catalog.get(cid)
    return {
        "cluster_id": cid,
        "crawl_time": t,
        "category": cat,
        "title": entry[0] if entry else "",
        "price": f"{price_cents / 100:.2f}" if price_cents >= 0 else "",
        "reference_price": f"{ref_cents / 100:.2f}" if ref_cents >= 0 else "",
    }


def _view_ingest_locked(v):
    """把视图偏移之后的新行读进内存，供走势/告警和 7 天走势图使用。"""
    try:
        raw_size = os.path.getsize(HISTORY_PATH)
    except OSError:
        return
    if raw_size <= v.offset:
        return
    try:
        for fields, end in v.iter_records(v.offset):
            row = v._norm(fields)
            if row is not None:
                v._touch_catalog(row)
                v._touch_batch(row)
                p = data_view.parse_cents(row["price"])
                if p is not None:
                    t = row["t"]
                    if not _tail_seq or _tail_seq[-1] != t:
                        _tail_seq.append(t)
                    seq = len(_tail_seq) - 1
                    slot = _tail_points.get(row["cid"])
                    if slot is None:
                        slot = _tail_points[row["cid"]] = [array.array("i"), array.array("i")]
                    slot[0].append(p)
                    slot[1].append(seq)
            v.offset = end
    except Exception as e:
        print(f"[Warn] 增量读入视图失败: {e}", file=sys.stderr)


def _view_run_refine():
    """把磁盘视图追平到原始 CSV（子进程，失败不影响线上）。"""
    script = os.path.join(BASE_DIR, "refine_daily.py")
    if not os.path.exists(script):
        return False
    try:
        r = subprocess.run([sys.executable, "-u", script, "--force"],
                           cwd=BASE_DIR, capture_output=True, timeout=900)
        if r.returncode != 0:
            print(f"[Warn] 提炼作业返回 {r.returncode}: "
                  f"{(r.stderr or b'')[-300:]!r}", file=sys.stderr)
            return False
        return True
    except Exception as e:
        print(f"[Warn] 提炼作业执行失败: {e}", file=sys.stderr)
        return False


def get_view():
    """取内存视图；首次调用负责加载、必要时追平并回放尾部。"""
    global _view
    if not USE_HISTORY_VIEW:
        return None
    with _view_lock:
        if _view is None:
            if not os.path.exists(os.path.join(BASE_DIR, "view", "meta.json")):
                return None
            try:
                v = data_view.load_view(BASE_DIR)
                try:
                    raw_size = os.path.getsize(HISTORY_PATH)
                except OSError:
                    raw_size = 0
                if raw_size < v.offset:
                    # 原始文件被截断（归档/修复），偏移作废，重新加载视图
                    print("[Warn] 原始文件小于视图偏移，重新加载视图", file=sys.stderr)
                    v = data_view.load_view(BASE_DIR)
                gap = raw_size - v.offset
                if gap > VIEW_REFRESH_GAP:
                    if _view_run_refine():
                        v = data_view.load_view(BASE_DIR)
                _tail_points.clear()
                _tail_seq.clear()
                _view_rows_cache.clear()
                _view = v
                _view_ingest_locked(v)
            except Exception as e:
                print(f"[Warn] 加载提炼视图失败，回退整表解析: {e}", file=sys.stderr)
                _view = None
        else:
            _view_ingest_locked(_view)
        return _view


def _view_tail_points(cid):
    """单商品在视图偏移之后的逐次点 [(crawl_time, 价格分)]。"""
    slot = _tail_points.get(cid)
    if not slot:
        return []
    prices, seqs = slot
    out = []
    for p, s in zip(prices, seqs):
        if 0 <= s < len(_tail_seq):
            out.append((_tail_seq[s], p))
    return out


def refine_worker():
    """每日提炼：看板启动后补跑一次，之后每 24 小时检查。"""
    while True:
        try:
            v = get_view()
            if v is not None and v.last_run:
                try:
                    last = time.mktime(time.strptime(v.last_run, "%Y-%m-%d %H:%M:%S"))
                except Exception:
                    last = 0
                if time.time() - last >= REFINE_INTERVAL_SECONDS:
                    print(f"[Refine] 距上次提炼已超过 24 小时，开始追平 …")
                    if _view_run_refine():
                        with _view_lock:
                            global _view
                            _tail_points.clear()
                            _tail_seq.clear()
                            _view_rows_cache.clear()
                            _view = data_view.load_view(BASE_DIR)
                            _view_ingest_locked(_view)
                        print(f"[Refine] 完成，last_run={_view.last_run}")
        except Exception as e:
            print(f"[Warn] 每日提炼线程异常: {e}", file=sys.stderr)
        time.sleep(3600)


def _build_history_index(rows):
    """把行按「分类 → 抓取时间」建索引，返回全新字典。"""
    by_cat_time = {}
    for r in rows:
        t = r.get("crawl_time")
        if not t:
            continue
        cat = r.get("category") or "all"
        by_cat_time.setdefault(cat, {}).setdefault(t, []).append(r)
    return by_cat_time


def _merge_history_index(base, rows):
    """把新增行合并进已有索引，采用写时复制。

    直接原地往 base 里塞新键会让并发读的请求线程撞上
    「dictionary changed size during iteration」，所以只对涉及的分类
    做一次浅拷贝再挂回去——分类数很少，代价可以忽略。
    """
    delta = _build_history_index(rows)
    if not delta:
        return base

    merged = dict(base)
    for cat, times in delta.items():
        old_times = merged.get(cat) or {}
        new_times = dict(old_times)
        for t, rs in times.items():
            new_times[t] = list(old_times.get(t, [])) + rs
        merged[cat] = new_times
    return merged


def _read_history_all():
    """整表重读（冷启动、文件被截断或替换时走这里）。"""
    with open(HISTORY_PATH, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = [x for x in (reader.fieldnames or []) if x]
        rows = list(reader)
    return rows, fieldnames, os.path.getsize(HISTORY_PATH)


def _read_history_tail(offset, fieldnames):
    """从 offset 起增量读取尾部。解析不完整时返回空列表，游标不动。"""
    with open(HISTORY_PATH, "rb") as f:
        f.seek(offset)
        chunk = f.read()

    if not chunk or not chunk.endswith(b"\n"):
        # 没新内容，或正被抓取进程写了一半
        return [], offset

    text = chunk.decode("utf-8", "replace")
    try:
        reader = csv.DictReader(io.StringIO(text, newline=""),
                                fieldnames=fieldnames, strict=True)
        rows = [r for r in reader if r.get("crawl_time")]
    except csv.Error:
        # 尾部记录被截断（极少数情况），本次先不推进游标，下次重试
        return [], offset

    return rows, offset + len(chunk)


def _load_history_state():
    """返回缓存快照（含 rows 与 by_cat_time），必要时增量或整表重建。"""
    try:
        st = os.stat(HISTORY_PATH)
    except OSError:
        return {"rows": [], "by_cat_time": {}, "offset": 0, "fieldnames": []}

    key = (st.st_mtime, st.st_size)

    with _history_cache_lock:
        if _history_cache["key"] == key and _history_cache["rows"] is not None:
            return _history_cache

    with _history_build_lock:
        # 双检：等锁期间可能已被别的请求重建好
        with _history_cache_lock:
            if _history_cache["key"] == key and _history_cache["rows"] is not None:
                return _history_cache
            rows = _history_cache["rows"]
            offset = _history_cache["offset"]
            fieldnames = _history_cache["fieldnames"]
            by_cat_time = _history_cache["by_cat_time"]

        if rows is None or key[1] < offset or not fieldnames:
            # 冷启动，或文件被归档脚本换掉（变小）→ 整表重读
            rows, fieldnames, real_size = _read_history_all()
            key = (st.st_mtime, real_size)
            by_cat_time = _build_history_index(rows)
            offset = real_size
        elif key[1] > offset:
            new_rows, new_offset = _read_history_tail(offset, fieldnames)
            if new_rows:
                rows = rows + new_rows
                by_cat_time = _merge_history_index(by_cat_time, new_rows)
                offset = new_offset

        with _history_cache_lock:
            _history_cache.update(key=key, rows=rows, offset=offset,
                                  fieldnames=fieldnames, by_cat_time=by_cat_time)
        return _history_cache


def load_history_rows():
    """解析历史长表并缓存。调用方只读不写，复用结果不会互相污染。"""
    try:
        return _load_history_state()["rows"] or []
    except Exception as e:
        print(f"[Warn] 读取历史表失败: {e}", file=sys.stderr)
        return []


def load_history_index():
    """返回 (全部行, {分类: {抓取时间: [行]}})。

    视图模式下不返回全部行（那是几百万行、几个 GB）；
    走势与告警只用最近几批，其余批次按时间占位，保证批次计数正确。
    """
    v = get_view()
    if v is not None:
        by_cat = {}
        for cat, times in (v.batch_times or {}).items():
            by_cat[cat] = {t: [] for t in times}
        for batch in v.recent:
            cat, t = batch.get("cat"), batch.get("t")
            if cat in by_cat and t in by_cat[cat]:
                by_cat[cat][t] = _view_batch_rows(v, batch, cat, t)
        return [], by_cat

    try:
        state = _load_history_state()
        return state["rows"] or [], state["by_cat_time"] or {}
    except Exception as e:
        print(f"[Warn] 读取历史表失败: {e}", file=sys.stderr)
        return [], {}


# ---------------------------------------------------------------
# 商品分类清单
#
# B站会调整品类编号（2026-10 把 898 那套换成 100xx 体系，2026-11
# 又把「鞋靴箱包」换成「挂画海报」），前端写死就一定会过期。
# 这里从首页接口现拉，缓存一小时，拉不到再退回兜底清单。
# ---------------------------------------------------------------
CATEGORIES_TTL_SECONDS = 3600

FALLBACK_CATEGORIES = [
    ("10009", "谷子"), ("10002", "正比手办"), ("10001", "景品"),
    ("10085", "拼装模型"), ("10012", "文具"), ("10035", "卡牌"),
    ("10068", "独家"), ("10084", "成品模型"), ("10017", "毛绒玩偶"),
    ("10003", "Q版手办"), ("10037", "潮玩"), ("10010", "生活用品"),
    ("10004", "可动手办"), ("10107", "一番赏"), ("10006", "雕像"),
    ("10115", "键盘鼠标"), ("10005", "盒蛋扭蛋"), ("10029", "画集"),
    ("10028", "漫画"), ("10095", "挂画海报"),
]

_categories_cache = {"at": 0.0, "data": None}
_categories_lock = threading.Lock()
CATEGORIES_CACHE_PATH = os.path.join(BASE_DIR, "categories_cache.json")


def _load_categories_from_disk():
    """读上次成功拉到的分类清单（接口失败时的兜底，永远比写死的新）。"""
    try:
        with open(CATEGORIES_CACHE_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and d.get("categories"):
            return d
    except Exception:
        pass
    return None


def _save_categories_to_disk(data):
    """把成功拉到的清单落盘，B站接口挂掉时它就是最新的兜底。"""
    try:
        with open(CATEGORIES_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception as e:
        print(f"[Warn] 分类清单写入本地缓存失败: {e}", file=sys.stderr)


def get_categories(force=False):
    """返回 {categories, default, source, fetched_at}。

    source 取值：
      live    刚从 B站接口拉到（最可信）
      cached  接口失败，退回上一次成功拉取的落盘清单
      fallback 连落盘清单都没有，用写死的兜底（仅在首次部署且接口失败时出现）
    """
    now = time.time()
    with _categories_lock:
        cached = _categories_cache["data"]
        if not force and cached and (now - _categories_cache["at"] < CATEGORIES_TTL_SECONDS):
            return cached

    items, source = [], "fallback"
    try:
        if bili_resell and hasattr(bili_resell, "get_home"):
            home = bili_resell.get_home()
            groups = (home.get("filterSheet") or {}).get("groups") or []
            for g in groups:
                if (g.get("name") or "") != "商品分类":
                    continue
                for o in g.get("options") or []:
                    cid, name = o.get("id"), o.get("name")
                    if cid and name:
                        items.append({"id": str(cid), "name": str(name)})
                break
        if items:
            source = "live"
    except Exception as e:
        print(f"[Warn] 拉取分类清单失败: {e}", file=sys.stderr)

    if not items:
        on_disk = _load_categories_from_disk()
        if on_disk:
            # 有落盘的历史清单，直接原样返回（source/fetched_at 都用当时的）
            data = on_disk
            data["source"] = "cached"
            with _categories_lock:
                _categories_cache["at"] = now
                _categories_cache["data"] = data
            return data
        items = [{"id": i, "name": n} for i, n in FALLBACK_CATEGORIES]

    data = {
        "categories": items,
        "default": getattr(bili_resell, "DEFAULT_CATEGORY", "10115"),
        "source": source,
        "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if source == "live":
        _save_categories_to_disk(data)
    with _categories_lock:
        _categories_cache["at"] = now
        _categories_cache["data"] = data
    return data


def get_latest_data():
    """读取并汇总最新的商品数据、统计指标、走势及降价告警。"""
    products = []
    meta = {
        "total": 0,
        "fetched_at": "",
        "category": "10115",
        "sort": "hot"
    }

    # 1. 尝试读取 JSON 快照
    if os.path.exists(JSON_PATH):
        try:
            with open(JSON_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                products = data.get("products", [])
                meta.update(data.get("meta", {}))
        except Exception as e:
            print(f"[Warn] 读取 JSON 失败: {e}", file=sys.stderr)

    # 2. 若无 JSON，回退读取 CSV
    if not products and os.path.exists(CSV_PATH):
        try:
            with open(CSV_PATH, "r", encoding="utf-8-sig") as f:
                products = list(csv.DictReader(f))
                meta["total"] = len(products)
                meta["fetched_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(CSV_PATH)))
        except Exception as e:
            print(f"[Warn] 读取 CSV 失败: {e}", file=sys.stderr)

    # 3. 读取历史长表并计算走势与告警（增量解析 + 按分类预建索引）
    _all_rows, by_cat_time = load_history_index()
    # 分类切换过（如 898 下线后改用 10115），不同分类的时间轴不能混着比，
    # 否则会把整批老商品误判成「已下架」。
    cur_cat = meta.get("category") or "all"
    cat_times = by_cat_time.get(cur_cat) or {}
    if not cat_times:
        # 兼容旧快照：元数据里没有分类时退回全量时间轴
        cat_times = {}
        for _cat_rows in by_cat_time.values():
            for _t, _rs in _cat_rows.items():
                cat_times.setdefault(_t, []).extend(_rs)
    history_times = sorted(cat_times)

    # 视图只保留最近 20 个批次时间，总批次要用计数器，否则统计会缩水
    history_total = len(history_times)
    _v = get_view()
    if _v is not None:
        history_total = int((_v.batch_total or {}).get(cur_cat) or history_total)

    # 价格解析与统计计算
    prices = []
    for p in products:
        p_val = parse_price(p.get("price"))
        p["price_num"] = p_val
        p["ref_price_num"] = parse_price(p.get("reference_price"))
        if p_val is not None:
            prices.append(p_val)

    stats = {
        "total_count": len(products),
        "avg_price": round(sum(prices) / len(prices), 2) if prices else 0,
        "min_price": min(prices) if prices else 0,
        "max_price": max(prices) if prices else 0,
        "history_points_count": history_total,
        "last_crawl_time": history_times[-1] if history_times else meta.get("fetched_at", ""),
    }

    # 4. 计算走势与异动（对比最近两次）
    trend = {"up": 0, "down": 0, "same": 0, "new": 0, "gone": 0}
    product_delta_map = {}
    if len(history_times) >= 2:
        cur_t, prev_t = history_times[-1], history_times[-2]
        cur_map = {r["cluster_id"]: r for r in cat_times.get(cur_t, [])}
        prev_map = {r["cluster_id"]: r for r in cat_times.get(prev_t, [])}

        for iid, r in cur_map.items():
            cp = parse_price(r.get("price"))
            if iid in prev_map:
                pp = parse_price(prev_map[iid].get("price"))
                if cp is not None and pp is not None:
                    delta = round(cp - pp, 2)
                    product_delta_map[iid] = delta
                    if delta > 0:
                        trend["up"] += 1
                    elif delta < 0:
                        trend["down"] += 1
                    else:
                        trend["same"] += 1
            else:
                trend["new"] += 1
                product_delta_map[iid] = "new"

        for iid in prev_map:
            if iid not in cur_map:
                trend["gone"] += 1

    # 为每个商品附加 delta 信息
    for p in products:
        iid = p.get("cluster_id")
        p["delta"] = product_delta_map.get(iid, 0)

    # 5. 计算价格异动与超低折扣捡漏（包含历史高位降价 + 新上架/在售低于原价3折神价）
    alerts = []
    alert_cids = set()

    if len(history_times) >= 2:
        idx = len(history_times) - 1
        prev_window = history_times[max(0, idx - 3):idx]
        cur_map = {r["cluster_id"]: r for r in cat_times.get(history_times[idx], [])}

        prev_rows = {}
        for _t in prev_window:
            for _r in cat_times.get(_t, []):
                prev_rows[(_t, _r["cluster_id"])] = _r

        for iid, r in cur_map.items():
            cur_p = parse_price(r.get("price"))
            if cur_p is None:
                continue

            high_p = None
            for t in prev_window:
                pr = prev_rows.get((t, iid))
                if pr:
                    pp = parse_price(pr.get("price"))
                    if pp is not None and (high_p is None or pp > high_p):
                        high_p = pp

            if high_p is not None and high_p > cur_p:
                drop_abs = round(high_p - cur_p, 2)
                drop_pct = round(drop_abs / high_p, 4)
                if drop_abs >= 10.0 or drop_pct >= 0.10:
                    matching_prod = next((p for p in products if p.get("cluster_id") == iid), None)
                    ref_p = parse_price(r.get("reference_price")) if r.get("reference_price") else (parse_price(matching_prod.get("reference_price")) if matching_prod else None)
                    discount_rate = round(cur_p / ref_p, 4) if (ref_p and ref_p > 0) else None
                    is_super = (discount_rate is not None and discount_rate <= 0.30)
                    alerts.append({
                        "cluster_id": iid,
                        "title": r.get("title", ""),
                        "cur_price": cur_p,
                        "high_price": high_p,
                        "reference_price": ref_p,
                        "discount_rate": discount_rate,
                        "is_super_discount": is_super,
                        "alert_type": "drop",
                        "drop_abs": drop_abs,
                        "drop_pct": round(drop_pct * 100, 1),
                        "img": matching_prod.get("img", "") if matching_prod else r.get("img", ""),
                        "url": r.get("url", ""),
                        "discount": matching_prod.get("discount", "") if matching_prod else r.get("discount", ""),
                    })
                    alert_cids.add(iid)

    # 为所有商品计算 discount_rate 与 is_super_discount（排除 FEELALL 等虚高标价商品）
    for p in products:
        iid = p.get("cluster_id")
        title = (p.get("title") or "").upper()
        cur_p = parse_price(p.get("price"))
        ref_p = parse_price(p.get("reference_price"))
        if cur_p and ref_p and ref_p > 0:
            discount_rate = round(cur_p / ref_p, 4)
            p["discount_rate"] = discount_rate
            is_feelall = "FEELALL" in title
            p["is_super_discount"] = (discount_rate <= 0.30 and not is_feelall)
            if p["is_super_discount"] and iid not in alert_cids:
                drop_abs = round(ref_p - cur_p, 2)
                drop_pct = round(drop_abs / ref_p, 4)
                alerts.append({
                    "cluster_id": iid,
                    "title": p.get("title", ""),
                    "cur_price": cur_p,
                    "high_price": ref_p,
                    "reference_price": ref_p,
                    "discount_rate": discount_rate,
                    "is_super_discount": True,
                    "alert_type": "super_discount",
                    "drop_abs": drop_abs,
                    "drop_pct": round(drop_pct * 100, 1),
                    "img": p.get("img", ""),
                    "url": p.get("url", ""),
                    "discount": p.get("discount", ""),
                })
                alert_cids.add(iid)
        else:
            p["discount_rate"] = None
            p["is_super_discount"] = False

    # 6. 从持久化缓存中注入已知的市集最新成交价（仅注入 2 小时内的最新有效数据，过期则由前端按需实时拉取）
    now_ts = time.time()
    DEAL_CACHE_MAX_AGE = 7200  # 2 小时有效期
    with deals_cache_lock:
        for p in products:
            iid = str(p.get("cluster_id"))
            entry = deals_cache.get(iid)
            if entry and entry.get("latest_deal_price"):
                up_str = entry.get("updated_at", "")
                is_fresh = False
                if up_str:
                    try:
                        up_ts = time.mktime(time.strptime(up_str, "%Y-%m-%d %H:%M:%S"))
                        if now_ts - up_ts < DEAL_CACHE_MAX_AGE:
                            is_fresh = True
                    except Exception:
                        pass
                p["latest_deal_price"] = entry.get("latest_deal_price") if is_fresh else None
                p["deal_updated_at"] = up_str if is_fresh else None
            else:
                p["latest_deal_price"] = None
                p["deal_updated_at"] = None

        for a in alerts:
            iid = str(a.get("cluster_id"))
            entry = deals_cache.get(iid)
            if entry and entry.get("latest_deal_price"):
                up_str = entry.get("updated_at", "")
                is_fresh = False
                if up_str:
                    try:
                        up_ts = time.mktime(time.strptime(up_str, "%Y-%m-%d %H:%M:%S"))
                        if now_ts - up_ts < DEAL_CACHE_MAX_AGE:
                            is_fresh = True
                    except Exception:
                        pass
                a["latest_deal_price"] = entry.get("latest_deal_price") if is_fresh else None
                a["deal_updated_at"] = up_str if is_fresh else None
            else:
                a["latest_deal_price"] = None
                a["deal_updated_at"] = None

    # 给每件商品补上分类标签，供前端「分类筛选」使用。
    # 按具体分类巡检时整批都是同一类；「全部分类」模式下 B站 feed 不返回
    # 单品分类，只能留空（前端会据此禁用筛选下拉框，避免给出空结果）。
    _item_cat = (meta.get("category") or "").strip()
    if _item_cat in ("", "all", "None"):
        _item_cat = ""
    for _p in products:
        if not _p.get("category"):
            _p["category"] = _item_cat

    return {
        "meta": meta,
        "stats": stats,
        "trend": trend,
        "alerts": alerts,
        "products": products,
    }


def _ts_of(t):
    try:
        return int(time.mktime(time.strptime(t, "%Y-%m-%d %H:%M:%S")) * 1000)
    except Exception:
        return 0


def get_product_history(cluster_id, days=None):
    """提取单个商品的历史价格。

    days <= 7：逐次点（与改造前完全一致），来自分片明细 + 内存里的尾部新增。
    days >  7：按天聚合（min / avg / last / 样本数），来自每日汇总文件，
               这正是「过去的价格只保留单日平均值和最低值」的落地形式。
    """
    v = get_view()
    if v is None:
        return _get_product_history_legacy(cluster_id, days)

    cutoff = ""
    if days:
        cutoff = time.strftime(
            "%Y-%m-%d %H:%M:%S",
            time.localtime(time.time() - days * 86400),
        )
    title = ""
    entry = v.catalog.get(cluster_id)
    if entry:
        title = entry[0]

    if days and days > 7:
        return _daily_history(cluster_id, days, cutoff, title)

    points = []
    seen = set()
    for r in data_view.load_product_rows(BASE_DIR, cluster_id):
        t = r.get("crawl_time", "")
        if cutoff and t < cutoff:
            continue
        if t in seen:
            continue
        seen.add(t)
        price = r.get("price", "")
        points.append({
            "crawl_time": t,
            "ts": _ts_of(t),
            "price": price,
            "price_num": parse_price(price),
            "reference_price": r.get("reference_price", ""),
        })
    # 视图偏移之后新抓到的点（还没写进分片文件）
    for t, cents in _view_tail_points(cluster_id):
        if cutoff and t < cutoff:
            continue
        if t in seen:
            continue
        seen.add(t)
        points.append({
            "crawl_time": t,
            "ts": _ts_of(t),
            "price": f"{cents / 100:.2f}",
            "price_num": cents / 100,
            "reference_price": "",
        })

    points.sort(key=lambda x: x["crawl_time"])
    return {
        "cluster_id": cluster_id,
        "title": title,
        "mode": "raw",
        "points": points,
    }


def _daily_history(cluster_id, days, cutoff, title):
    """按天聚合的走势。今天的数据从内存尾部点实时算，其余读日汇总文件。"""
    cutoff_date = cutoff[:10] if cutoff else ""
    by_day = {}
    for date, mn, avg, last, n in data_view.load_product_daily(BASE_DIR, cluster_id):
        if cutoff_date and date < cutoff_date:
            continue
        by_day[date] = [mn, avg, last, n, avg * n]   # 末位是求和，便于与今天合并

    today = time.strftime("%Y-%m-%d")
    today_prices = [c for t, c in _view_tail_points(cluster_id) if t[:10] == today]
    if today_prices:
        base = by_day.get(today)
        prices = ([base[0]] * base[3] if base else []) + today_prices
        by_day[today] = [
            min(prices),
            int(round(sum(prices) / len(prices))),
            today_prices[-1],
            len(prices),
            sum(prices),
        ]

    points = []
    for date in sorted(by_day):
        mn, avg, last, n, _sum = by_day[date]
        points.append({
            "date": date,
            "ts": _ts_of(date + " 00:00:00"),
            "min_num": mn / 100,
            "avg_num": avg / 100,
            "last_num": last / 100,
            "samples": n,
        })
    return {
        "cluster_id": cluster_id,
        "title": title,
        "mode": "daily",
        "points": points,
    }


def _get_product_history_legacy(cluster_id, days=None):
    """回退路径：整表扫描（视图不可用时）。"""
    if not os.path.exists(HISTORY_PATH):
        return {"cluster_id": cluster_id, "title": "", "points": []}

    cutoff = ""
    if days:
        try:
            cutoff = time.strftime(
                "%Y-%m-%d %H:%M:%S",
                time.localtime(time.time() - days * 86400),
            )
        except Exception:
            cutoff = ""

    points = []
    title = ""
    try:
        for r in load_history_rows():
            if r.get("cluster_id") != cluster_id:
                continue
            title = r.get("title", title)
            t = r.get("crawl_time", "")
            if cutoff and t < cutoff:
                continue
            points.append({
                "crawl_time": t,
                "ts": _ts_of(t),
                "price": r.get("price", ""),
                "price_num": parse_price(r.get("price")),
                "reference_price": r.get("reference_price", ""),
            })
    except Exception as e:
        print(f"[Warn] 获取商品历史失败: {e}", file=sys.stderr)

    points.sort(key=lambda x: x["crawl_time"])
    return {
        "cluster_id": cluster_id,
        "title": title,
        "mode": "raw",
        "points": points,
    }


def run_crawl_thread(category="10115", sort="mostListings", pages=None):
    """在独立后台线程中执行抓取并记录实时输出。"""
    global crawl_state

    with crawl_lock:
        crawl_state["running"] = True
        crawl_state["start_time"] = time.strftime("%Y-%m-%d %H:%M:%S")
        crawl_state["log_lines"] = [f"[System] 启动抓取任务 (分类: {category}, 排序: {sort}, 页数: {pages or '全量'})..."]
        crawl_state["exit_code"] = None

    def log_fn(line_str):
        line_str = str(line_str).rstrip()
        if line_str:
            with crawl_lock:
                crawl_state["log_lines"].append(line_str)
                if len(crawl_state["log_lines"]) > 500:
                    crawl_state["log_lines"].pop(0)
            print(line_str)

    return_code = 0
    try:
        if bili_resell and hasattr(bili_resell, "crawl_and_export"):
            # 直接在线程内调用，无外部 Python 进程依赖，完美兼容独立 exe 运行
            res = bili_resell.crawl_and_export(
                category=category,
                sort=sort,
                pages=pages,
                output_json=JSON_PATH,
                output_csv=CSV_PATH,
                history_csv=HISTORY_PATH,
                log_callback=log_fn,
            )
            if isinstance(res, dict) and res.get("error"):
                return_code = 1
                with crawl_lock:
                    crawl_state["exit_code"] = 1
                    crawl_state["log_lines"].append(f"[System Error] 抓取失败: {res.get('error')}")
            else:
                return_code = 0
                with crawl_lock:
                    crawl_state["exit_code"] = 0
                    crawl_state["log_lines"].append("[System] 抓取完成，退出码: 0")
        else:
            # 回退子进程执行
            cmd = [sys.executable, "-u", SCRIPT_PATH, "--csv", CSV_PATH, "--json", JSON_PATH, "--history", HISTORY_PATH]
            if category and category != "all":
                cmd.extend(["--category", category])
            elif category == "all":
                cmd.extend(["--category", "all"])
            if sort:
                cmd.extend(["--sort", sort])
            if pages:
                cmd.extend(["--pages", str(pages)])

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=BASE_DIR,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            with crawl_lock:
                crawl_state["process"] = proc

            for line in iter(proc.stdout.readline, ""):
                line_str = line.rstrip()
                if line_str:
                    log_fn(line_str)

            proc.stdout.close()
            return_code = proc.wait()
            with crawl_lock:
                crawl_state["exit_code"] = return_code
                crawl_state["log_lines"].append(f"[System] 抓取完成，退出码: {return_code}")

        # 抓取成功后自动触发捡漏消息推送
        if return_code == 0 and notifier:
            try:
                latest_data = get_latest_data()
                alerts = latest_data.get("alerts", [])
                total = len(latest_data.get("products", []))
                notifier.process_and_send_alerts(alerts, total_items_count=total)
                # 采集异常告警：B站对失效分类不报错、只返回空数组，
                # 不主动告警就会静默中断（2026-10-13 分类 898 下线即如此）
                if total == 0:
                    notifier.notify_collect_anomaly(
                        0, category=category,
                        reason="本次抓取返回 0 条，商品分类可能已失效")
            except Exception as notify_err:
                print(f"[Warn] 自动推送捡漏消息异常: {notify_err}", file=sys.stderr)

        # 抓取成功后归档商品图片（仅下载未缓存的新商品图，已缓存零流量）
        if return_code == 0 and IMG_AUTO_PREFETCH and _img_cache is not None:
            try:
                latest_data = get_latest_data()
                urls = extract_img_urls(latest_data)
                if urls:
                    log_fn(f"[ImageCache] 开始归档商品图片，共发现 {len(urls)} 个图片地址")
                    res = _img_cache.prefetch_many(urls, size="hi", log_every=100)
                    log_fn(f"[ImageCache] 高清档归档完成: 新下载 {res['ok']} 张 / "
                           f"失败 {res['fail']} 张 / 命中缓存跳过 {res['skipped']} 张 / "
                           f"本次入网 {res['bytes_in'] / 1024 / 1024:.2f} MB")
                    res_place = _img_cache.prefetch_many(urls, size="place", log_every=100)
                    log_fn(f"[ImageCache] 占位档归档完成: 新下载 {res_place['ok']} 张 / "
                           f"失败 {res_place['fail']} 张")
            except Exception as img_err:
                print(f"[Warn] 图片归档异常: {img_err}", file=sys.stderr)
    except Exception as e:
        with crawl_lock:
            crawl_state["exit_code"] = -1
            crawl_state["log_lines"].append(f"[System Error] 抓取异常: {e}")
    finally:
        with crawl_lock:
            crawl_state["running"] = False
            crawl_state["process"] = None


class DashboardHTTPHandler(http.server.SimpleHTTPRequestHandler):
    """自定义 HTTP 请求处理器，支持 REST API 与静态资源。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=WEB_DIR, **kwargs)
        self._pending_cookie = None

    # ---------------- 访问口令校验 ----------------

    def _client_is_loopback(self):
        """本机回环访问直接放行，便于本机脚本调试与自检。"""
        return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def _token_from_request(self):
        """依次从 URL 参数、自定义头、Cookie 中取出口令。"""
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        tok = qs.get("token", [""])[0]
        if tok:
            return tok
        tok = self.headers.get("X-Dashboard-Token", "")
        if tok:
            return tok
        cookie = self.headers.get("Cookie", "") or ""
        for part in cookie.split(";"):
            part = part.strip()
            if part.startswith("dashboard_token="):
                return part[len("dashboard_token="):]
        return ""

    def _send_unauthorized(self):
        """未通过校验：页面请求返回口令输入页，接口请求返回 401 JSON。"""
        parsed = urllib.parse.urlparse(self.path)
        is_page = (self.command == "GET" and parsed.path in ("/", "/index.html"))
        if is_page:
            body = (
                "<!doctype html><html><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>需要访问口令</title></head>"
                "<body style='margin:0;display:flex;align-items:center;justify-content:center;"
                "height:100vh;font-family:system-ui,-apple-system,\"Microsoft YaHei\",sans-serif;"
                "background:#F8FAFC'>"
                "<div style='background:#fff;padding:28px 32px;border-radius:12px;"
                "border:1px solid #E2E8F0;text-align:center'>"
                "<div style='font-size:16px;font-weight:500;color:#0F172A;margin-bottom:16px'>"
                "需要访问口令</div>"
                "<input id='t' type='password' autofocus placeholder='请输入访问口令'"
                " style='padding:8px 12px;border:1px solid #CBD5E1;border-radius:8px;"
                "font-size:14px;width:200px;outline:none'"
                " onkeydown=\"if(event.key==='Enter')go()\">"
                "<div style='margin-top:14px'>"
                "<button onclick='go()'"
                " style='padding:8px 20px;background:#185FA5;color:#fff;border:none;"
                "border-radius:8px;font-size:14px;cursor:pointer'>进入</button></div>"
                "</div>"
                "<script>function go(){var v=document.getElementById('t').value;"
                "if(!v)return;location.href='/?token='+encodeURIComponent(v)}</script>"
                "</body></html>"
            ).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_json(401, {"error": "unauthorized", "message": "需要访问口令"})
        return

    def _auth_ok(self):
        """口令校验总入口。未配置 DASHBOARD_TOKEN 时不做任何校验。"""
        if not DASHBOARD_TOKEN:
            return True
        if self._client_is_loopback():
            return True
        if self._token_from_request() == DASHBOARD_TOKEN:
            # 首次用 URL 带口令进入后种一个长期 Cookie，之后同域请求自动携带
            cookie = self.headers.get("Cookie", "") or ""
            if "dashboard_token=" not in cookie:
                self._pending_cookie = (
                    f"dashboard_token={DASHBOARD_TOKEN}; Path=/; "
                    "Max-Age=31536000; HttpOnly; SameSite=Lax"
                )
            return True
        self._send_unauthorized()
        return False

    def send_response(self, code, message=None):
        """统一在这里补种 Cookie（页面与接口响应都会经过）。"""
        super().send_response(code, message)
        if getattr(self, "_pending_cookie", None):
            self.send_header("Set-Cookie", self._pending_cookie)
            self._pending_cookie = None

    def do_GET(self):
        if not self._auth_ok():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/data":
            self.handle_api_data()
        elif path == "/api/product/history":
            qs = urllib.parse.parse_qs(parsed.query)
            cluster_id = qs.get("id", [""])[0]
            try:
                days = int(qs.get("days", ["7"])[0])
            except Exception:
                days = 7
            self.handle_api_product_history(cluster_id, days)
        elif path == "/api/product/deals":
            qs = urllib.parse.parse_qs(parsed.query)
            cluster_id = qs.get("id", [""])[0]
            self.handle_api_product_deals(cluster_id)
        elif path == "/api/crawl/status":
            self.handle_api_crawl_status()
        elif path == "/api/schedule":
            self.handle_api_get_schedule()
        elif path == "/api/categories":
            self.handle_api_categories()
        elif path == "/api/notify/config":
            self.handle_api_get_notify_config()
        elif path == "/api/imgcache/stat":
            self.handle_api_imgcache_stat()
        elif path == "/api/img":
            qs = urllib.parse.parse_qs(parsed.query)
            img_url = qs.get("url", [""])[0]
            img_size = qs.get("size", [None])[0]
            self.handle_api_img_proxy(img_url, img_size)
        elif path == "/favicon.ico":
            favicon_path = os.path.join(WEB_DIR, "favicon.ico")
            if os.path.exists(favicon_path):
                self.send_response(200)
                self.send_header("Content-Type", "image/x-icon")
                self.end_headers()
                with open(favicon_path, "rb") as f:
                    self.wfile.write(f.read())
            else:
                self.send_response(204)
                self.end_headers()
        elif path in ("/", "/index.html"):
            index_file = os.path.join(WEB_DIR, "index.html")
            if os.path.exists(index_file):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                with open(index_file, "rb") as f:
                    self.wfile.write(f.read())
            else:
                self.send_error(404, "index.html not found")
        else:
            # 正常托管 web 目录下的静态文件
            super().do_GET()

    def do_POST(self):
        if not self._auth_ok():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/crawl":
            self.handle_api_crawl()
        elif path == "/api/schedule":
            self.handle_api_set_schedule()
        elif path == "/api/batch_deals":
            self.handle_api_batch_deals()
        elif path == "/api/notify/config":
            self.handle_api_set_notify_config()
        elif path == "/api/notify/test":
            self.handle_api_notify_test()
        elif path == "/api/imgcache/prefetch":
            self.handle_api_imgcache_prefetch()
        elif path == "/api/imgcache/clear":
            self.handle_api_imgcache_clear()
        else:
            self.send_error(404, "Endpoint not found")

    def handle_api_categories(self):
        """返回 B站当前的商品分类清单，供前端下拉框动态渲染。"""
        try:
            self.send_json(200, get_categories())
        except Exception as e:
            self.send_json(500, {"error": str(e)})

    def handle_api_get_schedule(self):
        with schedule_lock:
            data = {
                "enabled": schedule_state["enabled"],
                "interval_minutes": schedule_state["interval_minutes"],
                "category": schedule_state["category"],
                "sort": schedule_state["sort"],
                "last_run": schedule_state["last_run"],
                "next_run": schedule_state["next_run"],
            }
        self.send_json(200, data)

    def handle_api_set_schedule(self):
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length).decode("utf-8") if content_length > 0 else "{}"
        try:
            params = json.loads(body)
        except Exception:
            params = {}

        with schedule_lock:
            if "enabled" in params:
                schedule_state["enabled"] = bool(params["enabled"])
            if "interval_minutes" in params:
                schedule_state["interval_minutes"] = max(1, int(params["interval_minutes"]))
            if "category" in params:
                schedule_state["category"] = str(params["category"])
            if "sort" in params:
                schedule_state["sort"] = str(params["sort"])

            # 重置下次运行时间
            if schedule_state["enabled"]:
                now = time.time()
                interval_sec = schedule_state["interval_minutes"] * 60
                schedule_state["_next_run_ts"] = now + interval_sec
                schedule_state["next_run"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now + interval_sec))
            else:
                schedule_state["next_run"] = None

            save_schedule_config()

            res_data = {
                "enabled": schedule_state["enabled"],
                "interval_minutes": schedule_state["interval_minutes"],
                "next_run": schedule_state["next_run"],
            }

        self.send_json(200, res_data)

    def handle_api_data(self):
        try:
            data = get_latest_data()
            self.send_json(200, data)
        except Exception as e:
            self.send_json(500, {"error": str(e)})

    def handle_api_product_history(self, cluster_id, days=7):
        if not cluster_id:
            self.send_json(400, {"error": "Missing id parameter"})
            return
        try:
            data = get_product_history(cluster_id, days)
            self.send_json(200, data)
        except Exception as e:
            self.send_json(500, {"error": str(e)})

    def handle_api_product_deals(self, cluster_id):
        """调用 B站 官方接口获取单个商品的真实成交明细、官方走势点与市集属性。"""
        if not cluster_id:
            self.send_json(400, {"error": "Missing id parameter"})
            return
        if not get_cluster_info:
            self.send_json(500, {"error": "get_cluster_info 模块未就绪"})
            return
        try:
            info = get_cluster_info(cluster_id)
            if info:
                # 存入成交持久化缓存
                with deals_cache_lock:
                    deals_cache[str(cluster_id)] = {
                        "latest_deal_price": info.get("latest_deal_price"),
                        "title": info.get("title"),
                        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")
                    }
                    save_deals_cache()
                self.send_json(200, info)
            else:
                self.send_json(404, {"error": "未获取到该商品的市集成交信息"})
        except Exception as e:
            self.send_json(500, {"error": str(e)})

    def handle_api_batch_deals(self):
        """批量获取指定商品的最新成交价（优先读缓存，缺失的异步小并发拉取）。"""
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length).decode("utf-8") if content_length > 0 else "{}"
        try:
            params = json.loads(body)
            ids = params.get("ids", [])
        except Exception:
            ids = []

        result = {}
        missing_ids = []
        now_ts = time.time()
        DEAL_CACHE_MAX_AGE = 7200  # 2 小时
        with deals_cache_lock:
            for cid in ids:
                cid_str = str(cid)
                cached = deals_cache.get(cid_str)
                is_fresh = False
                if cached and cached.get("latest_deal_price"):
                    up_str = cached.get("updated_at", "")
                    if up_str:
                        try:
                            up_ts = time.mktime(time.strptime(up_str, "%Y-%m-%d %H:%M:%S"))
                            if now_ts - up_ts < DEAL_CACHE_MAX_AGE:
                                is_fresh = True
                        except Exception:
                            pass
                    if is_fresh:
                        result[cid_str] = cached.get("latest_deal_price")
                if not is_fresh:
                    missing_ids.append(cid_str)

        if missing_ids and get_cluster_info:
            import concurrent.futures
            def fetch_deal(cid_str):
                try:
                    info = get_cluster_info(cid_str)
                    if info and info.get("latest_deal_price"):
                        return cid_str, info.get("latest_deal_price"), info.get("title")
                except Exception:
                    pass
                return cid_str, None, None

            # 控制小并发（最多 4 个线程，最多拉取当前页前 16 个）
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
                futures = [executor.submit(fetch_deal, cid) for cid in missing_ids[:16]]
                for f in concurrent.futures.as_completed(futures):
                    cid_str, ldp, title = f.result()
                    if ldp:
                        result[cid_str] = ldp
                        with deals_cache_lock:
                            deals_cache[cid_str] = {
                                "latest_deal_price": ldp,
                                "title": title,
                                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")
                            }

            with deals_cache_lock:
                save_deals_cache()

        self.send_json(200, result)

    def handle_api_get_notify_config(self):
        """获取当前企业微信推送配置。"""
        if not notifier:
            self.send_json(500, {"error": "notifier 模块未就绪"})
            return
        cfg = notifier.load_notify_config()
        self.send_json(200, cfg)

    def handle_api_set_notify_config(self):
        """保存企业微信推送配置。"""
        if not notifier:
            self.send_json(500, {"error": "notifier 模块未就绪"})
            return
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length).decode("utf-8") if content_length > 0 else "{}"
        try:
            params = json.loads(body)
        except Exception:
            params = {}

        cfg = notifier.load_notify_config()
        cfg.update(params)
        ok = notifier.save_notify_config(cfg)
        if ok:
            self.send_json(200, {"success": True, "config": cfg})
        else:
            self.send_json(500, {"error": "保存推送配置失败"})

    def handle_api_notify_test(self):
        """发送微信测试推送。"""
        if not notifier:
            self.send_json(500, {"error": "notifier 模块未就绪"})
            return
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length).decode("utf-8") if content_length > 0 else "{}"
        try:
            params = json.loads(body)
        except Exception:
            params = {}

        cfg = notifier.load_notify_config()
        cfg.update(params)

        ok, msg = notifier.send_test_message(cfg)
        if ok:
            self.send_json(200, {"success": True, "message": "微信测试消息发送成功，请在微信中查看！"})
        else:
            self.send_json(400, {"error": msg})

    def handle_api_imgcache_stat(self):
        """查询图片缓存占用与命中统计。"""
        if _img_cache is None:
            self.send_json(500, {"error": "图片缓存模块未就绪"})
            return
        st = _img_cache.stat()
        st["enabled"] = True
        st["auto_prefetch"] = IMG_AUTO_PREFETCH
        st["dir"] = IMG_CACHE_DIR
        self.send_json(200, st)

    def handle_api_imgcache_prefetch(self):
        """
        手动触发全量图片归档（后台线程，不阻塞请求）。

        渐进式加载需要两档都备好：先发占位图（@120w，2~3KB）铺满格子，
        再换高清图（@480w）。两档都预取，用户首次访问才能即点即显。
        """
        if _img_cache is None:
            self.send_json(500, {"error": "图片缓存模块未就绪"})
            return
        with img_prefetch_lock:
            if img_prefetch_state["running"]:
                self.send_json(409, {"error": "图片归档任务正在执行中"})
                return
            img_prefetch_state["running"] = True
            img_prefetch_state["last_result"] = None

        def _worker():
            try:
                data = get_latest_data()
                urls = extract_img_urls(data)
                # 先高清档（driving 主链路），再占位档（首屏立刻可用）
                res = _img_cache.prefetch_many(urls, size="hi", log_every=100)
                res_place = _img_cache.prefetch_many(urls, size="place", log_every=100)
                res["place_ok"] = res_place.get("ok", 0)
                res["place_fail"] = res_place.get("fail", 0)
                with img_prefetch_lock:
                    img_prefetch_state["last_result"] = res
            except Exception as e:
                print(f"[Warn] 手动图片归档异常: {e}", file=sys.stderr)
                with img_prefetch_lock:
                    img_prefetch_state["last_result"] = {"error": str(e)}
            finally:
                with img_prefetch_lock:
                    img_prefetch_state["running"] = False
                    img_prefetch_state["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

        threading.Thread(target=_worker, daemon=True).start()
        self.send_json(200, {"message": "图片归档任务已启动"})

    def handle_api_imgcache_clear(self):
        """清空本地图片缓存。"""
        if _img_cache is None:
            self.send_json(500, {"error": "图片缓存模块未就绪"})
            return
        ok = _img_cache.clear()
        if ok:
            self.send_json(200, {"success": True, "message": "图片缓存已清空"})
        else:
            self.send_json(500, {"error": "清空图片缓存失败"})

    def handle_api_img_proxy(self, img_url, img_size=None):
        """
        商品图片服务：本地磁盘缓存优先，未命中才回源 B站 CDN 并落盘。

        配合前端 referrerpolicy 限制与 CDN 对 Referer 的校验，本接口统一补齐
        Referer/UA 后回源，并把下载到的图片以长 Cache-Control 返回给浏览器，
        使得同一张图的二次访问完全不落到服务器上。

        :param img_size: 尺寸档位（place/mid/hi/big）。
            前端「先低清占位、再加载高清」的渐进式加载依赖它——
            同一张原图按不同档位分别缓存，互不覆盖。
        """
        if not img_url or not img_url.startswith("http"):
            self.send_error(400, "Invalid image URL")
            return

        if img_size not in (None, "", "place", "mid", "hi", "big"):
            self.send_error(400, "Invalid image size")
            return
        if img_size == "":
            img_size = None

        # 1. 优先读本地缓存：0 出网、0 上游请求
        if _img_cache is not None:
            data, content_type, _path = _img_cache.get(img_url, size=img_size)
            if data is not None:
                self._send_image_bytes(data, content_type, cached=True)
                return

        # 2. 回源下载并落盘（缓存模块内自带缩略图牵引与限速）
        if _img_cache is not None:
            try:
                data, content_type = _img_cache.fetch_and_store(img_url, size=img_size)
                if data is not None:
                    self._send_image_bytes(data, content_type, cached=True)
                    return
            except Exception as e:
                print(f"[Warn] 图片缓存回源异常: {e}", file=sys.stderr)

        # 3. 缓存模块不可用时的兜底：直接透传（不落盘）
        try:
            req = urllib.request.Request(
                img_url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Referer": "https://mall.bilibili.com/",
                }
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                content_type = resp.headers.get("Content-Type", "image/png")
                img_bytes = resp.read()
            self._send_image_bytes(img_bytes, content_type, cached=False)
        except Exception as e:
            self.send_error(502, f"Proxy failed: {e}")

    def _send_image_bytes(self, img_bytes, content_type, cached=True):
        """统一输出图片响应，带浏览器长缓存以减少服务器流量。"""
        try:
            self.send_response(200)
            self.send_header("Content-Type", content_type or "image/webp")
            # 图片 URL 内容寻址、基本不变，长缓存让二次访问彻底不再打服务器
            self.send_header("Cache-Control", "public, max-age=604800, immutable")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("X-Img-Cache", "HIT" if cached else "MISS")
            self.send_header("Content-Length", str(len(img_bytes)))
            self.end_headers()
            self.wfile.write(img_bytes)
        except (BrokenPipeError, ConnectionResetError):
            # 浏览器提前断开（切换页面/快速滚动）属正常现象，忽略
            pass

    def handle_api_crawl_status(self):
        with crawl_lock:
            status = {
                "running": crawl_state["running"],
                "start_time": crawl_state["start_time"],
                "exit_code": crawl_state["exit_code"],
                "log_lines": crawl_state["log_lines"][-80:],  # 最近 80 行日志
            }
        self.send_json(200, status)

    def handle_api_crawl(self):
        with crawl_lock:
            if crawl_state["running"]:
                self.send_json(409, {"error": "抓取任务正在执行中，请等待完成"})
                return

        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length).decode("utf-8") if content_length > 0 else "{}"
        try:
            params = json.loads(body)
        except Exception:
            params = {}

        category = params.get("category", "10115")
        sort = params.get("sort", "hot")
        pages = params.get("pages", None)

        thread = threading.Thread(
            target=run_crawl_thread,
            kwargs={"category": category, "sort": sort, "pages": pages},
            daemon=True,
        )
        thread.start()
        self.send_json(200, {"message": "抓取任务已启动"})

    def send_json(self, status_code, data):
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        # 大响应体启用 gzip：/api/data 未压缩约 400KB，压缩后约 60KB，
        # 在 4Mbps 上行带宽下可把传输时间从 ~1.5s 压到 ~0.2s。
        # 注意：本方法同时用于 HEAD 请求，此时只需头部、不能写 body。
        is_head = (self.command == "HEAD") if getattr(self, "command", None) else False
        encoding = None
        if not is_head and len(payload) >= _GZIP_MIN_BYTES:
            accept = self.headers.get("Accept-Encoding", "") or ""
            if "gzip" in accept.lower():
                compressed = gzip.compress(payload, _GZIP_LEVEL)
                # 仅在确实压小了才用，避免小数据反而变大
                if len(compressed) < len(payload):
                    payload = compressed
                    encoding = "gzip"

        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        if encoding:
            self.send_header("Content-Encoding", encoding)
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if not is_head:
            self.wfile.write(payload)

    def log_message(self, format, *args):
        # 过滤高频轮询的抓取状态日志
        if args and isinstance(args[0], str) and "GET /api/crawl/status" in args[0]:
            return
        super().log_message(format, *args)


def open_browser_tab(url):
    """安全弹出默认浏览器打开看板。"""
    try:
        opened = webbrowser.open(url)
        if not opened and sys.platform == "win32":
            os.system(f'start "" "{url}"')
    except Exception:
        if sys.platform == "win32":
            try:
                os.system(f'start "" "{url}"')
            except Exception:
                pass


def https_proxy_worker(upstream_port):
    """HTTPS 反代线程：监听 443，转发到看板的 HTTP 端口。

    运营商对家庭宽带对外提供的明文 HTTP 服务做 QoS 限速（本机实测约
    500KB/s，而 speedtest 上行有 110Mbps），但对普通 HTTPS 流量不限速。
    把看板套上 TLS 后，流量与普通网页无法区分，可能绕开限速。

    这是增强项，失败只告警不阻断——主服务照常以 HTTP 提供。
    """
    import importlib.util

    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "https-proxy", "https_proxy.py")
    if not os.path.exists(script):
        print(f"[Warn] 未找到 HTTPS 反代脚本，仅 HTTP 可用: {script}")
        return

    # 路由表：8443 -> 看板，8444 -> 5280（ddd-lighthouse）。
    # 用 8443/8444 而非 443：家宽的 443 入站被运营商封（本机监听与防火墙均
    # 正常，外网却拒连），换非常规端口才进得来。
    # 可用环境变量 HTTPS_PROXY_ROUTES 覆盖，格式 "监听:上游,监听:上游"，
    # 设为 0 或留空则禁用。
    routes_spec = os.environ.get(
        "HTTPS_PROXY_ROUTES", "8443:%d,8444:5280" % upstream_port)
    if routes_spec.strip() in ("0", ""):
        print("[https-proxy] 已禁用（HTTPS_PROXY_ROUTES 为空或 0）")
        return

    while True:
        try:
            mod_spec = importlib.util.spec_from_file_location(
                "https_proxy", script)
            mod = importlib.util.module_from_spec(mod_spec)
            mod_spec.loader.exec_module(mod)
            mod.serve(mod.parse_routes(routes_spec))
        except Exception as e:
            print(f"[Warn] HTTPS 反代异常（{e}），60 秒后重试")
            time.sleep(60)


def main():
    parser = argparse.ArgumentParser(description="B站会员购转售数据看板 Web 服务器")
    parser.add_argument("--port", type=int, default=8000, help="监听端口 (默认: 8000)")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址 (默认: 0.0.0.0)")
    parser.add_argument("--no-open", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--open", action="store_true", help="兼容历史参数：自动打开浏览器")
    args = parser.parse_args()

    os.makedirs(WEB_DIR, exist_ok=True)
    server_address = (args.host, args.port)

    # HTTPServer 默认只用 IPv4 地址族，监听 IPv6 地址（如 ::）时必须显式声明，
    # 否则 bind 时会抛 getaddrinfo failed。
    addr_family = socket.AF_INET6 if ":" in args.host else socket.AF_INET

    class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True
        address_family = addr_family

        def server_bind(self):
            # 必须在 bind 之前关闭 V6ONLY 才能开启双栈：同一个端口同时接受
            # IPv4（局域网 192.168.x.x）和 IPv6（公网直连）。Windows 默认
            # IPV6_V6ONLY=1，且 bind 之后再设置无效——这正是要重写本方法的原因。
            if self.address_family == socket.AF_INET6:
                try:
                    self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                except OSError as e:
                    print(f"[Warn] 未能开启 IPv4/IPv6 双栈，IPv4 将无法访问: {e}")
            super().server_bind()

    httpd = ThreadedHTTPServer(server_address, DashboardHTTPHandler)

    url = f"http://localhost:{args.port}"
    print("=" * 60)
    print(f"🚀 B站会员购转售数据看板 已启动!")
    print(f"🌐 本地访问地址: {url}")
    print(f"💡 按 Ctrl + C 可停止服务器")
    print("=" * 60)

    # 恢复上次的巡检设置，再启动后台自动定时巡检调度线程
    load_schedule_config()
    threading.Thread(target=scheduler_worker, daemon=True).start()

    # IPv6 变化检测与动态域名更新（原先靠计划任务，实测那台机器上并不存在）
    threading.Thread(target=ddns_worker, daemon=True).start()

    # 每日提炼视图：启动后补跑一次，之后每 24 小时检查
    threading.Thread(target=refine_worker, daemon=True).start()

    # HTTPS 反代（当前停用）：曾用于把看板伪装成标准 HTTPS，绕开运营商对
    # 明文 HTTP 服务的 QoS。实测运营商是动态限速（快时 9MB/s、慢时 500KB/s
    # 交替出现），伪装时灵时不灵，且限速时机不可控，故暂停。
    # 重新启用：取消下面两行注释即可（worker 定义保留在上方，
    # 证书和路由配置都在 https-proxy/ 目录，环境变量 HTTPS_PROXY_ROUTES
    # 可覆盖路由表，设 0 禁用）。
    # threading.Thread(target=https_proxy_worker, args=(args.port,),
    #                  daemon=True).start()

    # 默认自动打开浏览器（双击 exe 或无参数启动时自动弹窗），除非指定 --no-open
    if not args.no_open:
        threading.Timer(0.6, lambda: open_browser_tab(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[System] 服务器已停止。")
        httpd.server_close()


if __name__ == "__main__":
    main()
