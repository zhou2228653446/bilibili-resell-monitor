"""提炼层：把全量历史明细压缩成「商品目录 + 分片明细 + 每日汇总」。

设计目标
--------
磁盘上保留全量原始 CSV（3c_products_history.csv，10 字段，只追加），
内存里只放提炼后的视图。提炼产物：

    view/catalog.json               每商品一份静态信息（标题/图/链接/原价/分类）
    view/by_shard/<shard>.csv       逐次明细，按商品 ID 末两位分 100 个分片
    view/daily/<shard>.csv          每日汇总：min / avg / last / 样本数
    view/recent.json                最近 5 个批次的精确价格（走势/告警用）
    view/meta.json                  原始 CSV 已处理偏移、行数、批次计数

为什么按分片而不是按商品建文件
------------------------------
按商品建文件会产生 7,800 个小文件，每次巡检/重建都要逐个打开，
机械盘上光文件打开就要十几分钟。改为 100 个分片后，写入只需 100 次打开；
查询单个商品时扫一个约 3MB 的分片（毫秒级），代价可接受。

不变式
------
1. 原始 CSV 是唯一事实来源；视图任何时候都能用 --rebuild 从它重建。
2. 每日汇总从分片明细派生（按 crawl_time 去重），
   作业中断后重跑不会把同一天的样本数算两遍。
3. 视图只覆盖不删除：重建时逐分片截断重写，避免批量删除。
"""

import csv
import io
import json
import os
import random
import re
import time
from collections import defaultdict, deque

RAW_NAME = "3c_products_history.csv"

RAW_FIELDS = [
    "crawl_time", "category", "cluster_id", "title", "price",
    "reference_price", "discount", "popularity", "img", "url",
]

BP_HEADER = ["cluster_id", "crawl_time", "category", "title", "price",
             "reference_price", "discount", "popularity"]

DAILY_HEADER = ["date", "cluster_id", "min_cents", "avg_cents", "last_cents", "samples"]

RECENT_BATCHES = 5          # 走势用最近 2 批、告警用最近 4 批，留 1 批余量
DAILY_KEEP_DAYS = 31        # 30 天走势 + 今天
CHUNK_ROWS = 400_000        # 重建时每批的行数，控制内存峰值
SCAN_CHUNK = 1 << 20        # 读原始文件的分块大小


def parse_cents(s):
    """价格字符串 → 分（整数），与线上 parse_price 的正则完全一致。"""
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return int(round(float(s) * 100))
    nums = re.findall(r"\d+\.?\d*", str(s).replace(",", ""))
    if not nums:
        return None
    try:
        return int(round(float(nums[0]) * 100))
    except ValueError:
        return None


def shard_of(cluster_id):
    """按 ID 末两位分片，共 100 个分片。"""
    return cluster_id[-2:] if len(cluster_id) >= 2 else "00"


def _split_records(buf):
    """按 CSV 记录边界切分字节块，正确处理引号内的换行。"""
    records = []
    start = 0
    in_quote = False
    i = 0
    n = len(buf)
    while i < n:
        b = buf[i]
        if b == 0x22:                      # '"'
            if in_quote and i + 1 < n and buf[i + 1] == 0x22:
                i += 2                     # 转义的 ""
                continue
            in_quote = not in_quote
        elif b == 0x0A and not in_quote:   # '\n'
            records.append(buf[start:i + 1])
            start = i + 1
        i += 1
    return records, buf[start:]


def _decode_record(rec):
    text = rec.decode("utf-8", "replace")
    try:
        return next(csv.reader(io.StringIO(text)))
    except Exception:
        return None


class DataView:
    def __init__(self, base_dir):
        self.base = base_dir
        self.raw_path = os.path.join(base_dir, RAW_NAME)
        self.view_dir = os.path.join(base_dir, "view")
        self.bp_dir = os.path.join(self.view_dir, "by_shard")
        self.daily_dir = os.path.join(self.view_dir, "daily")

        self.catalog = {}        # cid -> [title, img, url, ref, category, first, last]
        self.batch_total = {}    # category -> 累计批次数
        self.batch_times = {}    # category -> 最近若干批次时间
        self.recent = deque(maxlen=RECENT_BATCHES)
        self.offset = 0
        self.row_count = 0
        self.last_crawl = ""
        self.last_run = ""
        self._cur_batch = None
        self._truncated = set()

    # ---------------- 路径 ----------------

    @staticmethod
    def shard_path_in(dir_path, shard):
        return os.path.join(dir_path, shard + ".csv")

    def bp_path(self, shard):
        return self.shard_path_in(self.bp_dir, shard)

    def daily_path(self, shard):
        return self.shard_path_in(self.daily_dir, shard)

    # ---------------- 读取原始 CSV ----------------

    def iter_records(self, start=0):
        """从原始 CSV 的 start 字节处产出完整记录 (fields, end_offset)。"""
        buf = b""
        pos = start
        header_skipped = start > 0
        with open(self.raw_path, "rb") as f:
            f.seek(start)
            while True:
                chunk = f.read(SCAN_CHUNK)
                if not chunk:
                    break
                buf += chunk
                records, buf = _split_records(buf)
                for rec in records:
                    pos += len(rec)
                    fields = _decode_record(rec)
                    if fields is None:
                        continue
                    if not header_skipped:
                        header_skipped = True
                        if fields and fields[0] == "crawl_time":
                            continue
                    yield fields, pos

    # ---------------- 记录解析 ----------------

    @staticmethod
    def _norm(fields):
        if len(fields) < 8:
            return None
        t = (fields[0] or "").strip()
        if len(t) < 10 or t[4] != "-" or t[7] != "-":
            return None
        cid = (fields[2] or "").strip()
        if not cid.isdigit():
            return None
        return {
            "t": t,
            "date": t[:10],
            "cat": (fields[1] or "").strip() or "all",
            "cid": cid,
            "title": fields[3] or "",
            "price": fields[4] or "",
            "ref": fields[5] or "",
            "discount": fields[6] or "",
            "popularity": fields[7] or "",
            "img": fields[8] if len(fields) > 8 else "",
            "url": fields[9] if len(fields) > 9 else "",
        }

    # ---------------- 批次与目录维护 ----------------

    def _touch_batch(self, row):
        t, cat = row["t"], row["cat"]
        if self._cur_batch is not None and self._cur_batch["t"] == t \
                and self._cur_batch["cat"] == cat:
            batch = self._cur_batch
        else:
            batch = {"t": t, "cat": cat, "items": {}}
            self._cur_batch = batch
            self.recent.append(batch)
            if cat not in self.batch_times:
                self.batch_times[cat] = []
                self.batch_total[cat] = 0
            times = self.batch_times[cat]
            if not times or times[-1] != t:
                times.append(t)
                if len(times) > 20:
                    del times[:-20]
                self.batch_total[cat] += 1
            if t > self.last_crawl:
                self.last_crawl = t
        price = parse_cents(row["price"])
        ref = parse_cents(row["ref"])
        batch["items"][row["cid"]] = [price if price is not None else -1,
                                      ref if ref is not None else -1]

    def _touch_catalog(self, row):
        old = self.catalog.get(row["cid"])
        if old is None:
            self.catalog[row["cid"]] = [
                row["title"], row["img"], row["url"], row["ref"],
                row["cat"], row["t"], row["t"],
            ]
        else:
            old[0] = row["title"] or old[0]
            if row["img"]:
                old[1] = row["img"]
            if row["url"]:
                old[2] = row["url"]
            if row["ref"]:
                old[3] = row["ref"]
            old[4] = row["cat"] or old[4]
            old[6] = row["t"]

    # ---------------- 写分片明细 ----------------

    def _append_shard_rows(self, rows, truncate=False):
        groups = defaultdict(list)
        for r in rows:
            groups[shard_of(r["cid"])].append(r)
        for shard, rs in groups.items():
            path = self.bp_path(shard)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            first = truncate and shard not in self._truncated
            mode = "w" if first else "a"
            new = mode == "w" or not os.path.exists(path)
            if first:
                self._truncated.add(shard)
            with open(path, mode, encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(BP_HEADER)
                for r in rs:
                    w.writerow([r["cid"], r["t"], r["cat"], r["title"], r["price"],
                                r["ref"], r["discount"], r["popularity"]])

    # ---------------- 每日汇总（从分片明细派生） ----------------

    @staticmethod
    def _iter_shard_rows(base_dir, shard):
        path = DataView.shard_path_in(
            os.path.join(base_dir, "view", "by_shard"), shard)
        if not os.path.exists(path):
            return
        with open(path, "r", encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                yield r

    @classmethod
    def read_product_rows(cls, base_dir, cid):
        """从分片里取出单个商品的逐次行。"""
        shard = shard_of(cid)
        rows = []
        for r in cls._iter_shard_rows(base_dir, shard):
            if r.get("cluster_id") == cid:
                rows.append(r)
        return rows

    @staticmethod
    def aggregate_daily(rows, keep_days=DAILY_KEEP_DAYS):
        """逐次行 → {date: [min_cents, sum, last_cents, samples]}，按时间去重。"""
        seen = set()
        by_day = {}
        for r in sorted(rows, key=lambda x: x.get("crawl_time", "")):
            t = r.get("crawl_time", "")
            if not t or t in seen:
                continue
            seen.add(t)
            p = parse_cents(r.get("price"))
            if p is None:
                continue
            d = by_day.get(t[:10])
            if d is None:
                by_day[t[:10]] = [p, p, p, 1]
            else:
                if p < d[0]:
                    d[0] = p
                d[1] += p
                d[2] = p
                d[3] += 1
        if keep_days and len(by_day) > keep_days:
            for day in sorted(by_day)[:-keep_days]:
                del by_day[day]
        return by_day

    def write_daily_shard(self, shard):
        """重写一个分片的日汇总：读取分片明细 → 按 (商品, 日期) 聚合。

        按 crawl_time 去重：原始文件里存在极少量重复行（如 2026-11-25
        13:06:40 那批，是白天修复损坏尾部时的残留），不去重会让样本数虚高，
        也会和读取接口的去重口径不一致。
        """
        per_cid = defaultdict(lambda: defaultdict(dict))
        for r in self._iter_shard_rows(self.base, shard):
            cid = r.get("cluster_id", "")
            t = r.get("crawl_time", "")
            p = parse_cents(r.get("price"))
            if p is None or not t:
                continue
            per_cid[cid][t[:10]][t] = p

        path = self.daily_path(shard)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(DAILY_HEADER)
            for cid in sorted(per_cid):
                by_day = per_cid[cid]
                if len(by_day) > DAILY_KEEP_DAYS:
                    for day in sorted(by_day)[:-DAILY_KEEP_DAYS]:
                        del by_day[day]
                for day in sorted(by_day):
                    pts = sorted(by_day[day].items())      # (时间, 价格)，已去重
                    prices = [p for _t, p in pts]
                    w.writerow([day, cid, min(prices),
                                int(round(sum(prices) / len(prices))),
                                prices[-1], len(prices)])
        os.replace(tmp, path)

    # ---------------- 全量重建 ----------------

    def rebuild(self):
        t0 = time.time()
        os.makedirs(self.bp_dir, exist_ok=True)
        os.makedirs(self.daily_dir, exist_ok=True)

        self.catalog = {}
        self.batch_total = {}
        self.batch_times = {}
        self.recent = deque(maxlen=RECENT_BATCHES)
        self._cur_batch = None
        self._truncated = set()
        self.row_count = 0
        self.offset = 0

        buffer = []
        last_end = 0
        for fields, end in self.iter_records(0):
            row = self._norm(fields)
            if row is None:
                last_end = end
                continue
            self.row_count += 1
            self._touch_catalog(row)
            self._touch_batch(row)
            buffer.append(row)
            if len(buffer) >= CHUNK_ROWS:
                self._append_shard_rows(buffer, truncate=True)
                buffer.clear()
            last_end = end
        if buffer:
            self._append_shard_rows(buffer, truncate=True)
        self.offset = last_end
        self.last_run = time.strftime("%Y-%m-%d %H:%M:%S")

        shards = sorted({shard_of(cid) for cid in self.catalog})
        for i, shard in enumerate(shards, 1):
            self.write_daily_shard(shard)
            if i % 20 == 0:
                print(f"  日汇总 {i}/{len(shards)} 个分片 …", flush=True)

        self.save()
        return time.time() - t0

    # ---------------- 增量 ----------------

    def incremental(self):
        t0 = time.time()
        self.load()
        raw_size = os.path.getsize(self.raw_path)
        if raw_size < self.offset:
            print(f"[Warn] 原始文件变小（{raw_size} < {self.offset}），改为全量重建")
            return self.rebuild()

        shards = set()
        pending = []
        last_end = self.offset
        for fields, end in self.iter_records(self.offset):
            row = self._norm(fields)
            if row is None:
                last_end = end
                continue
            pending.append(row)
            shards.add(shard_of(row["cid"]))
            last_end = end
            if len(pending) >= CHUNK_ROWS:
                self._flush_incremental(pending)
                pending.clear()
        if pending:
            self._flush_incremental(pending)

        if last_end == self.offset:
            print("没有新增数据")
            return time.time() - t0

        for shard in shards:
            self.write_daily_shard(shard)

        self.offset = last_end
        self.last_run = time.strftime("%Y-%m-%d %H:%M:%S")
        self.save()
        return time.time() - t0

    def _flush_incremental(self, rows):
        for r in rows:
            self._touch_catalog(r)
            self._touch_batch(r)
            self.row_count += 1
        self._append_shard_rows(rows)

    # ---------------- 存取 ----------------

    def save(self):
        os.makedirs(self.view_dir, exist_ok=True)
        self._dump_json(os.path.join(self.view_dir, "catalog.json"), {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "products": self.catalog,
        })
        self._dump_json(os.path.join(self.view_dir, "recent.json"), {
            "batches": list(self.recent),
        })
        self._dump_json(os.path.join(self.view_dir, "meta.json"), {
            "version": 1,
            "offset": self.offset,
            "row_count": self.row_count,
            "last_crawl": self.last_crawl,
            "last_run": self.last_run,
            "raw_size": os.path.getsize(self.raw_path),
            "batch_total": self.batch_total,
            "batch_times": self.batch_times,
            "products": len(self.catalog),
        })

    @staticmethod
    def _dump_json(path, obj):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)

    def load(self):
        meta_path = os.path.join(self.view_dir, "meta.json")
        cat_path = os.path.join(self.view_dir, "catalog.json")
        rec_path = os.path.join(self.view_dir, "recent.json")
        if not os.path.exists(meta_path):
            raise FileNotFoundError("视图不存在，请先运行 --rebuild")
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
        self.offset = int(meta.get("offset") or 0)
        self.row_count = int(meta.get("row_count") or 0)
        self.last_crawl = meta.get("last_crawl") or ""
        self.last_run = meta.get("last_run") or ""
        self.batch_total = dict(meta.get("batch_total") or {})
        self.batch_times = {k: list(v) for k, v in (meta.get("batch_times") or {}).items()}
        self.catalog = {}
        if os.path.exists(cat_path):
            with open(cat_path, encoding="utf-8") as f:
                self.catalog = (json.load(f) or {}).get("products") or {}
        self.recent = deque(maxlen=RECENT_BATCHES)
        if os.path.exists(rec_path):
            with open(rec_path, encoding="utf-8") as f:
                for b in (json.load(f) or {}).get("batches") or []:
                    self.recent.append(b)
        return self

    # ---------------- 校验 ----------------

    def verify(self, samples=200, seed=20261125):
        """抽样重算，与视图逐项比对。返回 (检查数, 差异列表)。"""
        if not self.catalog:
            self.load()
        ids = list(self.catalog)
        if not ids:
            return 0, [("catalog", "为空")]
        rnd = random.Random(seed)
        picked = set(rnd.sample(ids, min(samples, len(ids))))
        picked.update(ids[:20])
        by_shard = defaultdict(set)
        for cid in picked:
            by_shard[shard_of(cid)].add(cid)

        raw_daily = defaultdict(lambda: defaultdict(dict))
        raw_rows = defaultdict(list)
        raw_last = {}
        raw_ref = {}     # 最后一个非空原价（视图刻意保留，避免被空值覆盖）
        raw_title = {}
        for fields, end in self.iter_records(0):
            if self.offset and end > self.offset:
                break          # 只比对视图已消化的区间，之后的批次由下次提炼处理
            row = self._norm(fields)
            if row is None or row["cid"] not in picked:
                continue
            p = parse_cents(row["price"])
            if p is not None:
                # 用 (日期 -> {时间: 价格}) 去重，与日汇总口径一致
                raw_daily[row["cid"]][row["date"]][row["t"]] = p
            raw_rows[row["cid"]].append((row["t"], row["price"]))
            raw_last[row["cid"]] = row
            if row["ref"]:
                raw_ref[row["cid"]] = row["ref"]
            if row["title"]:
                raw_title[row["cid"]] = row["title"]

        # 视图侧：读涉及的分片
        got_daily = defaultdict(dict)
        got_rows = defaultdict(dict)
        for shard, cids in by_shard.items():
            for r in self._iter_shard_rows(self.base, shard):
                cid = r.get("cluster_id")
                if cid not in cids:
                    continue
                got_rows[cid].setdefault(r["crawl_time"], r["price"])
            path = self.daily_path(shard)
            if os.path.exists(path):
                with open(path, encoding="utf-8", newline="") as f:
                    for r in csv.DictReader(f):
                        cid = r["cluster_id"]
                        if cid in cids:
                            got_daily[cid][r["date"]] = (
                                int(r["min_cents"]), int(r["avg_cents"]),
                                int(r["last_cents"]), int(r["samples"]))

        diffs = []
        checks = 0
        for cid in sorted(picked):
            want = {}
            for day, pts in raw_daily.get(cid, {}).items():
                prices = [p for _t, p in sorted(pts.items())]
                want[day] = (min(prices), int(round(sum(prices) / len(prices))),
                             prices[-1], len(prices))
            checks += 1
            if got_daily.get(cid, {}) != want:
                diffs.append(("daily", cid, got_daily.get(cid), want))

            want_rows = {}
            for t, price in raw_rows.get(cid, []):
                want_rows.setdefault(t, price)
            checks += 1
            if got_rows.get(cid, {}) != want_rows:
                diffs.append(("by_shard", cid, len(got_rows.get(cid, {})),
                              len(want_rows)))

            last = raw_last.get(cid)
            cat = self.catalog.get(cid)
            if last and cat:
                checks += 1
                # 标题/原价按「最后一个非空值」比对：视图的语义是保留最近一次
                # 有效报价信息，空值不会把已知信息覆盖掉。
                if cat[0] != raw_title.get(cid, last["title"]) \
                        or cat[3] != raw_ref.get(cid, last["ref"]) \
                        or cat[6] != last["t"]:
                    diffs.append(("catalog", cid, [cat[0], cat[3], cat[6]],
                                  [raw_title.get(cid, last["title"]),
                                   raw_ref.get(cid, last["ref"]), last["t"]]))
        return checks, diffs


# ---------------- 供服务端使用的读取函数 ----------------

def load_view(base_dir):
    return DataView(base_dir).load()


def load_product_rows(base_dir, cid):
    """单个商品的逐次明细（按 crawl_time 去重，保持时间顺序）。"""
    rows = DataView.read_product_rows(base_dir, cid)
    seen = set()
    out = []
    for r in rows:
        t = r.get("crawl_time", "")
        if t in seen:
            continue
        seen.add(t)
        out.append(r)
    out.sort(key=lambda x: x.get("crawl_time", ""))
    return out


def load_product_daily(base_dir, cid):
    """单商品的日汇总 [(date, min_cents, avg_cents, last_cents, samples)]。"""
    path = DataView.shard_path_in(
        os.path.join(base_dir, "view", "daily"), shard_of(cid))
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            if r.get("cluster_id") != cid:
                continue
            out.append((r["date"], int(r["min_cents"]), int(r["avg_cents"]),
                        int(r["last_cents"]), int(r["samples"])))
    out.sort(key=lambda x: x[0])
    return out
