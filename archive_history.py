#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
B站转售监控 - 历史库归档工具

背景
----
`3c_products_history.csv` 是纯追加的长表，每 10 分钟一次巡检、每次几十到几万条，
增长很快。B站 2026-10-13 下线分类 898 后，表里 79 万行全是已经作废的旧分类数据，
而看板只关心当前分类，每次冷启动仍要把这 246MB 全解析一遍。

本工具把「不再需要的行」搬进 `history/*.csv.gz`，让热表只留当前分类的近期数据。

归档规则
--------
1. 分类不是 `--keep-category` 的行 → 归档（默认就是剔除 898 这类作废数据）
2. 给了 `--keep-days N` 时，`crawl_time` 早于 N 天的行也归档
3. 其余行留在热表里

安全设计
--------
- 先整表写到 `.tmp`，校验行数无误后 `os.replace` 原子替换
- 默认把原文件压缩备份到 `history/backup-<时间戳>.csv.gz`
- 默认先问一下看板 `/api/crawl/status`，正在抓取就退出（避免写入竞争）
- 支持 `--dry-run` 只看不写

用法
----
    python archive_history.py --dry-run          # 先看会归档多少
    python archive_history.py                    # 按分类归档（默认动作）
    python archive_history.py --keep-days 90     # 同时归档 90 天前的数据
"""

import argparse
import csv
import gzip
import json
import os
import shutil
import sys
import time
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HISTORY_PATH = os.path.join(BASE_DIR, "3c_products_history.csv")
ARCHIVE_DIR = os.path.join(BASE_DIR, "history")
SCHEDULE_PATH = os.path.join(BASE_DIR, "schedule_config.json")

HISTORY_COLS = [
    "crawl_time", "category", "cluster_id", "title", "price",
    "reference_price", "discount", "popularity", "img", "url",
]


def default_category():
    """从 schedule_config.json 读当前分类；读不到就给个安全默认值。"""
    try:
        with open(SCHEDULE_PATH, "r", encoding="utf-8") as f:
            cat = (json.load(f) or {}).get("category")
        if cat:
            return str(cat)
    except Exception:
        pass
    return "10115"


def crawl_running(timeout=3):
    """问一下看板是否正在抓取。服务没起就当作没在跑。"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/api/crawl/status", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        return bool(data.get("running"))
    except Exception:
        return False


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}"
        n /= 1024.0


def month_of(ts):
    """'2026-10-13 16:39:56' → '2026-10'。解析不了就归档到 unknown。"""
    return ts[:7] if len(ts) >= 7 and ts[4] == "-" else "unknown"


def archive_path(cat, month):
    safe_cat = "".join(ch for ch in str(cat) if ch.isalnum() or ch in ("-", "_")) or "all"
    return os.path.join(ARCHIVE_DIR, f"history_{safe_cat}_{month}.csv.gz")


def append_archive(cat, month, rows):
    """把一批行写入归档文件。gzip 支持多成员追加，Python 能正常读回。"""
    path = archive_path(cat, month)
    is_new = (not os.path.exists(path)) or os.path.getsize(path) == 0
    with gzip.open(path, "at", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        if is_new:
            writer.writerow(HISTORY_COLS)
        writer.writerows(rows)


def main():
    ap = argparse.ArgumentParser(description="归档 B站转售历史长表")
    ap.add_argument("--keep-category", default=None,
                    help="保留在热表里的分类 ID（默认读 schedule_config.json）")
    ap.add_argument("--keep-days", type=int, default=None,
                    help="额外把 N 天前的数据也归档；不填则只按分类归档")
    ap.add_argument("--dry-run", action="store_true", help="只统计不落盘")
    ap.add_argument("--no-backup", action="store_true", help="不生成原文件备份")
    ap.add_argument("--force", action="store_true", help="即使看板正在抓取也继续")
    args = ap.parse_args()

    if not os.path.exists(HISTORY_PATH):
        print(f"找不到历史文件: {HISTORY_PATH}")
        return 1

    keep_cat = str(args.keep_category or default_category())
    cutoff = None
    if args.keep_days is not None:
        cutoff = time.strftime("%Y-%m-%d %H:%M:%S",
                               time.localtime(time.time() - args.keep_days * 86400))

    if not args.force and crawl_running():
        print("看板正在抓取，写入有竞争风险。等这一轮跑完再试，或加 --force。")
        return 2

    src_size = os.path.getsize(HISTORY_PATH)
    print(f"热表: {HISTORY_PATH}")
    print(f"大小: {human(src_size)}")
    print(f"保留分类: {keep_cat}" + (f" | 另外归档早于 {cutoff} 的行" if cutoff else ""))

    keep_rows = []
    buckets = {}          # (分类, 月份) -> [行]
    total = 0
    kept_bytes = 0

    with open(HISTORY_PATH, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        if not header:
            print("历史文件是空的，无需归档。")
            return 0
        for row in reader:
            if not row:
                continue
            total += 1
            rec = dict(zip(header, row))
            cat = rec.get("category") or "all"
            ts = rec.get("crawl_time") or ""

            expired = (cutoff is not None and ts < cutoff)
            if cat == keep_cat and not expired:
                keep_rows.append(row)
                kept_bytes += 1
            else:
                buckets.setdefault((cat, month_of(ts)), []).append(row)

    archived = total - len(keep_rows)
    print(f"\n总记录: {total:,}")
    print(f"保留:   {len(keep_rows):,}")
    print(f"归档:   {archived:,}")
    for (cat, month), rows in sorted(buckets.items()):
        print(f"   → {cat} / {month}: {len(rows):,} 条 → {os.path.basename(archive_path(cat, month))}")

    if args.dry_run:
        print("\n--dry-run：以上只是统计，没有改动任何文件。")
        return 0

    if archived == 0:
        print("\n没有需要归档的数据。")
        return 0

    os.makedirs(ARCHIVE_DIR, exist_ok=True)

    # 1. 备份原文件（压缩），出问题可以直接换回来
    if not args.no_backup:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        bak = os.path.join(ARCHIVE_DIR, f"backup-{stamp}.csv.gz")
        print(f"\n备份原文件 → {bak}")
        with open(HISTORY_PATH, "rb") as fin, gzip.open(bak, "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout, length=1024 * 1024)
        print(f"备份完成: {human(os.path.getsize(bak))}")

    # 2. 先写归档分片
    for (cat, month), rows in buckets.items():
        append_archive(cat, month, rows)
    print(f"归档分片写入完成，共 {len(buckets)} 个文件")

    # 3. 原子替换热表
    tmp = HISTORY_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(keep_rows)

    # 校验：行数必须与预期一致
    with open(tmp, "r", encoding="utf-8-sig", newline="") as f:
        written = sum(1 for _ in csv.reader(f)) - 1
    if written != len(keep_rows):
        print(f"校验失败：写入了 {written} 行，期望 {len(keep_rows)} 行。已保留原文件，请检查。")
        os.remove(tmp)
        return 3

    # Windows 上如果看板正好在读这个文件，replace 会被拒绝；重试几次即可
    last_err = None
    for attempt in range(1, 11):
        try:
            os.replace(tmp, HISTORY_PATH)
            last_err = None
            break
        except OSError as e:
            last_err = e
            print(f"  替换被占用，{attempt}/10 次重试…")
            time.sleep(1.0)
    if last_err is not None:
        print(f"替换失败: {last_err}。原文件未改动，临时文件保留在 {tmp}")
        return 4

    new_size = os.path.getsize(HISTORY_PATH)
    print(f"\n完成。热表 {human(src_size)} → {human(new_size)}，"
          f"减少 {human(src_size - new_size)}")
    print("看板若在运行，下次请求会自动重新解析（首次略慢，之后走增量）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
