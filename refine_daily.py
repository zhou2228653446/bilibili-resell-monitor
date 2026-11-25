"""每日提炼作业：把全量历史明细压缩成内存可用的视图。

用法：

    python refine_daily.py                 # 增量提炼（默认，读上次偏移之后的新行）
    python refine_daily.py --rebuild       # 从原始 CSV 全量重建视图
    python refine_daily.py --verify        # 抽样重算并与视图比对（差异必须为 0）
    python refine_daily.py --verify --samples 500
    python refine_daily.py --stats         # 只打印视图规模

什么时候跑：
    机器每天 00:00 关机，零点任务不可靠，所以由看板在启动时补跑，
    运行中每 24 小时检查一次；也可以手动执行。
"""

import argparse
import json
import os
import sys
import time
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import data_view


def crawl_running(timeout=3):
    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/api/crawl/status", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        return bool(data.get("running"))
    except Exception:
        return False


def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}GB"


def dir_size(path):
    total = 0
    files = 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            try:
                total += os.path.getsize(os.path.join(root, name))
                files += 1
            except OSError:
                pass
    return total, files


def print_stats(view):
    print("=== 视图规模 ===")
    raw_size = os.path.getsize(view.raw_path)
    print(f"原始 CSV        : {human(raw_size)}")
    for name in ("catalog.json", "recent.json", "meta.json"):
        p = os.path.join(view.view_dir, name)
        if os.path.exists(p):
            print(f"{name:<16}: {human(os.path.getsize(p))}")
    bp_size, bp_files = dir_size(view.bp_dir)
    dy_size, dy_files = dir_size(view.daily_dir)
    print(f"分片明细        : {human(bp_size)} / {bp_files} 个文件")
    print(f"日汇总          : {human(dy_size)} / {dy_files} 个文件")
    print(f"商品数          : {len(view.catalog):,}")
    print(f"已处理行数      : {view.row_count:,}")
    print(f"已处理偏移      : {view.offset:,}")
    print(f"最后抓取        : {view.last_crawl}")
    print(f"上次提炼        : {view.last_run}")
    print(f"批次计数        : {view.batch_total}")
    # 内存估算：目录 + 最近 5 批
    est = len(view.catalog) * 520 + sum(len(b["items"]) for b in view.recent) * 180
    print(f"内存视图估算    : {human(est)}")


def main():
    ap = argparse.ArgumentParser(description="每日提炼作业")
    ap.add_argument("--rebuild", action="store_true", help="从原始 CSV 全量重建视图")
    ap.add_argument("--verify", action="store_true", help="抽样重算并比对")
    ap.add_argument("--samples", type=int, default=200, help="校验抽样商品数，默认 200")
    ap.add_argument("--stats", action="store_true", help="只打印视图规模")
    ap.add_argument("--daily", action="store_true", help="只重算全部分片的日汇总（不改偏移）")
    ap.add_argument("--force", action="store_true", help="即使看板正在抓取也继续")
    ap.add_argument("--dry-run", action="store_true", help="只报告将要处理多少，不落盘")
    args = ap.parse_args()

    view = data_view.DataView(BASE_DIR)

    if args.stats:
        if not os.path.exists(os.path.join(view.view_dir, "meta.json")):
            print("视图不存在，先运行 --rebuild")
            return 1
        view.load()
        print_stats(view)
        return 0

    if args.verify:
        if not os.path.exists(os.path.join(view.view_dir, "meta.json")):
            print("视图不存在，先运行 --rebuild")
            return 1
        view.load()
        print(f"抽样 {args.samples} 个商品，从原始 CSV 独立重算 …")
        t0 = time.time()
        checks, diffs = view.verify(samples=args.samples)
        print(f"比对完成：{checks:,} 项检查，{len(diffs)} 处差异，耗时 {time.time() - t0:.1f}s")
        for kind, cid, got, want in diffs[:10]:
            print(f"  [{kind}] {cid}\n    got : {got}\n    want: {want}")
        if diffs:
            print("❌ 校验未通过")
            return 1
        print("✅ 校验通过：视图与原始明细一致")
        return 0

    if not args.force and crawl_running():
        print("看板正在抓取。抓取只写原始 CSV，不影响提炼读取，但为了结果完整建议等本轮结束。")
        print("（加 --force 可忽略此提示）")
        return 2

    if args.dry_run:
        raw_size = os.path.getsize(view.raw_path)
        if os.path.exists(os.path.join(view.view_dir, "meta.json")):
            view.load()
            print(f"原始 {human(raw_size)}，已处理 {view.offset:,}，待处理 {human(raw_size - view.offset)}")
        else:
            print(f"视图不存在，将全量处理 {human(raw_size)}")
        return 0

    if args.daily:
        if not os.path.exists(os.path.join(view.view_dir, "meta.json")):
            print("视图不存在，先运行 --rebuild")
            return 1
        view.load()
        shards = sorted({data_view.shard_of(cid) for cid in view.catalog})
        print(f"重算 {len(shards)} 个分片的日汇总 …")
        t0 = time.time()
        for i, shard in enumerate(shards, 1):
            view.write_daily_shard(shard)
            if i % 20 == 0:
                print(f"  {i}/{len(shards)} …", flush=True)
        print(f"完成，耗时 {time.time() - t0:.1f}s")
        return 0

    if args.rebuild:
        print("全量重建视图 …")
        secs = view.rebuild()
        print(f"完成，耗时 {secs:.1f}s")
        print_stats(view)
        return 0

    print("增量提炼 …")
    secs = view.incremental()
    print(f"完成，耗时 {secs:.1f}s")
    print_stats(view)
    return 0


if __name__ == "__main__":
    sys.exit(main())
