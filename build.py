#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
直播源自动维护：抓多个上游 m3u/txt → 解析 → 频道名归一 → 分组标准化 → 去重合并
→ 输出 APTV 可订阅的 tv.m3u 与 tv.txt（外加一份 build_report.txt）。

用法：
    python3 build.py                # 只合并，不做连通性检测（适合 GitHub Actions 等境外节点）
    python3 build.py --check 60     # 额外对每频道前 60 条线路做连通性抽检并剔除死链（适合国内机器跑）
    python3 build.py --check 60 --threads 32
"""

import argparse
import concurrent.futures as cf
import os
import re
import ssl
import sys
import time
import urllib.request
from collections import defaultdict

# ---------------------------------------------------------------- 上游源
# 顺序即优先级：越靠前，同一频道的线路越靠前；v6=1 表示需要 IPv6 网络
SOURCES = [
    {"name": "Kimentanm-aptv", "url": "https://raw.githubusercontent.com/Kimentanm/aptv/master/m3u/iptv.m3u", "v6": 0},
    {"name": "vbskycn-iptv4", "url": "https://raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv4.m3u", "v6": 0},
    {"name": "Guovin-TV", "url": "https://raw.githubusercontent.com/Guovin/TV/gd/output/result.m3u", "v6": 0},
    {"name": "fanmingming-ipv6", "url": "https://raw.githubusercontent.com/fanmingming/live/main/tv/m3u/ipv6.m3u", "v6": 1},
]

# ---------------------------------------------------------------- 分组归类
# 按关键字把上游五花八门的分组（含 emoji）收进固定几档
GROUP_RULES = [
    ("央视频道", ["央视", "CCTV"]),
    ("卫视频道", ["卫视"]),
    ("港台频道", ["香港", "台湾", "澳门", "港台", "TVB", "凤凰"]),
    ("电影频道", ["电影", "影院", "剧场"]),
    ("体育频道", ["体育", "足球", "篮球", "赛事"]),
    ("纪录频道", ["纪录", "纪实", "探索"]),
    ("少儿频道", ["少儿", "卡通", "动漫", "动画"]),
    ("音乐频道", ["音乐"]),
    ("地方频道", ["频道"]),   # 兜底：xx频道 一律算地方
]

MAX_PER_CHANNEL = 4          # 每个频道最多保留几条线路
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"


def fetch(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return r.read().decode("utf-8", errors="replace")


ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')


def parse_m3u(text):
    lines = [l.strip() for l in text.splitlines()]
    out = []
    for i, line in enumerate(lines):
        if not line.startswith("#EXTINF"):
            continue
        pairs = ATTR_RE.findall(line)
        attrs = dict(pairs)
        extra = [(k, v) for k, v in pairs if k not in ("tvg-name", "tvg-logo", "group-title", "tvg-id")]
        title = line.split(",", 1)[1].strip() if "," in line else ""
        url = ""
        for j in range(i + 1, min(i + 4, len(lines))):
            if lines[j] and not lines[j].startswith("#"):
                url = lines[j]
                break
        if not url or not url.lower().startswith(("http://", "https://")):
            continue
        if re.search(r"更新时间|更新于|最后更新", attrs.get("group-title", "")) or re.match(r"^\d{4}-\d{2}-\d{2}", title):
            continue
        if re.search(r"\.(mp4|mkv|flv|avi)(\?|$)", url, re.I) or "kwimgs.com" in url:
            continue
        out.append({
            "name": attrs.get("tvg-name") or title,
            "title": title,
            "group": attrs.get("group-title", ""),
            "logo": attrs.get("tvg-logo", ""),
            "extra": extra,
            "url": url,
        })
    return out


def parse_txt(text):
    out, group = [], ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "#genre#" in line:
            group = line.split(",", 1)[0].strip()
            continue
        if "," not in line:
            continue
        name, url = line.split(",", 1)
        url = url.strip()
        if url.lower().startswith(("http://", "https://")):
            if re.search(r"\.(mp4|mkv|flv|avi)(\?|$)", url, re.I) or "kwimgs.com" in url:
                continue
            out.append({"name": name.strip(), "title": name.strip(), "group": group, "logo": "", "extra": [], "url": url})
    return out


def classify_group(items):
    """同一频道可能来自不同分组，用多数投票决定归属"""
    votes = defaultdict(int)
    for it in items:
        votes[classify(it["group"], it["title"] or it["name"])] += 1
    best = max(votes.items(), key=lambda x: (x[1], x[0] != "其他频道"))
    return best[0]


def classify(raw_group, title):
    blob = f"{raw_group} {title}".upper()
    for name, kws in GROUP_RULES:
        for kw in kws:
            if kw.upper() in blob:
                return name
    return "其他频道"


CCTV_FIX = re.compile(r"^CCTV[\s\-]?(\d+\+?|5\+)$", re.I)


def norm_key(name):
    """频道去重键：把 CCTV-1综合 / CCTV1 / cctv-1 归一成一类"""
    s = re.sub(r"\s+", "", name).upper()
    s = s.replace("（", "(").replace("）", ")")
    m = CCTV_FIX.match(s)
    if m:
        return "CCTV-" + m.group(1)
    return s


def check_one(url, timeout=5):
    """拉流连通性抽检：能拿到 200/206 且（若是 m3u8）含 #EXTM3U 就算活"""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Range": "bytes=0-2048"})
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            body = r.read(2048)
            code = r.status
        ms = int((time.time() - t0) * 1000)
        if code not in (200, 206):
            return False, ms
        if b"#EXTM3U" not in body and not body.lstrip()[:1] == b"\x47":  # m3u8 或 ts 同步字节
            return False, ms
        return True, ms
    except Exception:
        return False, 9999


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", type=int, default=0, help="每频道抽检前 N 条线路（0=不检测）")
    ap.add_argument("--threads", type=int, default=24)
    ap.add_argument("--out", default="out", help="输出目录")
    args = ap.parse_args()

    entries, log = [], []
    for src in SOURCES:
        try:
            text = fetch(src["url"])
            if "#EXTINF" in text[:8000]:
                items = parse_m3u(text)
            else:
                items = parse_txt(text)
            if not items:
                items = parse_m3u(text) or parse_txt(text)
        except Exception as e:
            log.append(f"[抓取失败] {src['name']}: {e}")
            continue
        for it in items:
            it["src_prio"] = SOURCES.index(src)
            it["v6"] = src["v6"]
        entries.extend(items)
        log.append(f"[抓取] {src['name']}: {len(items)} 条")

    # 去重：同一频道同一 URL 只留一条
    uniq, seen = [], set()
    for it in entries:
        k = (norm_key(it["name"] or it["title"]), it["url"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(it)
    log.append(f"[去重] {len(entries)} -> {len(uniq)} 条")

    # 按频道聚合
    chans = defaultdict(list)
    for it in uniq:
        chans[norm_key(it["name"] or it["title"])].append(it)

    # 每条频道内排序：源优先级 → IPv4 优先 → 原顺序
    for k in chans:
        chans[k].sort(key=lambda x: (x["src_prio"], x["v6"]))

    # 可选连通性抽检
    if args.check > 0:
        targets = []
        for k, items in chans.items():
            targets.extend(items[: args.check])
        log.append(f"[抽检] 待检 {len(targets)} 条，超时 5s")
        results = {}
        with cf.ThreadPoolExecutor(max_workers=args.threads) as pool:
            futs = {pool.submit(check_one, t["url"]): t["url"] for t in targets}
            for f in cf.as_completed(futs):
                url = futs[f]
                results[url] = f.result()
        alive = sum(1 for v in results.values() if v[0])
        log.append(f"[抽检] 活 {alive} / 死 {len(results) - alive}")
        kept = defaultdict(list)
        for k, items in chans.items():
            good = [t for t in items if results.get(t["url"], (True,))[0]]
            kept[k] = good if good else items[:1]   # 全死就保底留一条
        chans = kept

    # 输出
    os.makedirs(args.out, exist_ok=True)
    lines_m3u = ["#EXTM3U"]
    lines_txt, report = [], []
    total = 0
    groups_cnt = defaultdict(int)
    for k in sorted(chans, key=lambda x: (x != "CCTV-1", x)):
        items = chans[k][:MAX_PER_CHANNEL]
        if not items:
            continue
        gname = classify_group(items)
        if items[0]["v6"]:
            gname = "IPv6专区(需IPv6网络)"
        for idx, it in enumerate(items):
            title = it["title"] or it["name"]
            gname_use = gname
            extra = "".join(f' {k}="{v}"' for k, v in it.get("extra", []))
            lines_m3u.append(
                f'#EXTINF:-1 tvg-name="{it["name"]}" tvg-logo="{it["logo"]}" group-title="{gname_use}"{extra},{title}'
            )
            lines_m3u.append(it["url"])
            total += 1
        groups_cnt[gname] += 1
        report.append(f"{gname}\t{items[0]['title'] or items[0]['name']}\t{len(items)}")

    txt_by_group = defaultdict(list)
    for k in sorted(chans):
        items = chans[k][:MAX_PER_CHANNEL]
        if not items:
            continue
        gname = classify_group(items)
        if items[0]["v6"]:
            gname = "IPv6专区(需IPv6网络)"
        for it in items:
            txt_by_group[gname].append(f"{it['title'] or it['name']},{it['url']}")
    for g in txt_by_group:
        lines_txt.append(f"{g},#genre#")
        lines_txt.extend(txt_by_group[g])

    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    m3u_path = os.path.join(args.out, "tv.m3u")
    txt_path = os.path.join(args.out, "tv.txt")
    rep_path = os.path.join(args.out, "build_report.txt")
    with open(m3u_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines_m3u) + "\n")
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines_txt) + "\n")

    log.append(f"[输出] 频道 {len(chans)} 个，线路 {total} 条")
    for g, c in sorted(groups_cnt.items(), key=lambda x: -x[1]):
        log.append(f"    {g}: {c} 个频道")
    helptext = f"构建时间: {stamp}\n源: " + ", ".join(s["name"] for s in SOURCES)
    with open(rep_path, "w", encoding="utf-8") as f:
        f.write(helptext + "\n\n" + "\n".join(log) + "\n\n分组详情:\n" + "\n".join(report) + "\n")
    print(helptext)
    print("\n".join(log))


if __name__ == "__main__":
    sys.exit(main())
