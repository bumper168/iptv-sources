#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SeeTV 直播源聚合器（多上游 + 监控 + 自动发布）

覆盖上游：
  1. Guovin/iptv-api      —— 采集/校验/测速后的成品列表（官方 Pages）
  2. iptv-org/iptv        —— 全球频道，按国家拆分（cn/hk/tw/mo）
  3. hujingguang/ChinaIPTV—— 纯国内 CCTV + 卫视，实时更新
  4. yunnysunny/iptv-sources —— 仓库本身不托管 m3u，按它的上游清单等价采集
  5. dongyubin/IPTV       —— README 精选链接集合，自动提取其中的 m3u 订阅并合并

流程：下载 → 去重 → 同名聚类 → 并发测速 → 分类 → 输出 m3u → 记录上游变更 → 推送

用法：
  python aggregate_sources.py                    # 本地跑一遍，输出到 output/
  python aggregate_sources.py --push api         # 跑完用 GitHub API 推送（需 GITHUB_TOKEN）
  python aggregate_sources.py --push git         # 跑完用 git commit/push（Actions 里用）
  python aggregate_sources.py --no-test          # 跳过测速，快速验证解析
"""
import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

from update_sources import (  # noqa: E402  复用已有解析/分类/写出逻辑
    CATEGORY_NAMES,
    CUSTOM_CHANNELS,
    QUALITY_ORDER,
    detect_province,
    detect_quality,
    is_blacklisted,
    parse_m3u,
    write_direct_sources,
    write_m3u,
)

# ============================ 配置 ============================
GITHUB_USER = os.environ.get("REPO_OWNER", "bumper168")
GITHUB_REPO = os.environ.get("REPO_NAME", "iptv-sources")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_API = "https://api.github.com"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")

CST = timezone(timedelta(hours=8))
STATE_FILE = os.path.join(BASE_DIR, "monitor.json")
STATUS_FILE = os.path.join(BASE_DIR, "STATUS.md")
OUTPUT_DIR = os.path.join(BASE_DIR, "output")

MAX_TEST = int(os.environ.get("MAX_TEST", "6000"))       # 单次最多测速的候选数
TEST_WORKERS = int(os.environ.get("TEST_WORKERS", "64"))
CAND_PER_NAME = int(os.environ.get("CAND_PER_NAME", "6"))  # 每个频道名最多送测几个
KEEP_PER_NAME = int(os.environ.get("KEEP_PER_NAME", "3"))  # 每个频道名最终保留几个
STALE_DAYS = int(os.environ.get("STALE_DAYS", "7"))       # 上游数据超这么多天 → 降级为兜底（只补位）
PAUSE_DAYS = int(os.environ.get("PAUSE_DAYS", "90"))      # 超这么多天 → 直接不再采集
DOWNLOAD_WORKERS = 8
TEST_TIMEOUT = 6

# ---------- 上游定义 ----------
# mode: m3u_list（直接是 m3u 列表）/ readme_links（从 README 提取订阅链接）
SOURCES = [
    {
        "id": "guovin",
        "name": "Guovin/IPTV-API",
        "repo": "Guovin/iptv-api",
        "mode": "m3u_list",
        "priority": 1,          # 数字越小越优先
        "lists": [
            "https://guovin.github.io/iptv-api/result.m3u",
        ],
        "note": "官方 Pages 成品（采集+校验+测速）",
    },
    {
        "id": "iptvorg",
        "name": "iptv-org/iptv",
        "repo": "iptv-org/iptv",
        "mode": "m3u_list",
        "priority": 2,
        "lists": [
            "https://iptv-org.github.io/iptv/countries/cn.m3u",
            "https://iptv-org.github.io/iptv/countries/hk.m3u",
            "https://iptv-org.github.io/iptv/countries/tw.m3u",
            "https://iptv-org.github.io/iptv/countries/mo.m3u",
        ],
        "note": "全球频道库，取中国/港/澳/台",
    },
    {
        "id": "chinaiptv",
        "name": "hujingguang/ChinaIPTV",
        "repo": "hujingguang/ChinaIPTV",
        "mode": "m3u_list",
        "priority": 1,
        "lists": [
            "https://raw.githubusercontent.com/hujingguang/ChinaIPTV/main/cnTV_AutoUpdate.m3u8",
            "https://raw.githubusercontent.com/hujingguang/ChinaIPTV/main/cnTV1_ALL.m3u8",
            "https://cdn.jsdelivr.net/gh/hujingguang/ChinaIPTV@main/cnTV_AutoUpdate.m3u8",
        ],
        "note": "纯国内 CCTV + 卫视",
    },
    {
        "id": "yunnysunny",
        "name": "yunnysunny/iptv-sources",
        "repo": "yunnysunny/iptv-sources",
        "mode": "m3u_list",
        "priority": 3,
        # 该仓库只提供 Docker/Pages 生成器，官方未托管静态 m3u，
        # 因此按它 README 里声明的上游清单等价采集；
        # 若以后你部署了自己的 Pages，把地址填到 YUNNYSUNNY_M3U 环境变量即可自动切换。
        "lists": [
            os.environ.get("YUNNYSUNNY_M3U", "") or
            "https://raw.githubusercontent.com/vbskycn/iptv/master/tv/iptv4.m3u",
            "https://raw.githubusercontent.com/qwerttvv/Beijing-IPTV/master/IPTV-Unicom.m3u",
            "https://raw.githubusercontent.com/qwerttvv/Beijing-IPTV/master/IPTV-Mobile.m3u",
        ],
        "note": "官方无静态源，等价采集其上游清单",
    },
    {
        "id": "dongyubin",
        "name": "dongyubin/IPTV",
        "repo": "dongyubin/IPTV",
        "mode": "readme_links",
        "priority": 3,
        "readme": "https://raw.githubusercontent.com/dongyubin/IPTV/main/README.md",
        "max_lists": 14,
        "note": "README 精选订阅，自动提取合并",
    },
]

# README 里允许提取的订阅域名（避免把私人/内网/失效地址拉进来）
README_ALLOW_HOSTS = (
    "raw.githubusercontent.com",
    "cdn.jsdelivr.net",
    "testingcf.jsdelivr.net",
    "iptv-org.github.io",
    "gitee.com",
)
README_MAX_PER_HOST = 6

# 明显不是电视直播的地址（音频/音乐站）
URL_BLACKLIST = ("qingting.fm", ".mp3", ".aac", "douban.com", "music.163.com")

# 地方台常见频道后缀词：用于把「珠江/钱江/公共」这类归到地方
LOCAL_CHANNEL_WORDS = (
    "新闻综合", "综合频道", "公共", "影视", "都市", "生活", "教育", "少儿", "纪实",
    "文旅", "法制", "法治", "体育休闲", "导视", "睛彩", "经济", "民生", "新闻",
    "珠江", "钱江", "卫视", "电视台", "广播电视台", "田园", "乡村",
)

CCTV_PAY_WORDS = ("风云音乐", "风云足球", "风云剧场", "风云足球", "第一剧场", "怀旧剧场",
                  "国防军事", "世界地理", "女性时尚", "高尔夫", "兵器科技", "文化精品",
                  "央视台球", "CHC", "CCTV", "央视")

# 频道名归一化：把同一路频道的不同写法合到一起
NAME_ALIAS = {
    "cctv1": "CCTV-1 综合", "cctv-1": "CCTV-1 综合", "cctv1综合": "CCTV-1 综合", "央视一套": "CCTV-1 综合",
    "cctv2": "CCTV-2 财经", "cctv-2": "CCTV-2 财经", "央视二套": "CCTV-2 财经",
    "cctv3": "CCTV-3 综艺", "cctv-3": "CCTV-3 综艺",
    "cctv4": "CCTV-4 中文国际", "cctv-4": "CCTV-4 中文国际",
    "cctv5": "CCTV-5 体育", "cctv-5": "CCTV-5 体育",
    "cctv5+": "CCTV-5+ 体育赛事", "cctv-5+": "CCTV-5+ 体育赛事",
    "cctv6": "CCTV-6 电影", "cctv-6": "CCTV-6 电影",
    "cctv7": "CCTV-7 国防军事", "cctv-7": "CCTV-7 国防军事",
    "cctv8": "CCTV-8 电视剧", "cctv-8": "CCTV-8 电视剧",
    "cctv9": "CCTV-9 纪录", "cctv-9": "CCTV-9 纪录",
    "cctv10": "CCTV-10 科教", "cctv-10": "CCTV-10 科教",
    "cctv11": "CCTV-11 戏曲", "cctv-11": "CCTV-11 戏曲",
    "cctv12": "CCTV-12 社会与法", "cctv-12": "CCTV-12 社会与法",
    "cctv13": "CCTV-13 新闻", "cctv-13": "CCTV-13 新闻",
    "cctv14": "CCTV-14 少儿", "cctv-14": "CCTV-14 少儿",
    "cctv15": "CCTV-15 音乐", "cctv-15": "CCTV-15 音乐",
    "cctv16": "CCTV-16 奥林匹克", "cctv-16": "CCTV-16 奥林匹克",
    "cctv17": "CCTV-17 农业农村", "cctv-17": "CCTV-17 农业农村",
}

log_lock = __import__("threading").Lock()


def log(msg):
    with log_lock:
        print(msg, flush=True)


def now_cst():
    return datetime.now(CST)


# ============================ 下载 ============================
def http_get(url, timeout=25, binary=False):
    """返回 (status, text_or_bytes, headers)。失败时 status=0。"""
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=timeout)
        if r.status_code >= 400:
            return r.status_code, "", dict(r.headers)
        if binary:
            return r.status_code, r.content, dict(r.headers)
        return r.status_code, r.content.decode("utf-8", errors="ignore"), dict(r.headers)
    except Exception as exc:  # noqa: BLE001
        return 0, f"{type(exc).__name__}: {exc}"[:120], {}


def parse_txt(content):
    """解析 txt 源：每行 名称,地址 或 名称#地址"""
    out = []
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        m = re.match(r'^([^,]+?)\s*,\s*((?:https?|rtmp|rtsp|migu|p2p)://\S+)', line)
        if m:
            out.append({"name": m.group(1).strip(), "url": m.group(2).strip(),
                        "logo": "", "group": "", "quality": ""})
            continue
        m = re.match(r'^([^#]+?)\s*#\s*((?:https?|rtmp|rtsp|migu|p2p)://\S+)', line)
        if m:
            out.append({"name": m.group(1).strip(), "url": m.group(2).strip(),
                        "logo": "", "group": "", "quality": ""})
    return out


def parse_any(content):
    low = content.lstrip()[:200].lower()
    if "#extm3u" in low or "#extinf" in low:
        return parse_m3u(content)
    return parse_txt(content)


def extract_readme_links(content, max_lists=14):
    """从 README 提取可用的订阅链接（限定域名 + 去重 + 限量）。"""
    found = re.findall(r'https?://[^\s\)\]"\'<>|`]+?\.(?:m3u8?|txt)', content)
    picked, per_host = [], {}
    for url in found:
        url = url.strip().rstrip('.,;')
        host = re.sub(r'^https?://', '', url).split('/')[0].lower()
        if host not in README_ALLOW_HOSTS:
            continue
        if url in picked:
            continue
        if per_host.get(host, 0) >= README_MAX_PER_HOST:
            continue
        per_host[host] = per_host.get(host, 0) + 1
        picked.append(url)
        if len(picked) >= max_lists:
            break
    return picked


def date_in_content(content):
    hits = re.findall(r'20\d{2}-\d{2}-\d{2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?', content[:6000])
    return max(hits) if hits else ""


# ============================ 单源抓取 ============================
def fetch_source(src):
    """抓取单个上游，返回 dict(状态/频道/元信息)"""
    started = time.time()
    entry = {
        "id": src["id"], "name": src["name"], "repo": src.get("repo", ""),
        "mode": src["mode"], "note": src.get("note", ""),
        "ok": False, "status": "", "channels": [], "lists_used": 0,
        "bytes": 0, "sha256": "", "data_date": "", "checked_at": now_cst().strftime("%Y-%m-%d %H:%M"),
        "elapsed": 0,
    }
    channels = []
    digest = hashlib.sha256()
    used, errors = 0, []

    lists = src.get("lists", [])
    if src["mode"] == "readme_links":
        st, text, _ = http_get(src["readme"])
        if st != 200:
            entry["status"] = f"README 拉取失败({st})"
            entry["channels"] = []
            return entry
        lists = extract_readme_links(text, src.get("max_lists", 14))
        entry["data_date"] = date_in_content(text)
        digest.update(text.encode("utf-8", "ignore"))

    for url in lists:
        if not url:
            continue
        st, text, _ = http_get(url)
        if st != 200 or not isinstance(text, str) or len(text) < 20:
            errors.append(f"{url[:60]}({st})")
            continue
        parsed = parse_any(text)
        if not parsed:
            errors.append(f"{url[:60]}(无有效频道)")
            continue
        used += 1
        entry["bytes"] += len(text.encode("utf-8", "ignore"))
        digest.update(text.encode("utf-8", "ignore"))
        if not entry["data_date"]:
            entry["data_date"] = date_in_content(text)
        log(f"    · {url[:70]} → {len(parsed)} 个频道")
        for ch in parsed:
            ch["_source"] = src["id"]
            ch["_priority"] = src.get("priority", 5)
            channels.append(ch)

    entry["channels"] = channels
    entry["lists_used"] = used
    entry["sha256"] = digest.hexdigest()[:16] if channels else ""
    entry["elapsed"] = round(time.time() - started, 1)
    if channels:
        entry["ok"] = True
        entry["status"] = "正常" if not errors else f"部分失败({len(errors)})"
    else:
        entry["status"] = "全部失败：" + ("; ".join(errors[:2]) if errors else "无可用列表")
    return entry


# ============================ 频道处理 ============================
def is_valid_channel(ch):
    """过滤明显无效的频道条目（时间戳名、音频地址等）"""
    name = (ch.get("name") or "").strip()
    url = ch.get("url") or ""
    if len(name) < 2 or len(name) > 40:
        return False
    if re.fullmatch(r'[\d\s:\-./年月日]+', name):
        return False
    if re.search(r'更新时间|#genre#|^#', name):
        return False
    if any(bad in url.lower() for bad in URL_BLACKLIST):
        return False
    if not re.match(r'^(?:[a-z0-9]+)://', url, re.I):
        return False
    return True


def classify_smart(name):
    """比上游关键字表更稳的分类：央视 → 卫视 → 港台 → 国外 → 地方 → 其他"""
    low = name.lower()
    if any(w.lower() in low for w in CCTV_PAY_WORDS):
        return "yangshi"
    if "卫视" in name:
        return "weishi"
    if any(k in low for k in ("香港", "澳门", "台湾", "tvb", "凤凰", "atv", "now tv", "星空",
                              "hong kong", "macau", "taiwan", "phoenix")):
        return "gangtai"
    if any(k in low for k in ("cnn", "bbc", "nhk", "kbs", "hbo", "disney", "国家地理",
                              "national geographic", "discovery", "france 24", "dw ")):
        return "guowai"
    if detect_province(name) != "其他":
        return "difang"
    if any(w in name for w in LOCAL_CHANNEL_WORDS):
        return "difang"
    return "other"


def normalize_name(name):
    n = name.strip()
    n = re.sub(r'\[[^\]]*\]', '', n)
    n = re.sub(r'\([^)]*\)', '', n)
    n = re.sub(r'（[^）]*）', '', n)
    n = re.sub(r'\s*[-_]?\s*(高清|超清|蓝光|标清|FHD|UHD|HD|SD|4K|8K)\s*$', '', n, flags=re.I)
    n = re.sub(r'\s*(1080|720|576|540|480)[pP]\s*$', '', n)
    n = re.sub(r'\s+', ' ', n).strip()
    key = n.lower().replace(' ', '').replace('　', '')
    if key in NAME_ALIAS:
        return NAME_ALIAS[key]
    m = re.match(r'^(cctv)[-_ ]?(\d{1,2}\+?)$', key)
    if m:
        std = f"CCTV-{m.group(2)}"
        for k, v in NAME_ALIAS.items():
            if k.replace('-', '') == std.lower().replace('-', ''):
                return v
        return std
    return n


def probe(url):
    """可用性探测，返回延迟毫秒或 None"""
    if not re.match(r'^[a-z0-9]+://', url, re.I):
        return None
    if url.startswith("migu://"):
        return 1  # 动态生成，交给 App 处理
    start = time.time()
    try:
        headers = {"User-Agent": UA, "Connection": "close", "Range": "bytes=0-2047"}
        r = requests.get(url, headers=headers, timeout=(4, TEST_TIMEOUT), stream=True, allow_redirects=True)
        if r.status_code >= 400:
            r.close()
            return None
        ct = (r.headers.get("content-type") or "").lower()
        data = b""
        for chunk in r.iter_content(1024):
            data += chunk
            if len(data) >= 2048:
                break
        r.close()
        if not data:
            return None
        low = data.decode("utf-8", "ignore").lower()
        if "#extm3u" in low or "#ext-x" in low or "mpegurl" in ct:
            return int((time.time() - start) * 1000)
        if "<html" in low or "<head" in low or "<!doctype" in low:
            return None
        return int((time.time() - start) * 1000)  # 二进制 ts/flv 流
    except Exception:  # noqa: BLE001
        return None


def build_pool(entries):
    """合并所有上游频道，去重后按频道名聚类"""
    seen_url, merged = set(), []
    all_ch = []
    for e in entries:
        all_ch.extend(e["channels"])
    # 自定义/动态频道优先占位
    for ch in all_ch:
        ch["_priority"] = ch.get("_priority", 5)
    all_ch.sort(key=lambda c: (c.get("_priority", 5), 0 if c["url"].startswith("migu://") else 1))

    by_name = {}
    for ch in all_ch:
        if not is_valid_channel(ch):
            continue
        if not ch.get("url") or ch["url"] in seen_url:
            continue
        if not ch.get("_custom") and is_blacklisted(ch["name"]):
            continue
        seen_url.add(ch["url"])
        ch["quality"] = detect_quality(ch["name"])
        ch["_norm"] = normalize_name(ch["name"])
        merged.append(ch)
        by_name.setdefault(ch["_norm"], []).append(ch)

    candidates = []
    for norm, group in by_name.items():
        group.sort(key=lambda c: (c.get("_priority", 5), -QUALITY_ORDER.get(c["quality"], 0)))
        candidates.extend(group[:CAND_PER_NAME])
    return merged, candidates, by_name


def test_all(candidates, no_test=False):
    if no_test:
        for ch in candidates:
            ch["_delay"] = 0
        return candidates
    limit = candidates[:MAX_TEST]
    log(f"    送测 {len(limit)} 个候选（并发 {TEST_WORKERS}）...")
    alive, done = [], 0
    with ThreadPoolExecutor(max_workers=TEST_WORKERS) as ex:
        futures = {ex.submit(probe, ch["url"]): ch for ch in limit}
        for fut in as_completed(futures):
            ch = futures[fut]
            done += 1
            delay = fut.result()
            if delay is not None:
                ch["_delay"] = delay
                alive.append(ch)
            if done % 400 == 0:
                log(f"      已测 {done}/{len(limit)}，通过 {len(alive)}")
    return alive


def finalize(alive):
    """每个频道名保留最好的若干个"""
    by_name = {}
    for ch in alive:
        by_name.setdefault(ch["_norm"], []).append(ch)
    result = []
    for norm, group in by_name.items():
        group.sort(key=lambda c: (c.get("_delay", 99999), -QUALITY_ORDER.get(c["quality"], 0)))
        if group and group[0]["url"].startswith("migu://"):
            picked = [g for g in group if g["url"].startswith("migu://")][:KEEP_PER_NAME]
        else:
            picked = group[:KEEP_PER_NAME]
        for ch in picked:
            ch["_category"] = ch.get("_category") or classify_smart(ch["name"])
            result.append(ch)
    return result


def add_custom_channels(channels):
    """加入固定/动态频道（咪咕 migu:// 等），不受测速影响"""
    existing = {c["url"] for c in channels}
    names = {c["_norm"] for c in channels}
    added = []
    for raw in CUSTOM_CHANNELS:
        if raw["url"] in existing:
            continue
        norm = normalize_name(raw["name"])
        ch = {
            "name": raw["name"], "url": raw["url"], "logo": raw.get("logo", ""),
            "group": "", "quality": detect_quality(raw["name"]), "_custom": True,
            "_norm": norm, "_delay": 0, "_source": "custom",
            "_category": raw.get("category") or classify_smart(raw["name"]),
        }
        if norm in names and not raw["url"].startswith("migu://"):
            continue
        channels.append(ch)
        existing.add(ch["url"])
        added.append(ch)
    return added


def sort_key(ch):
    cat = ch["_category"]
    name = ch["name"]
    if cat == "yangshi":
        m = re.search(r'cctv[-_ ]?(\d{1,2}\+?)', name, re.I)
        num = 99
        if m:
            num = int(re.sub(r'\D', '', m.group(1)) or 99)
        return (0, num, ch.get("_delay", 9999))
    if cat == "weishi":
        return (0, name)
    if cat == "difang":
        return (detect_province(name) != "广东", detect_province(name), name)
    return (0, name)


# ============================ 输出 ============================
def write_outputs(channels, entries, stats):
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    by_cat = {}
    for ch in channels:
        by_cat.setdefault(ch["_category"], []).append(ch)
    for cat in by_cat:
        by_cat[cat].sort(key=sort_key)

    files = []
    for cat, name in CATEGORY_NAMES.items():
        chs = by_cat.get(cat, [])
        if not chs:
            continue
        path = os.path.join(OUTPUT_DIR, f"{cat}.m3u")
        write_m3u(chs, path, name)
        files.append(path)

    all_path = os.path.join(OUTPUT_DIR, "all.m3u")
    write_m3u([c for c in channels], all_path, "全部频道")
    files.append(all_path)

    direct_path = os.path.join(OUTPUT_DIR, "direct_sources.m3u")
    write_direct_sources(channels, direct_path)
    files.append(direct_path)

    # TXT 版本（播放器兼容）
    txt_path = os.path.join(OUTPUT_DIR, "result.txt")
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(f"更新时间,{now_cst().strftime('%Y-%m-%d %H:%M')}\n")
        for cat, name in CATEGORY_NAMES.items():
            chs = by_cat.get(cat, [])
            if not chs:
                continue
            f.write(f"{name},#genre#\n")
            for ch in chs:
                f.write(f"{ch['name']},{ch['url']}\n")
    files.append(txt_path)

    # 总报告
    build_status(channels, entries, stats)
    return files


def build_status(channels, entries, stats):
    lines = []
    lines.append("# SeeTV 直播源监控状态\n")
    lines.append(f"- 最后检查：**{now_cst().strftime('%Y-%m-%d %H:%M')}**（北京时间）")
    lines.append(f"- 累计收录：**{stats['merged']}** 个候选 → 测速 **{stats['tested']}** → 可用 **{len(channels)}** 路")
    lines.append(f"- App 订阅地址：`https://raw.githubusercontent.com/{GITHUB_USER}/{GITHUB_REPO}/main/direct_sources.m3u`\n")
    lines.append("| 上游 | 仓库 | 上游最近提交 | 数据时间 | 状态 | 抓取 |")
    lines.append("|---|---|---|---|---|---|")
    for e in entries:
        cnt = len(e["channels"])
        icon = "⏸" if e.get("paused") else ("⚠️" if e.get("demoted") else ("✅" if e["ok"] else "❌"))
        lines.append(
            f"| {e['name']} | [{e['repo']}](https://github.com/{e['repo']}) | {e.get('pushed_at','-')} | "
            f"{e.get('data_date') or '-'} | {icon} {e['status']} | {cnt} |"
        )
    lines.append("")
    by_cat = {}
    for ch in channels:
        by_cat[ch["_category"]] = by_cat.get(ch["_category"], 0) + 1
    lines.append("### 分类统计\n")
    lines.append("| 分类 | 可用频道 |")
    lines.append("|---|---|")
    for cat, name in CATEGORY_NAMES.items():
        lines.append(f"| {name} | {by_cat.get(cat, 0)} |")
    lines.append(f"| 其他 | {by_cat.get('other', 0)} |")
    if stats.get("stale"):
        lines.append("\n> ⚠️ 上游数据超期处理（7 天以上降级为兜底、只补别人没有的频道；90 天以上不再采集）："
                     + "、".join(stats["stale"]))
    with open(STATUS_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    log(f"  写入 STATUS.md")


states = {}


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                data = json.load(f)
            # 兼容历史结构：只取 sources 这一层，避免每跑一次往里套一层
            return data.get("sources", {}) if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def save_state(entries):
    raw_state = load_state()
    # 只保留真正的上游记录，丢掉历史嵌套残留（updated_at / sources 这类键）
    state = {k: v for k, v in raw_state.items()
             if isinstance(v, dict) and "checked_at" in v and "sha256" in v}
    changed = []
    for e in entries:
        old = state.get(e["id"], {})
        if e.get("paused"):
            # 暂停采集的上游保留旧记录（尤其是 data_date），否则下次就判断不出它停更了
            if old:
                state[e["id"]] = dict(old, status=e["status"], checked_at=e["checked_at"])
            continue
        same = old.get("sha256") == e["sha256"] and e["sha256"]
        rec = {
            "name": e["name"], "repo": e["repo"], "status": e["status"],
            "channels": len(e["channels"]), "sha256": e["sha256"],
            "data_date": e.get("data_date", ""), "pushed_at": e.get("pushed_at", ""),
            "checked_at": e["checked_at"],
            "last_changed": old.get("last_changed", e["checked_at"]) if same else e["checked_at"],
        }
        state[e["id"]] = rec
        if not same and e["sha256"]:
            changed.append(e["name"])
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"updated_at": now_cst().strftime("%Y-%m-%d %H:%M"), "sources": state},
                  f, ensure_ascii=False, indent=2)
    return changed


# ============================ 上游新鲜度 ============================
def upstream_age_days(src, state):
    """用上一次记录里的「数据自身时间」判断上游有多旧；没有时间信息就不判断。"""
    rec = state.get(src["id"]) or {}
    d = (rec.get("data_date") or "")[:10]
    if not d:
        return None
    try:
        return (now_cst().date() - datetime.strptime(d, "%Y-%m-%d").date()).days
    except ValueError:
        return None


def enrich_pushed_at(entries):
    """补充每个上游仓库的最近提交时间（有 token 时更稳）"""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "seetv-aggregator"}
    if GITHUB_TOKEN:
        headers["Authorization"] = f"token {GITHUB_TOKEN}"
    for e in entries:
        if not e.get("repo"):
            continue
        try:
            r = requests.get(f"{GITHUB_API}/repos/{e['repo']}", headers=headers, timeout=15)
            if r.status_code == 200:
                d = r.json()
                e["pushed_at"] = (d.get("pushed_at") or "")[:10]
        except Exception:  # noqa: BLE001
            pass


# ============================ 推送 ============================
def push_api(files, message):
    def sha_of(path):
        r = requests.get(f"{GITHUB_API}/repos/{GITHUB_USER}/{GITHUB_REPO}/contents/{path}",
                         headers={"Authorization": f"token {GITHUB_TOKEN}"}, timeout=15)
        return r.json().get("sha") if r.status_code == 200 else None

    ok = 0
    for path in files:
        name = os.path.basename(path)
        with open(path, "rb") as f:
            content = base64.b64encode(f.read()).decode()
        payload = {"message": message, "content": content}
        sha = sha_of(name)
        if sha:
            payload["sha"] = sha
        r = requests.put(f"{GITHUB_API}/repos/{GITHUB_USER}/{GITHUB_REPO}/contents/{name}",
                         headers={"Authorization": f"token {GITHUB_TOKEN}"},
                         data=json.dumps(payload), timeout=30)
        if r.status_code in (200, 201):
            ok += 1
            log(f"    ✓ 上传 {name}")
        else:
            log(f"    ✗ 上传 {name}: {r.status_code} {r.text[:150]}")
    return ok


def push_git(message):
    cmds = [
        ["git", "config", "user.name", "github-actions[bot]"],
        ["git", "config", "user.email", "github-actions[bot]@users.noreply.github.com"],
        ["git", "add", "-A"],
        ["git", "commit", "-m", message],
        ["git", "push"],
    ]
    for cmd in cmds:
        p = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True)
        if cmd[1] == "commit" and p.returncode != 0 and "nothing to commit" in (p.stdout + p.stderr):
            log("    没有变化，跳过提交")
            return 0
        if p.returncode != 0 and cmd[1] == "push":
            log(f"    push 失败: {(p.stderr or p.stdout)[:300]}")
            return 0
    return 1


# ============================ 主流程 ============================
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--push", choices=["none", "api", "git"], default="none")
    ap.add_argument("--no-test", action="store_true", help="跳过测速（调试用）")
    ap.add_argument("--include-paused", action="store_true", help="强制采集已判定停更的上游")
    args = ap.parse_args()

    t0 = time.time()
    log("=" * 64)
    log("  SeeTV 直播源聚合 / 上游监控")
    log("=" * 64)

    log("\n[1/6] 抓取上游...")
    entries = []
    prev_state = load_state()
    active_sources = []
    for s in SOURCES:
        age = upstream_age_days(s, prev_state)
        if age is not None and age >= PAUSE_DAYS and not args.include_paused:
            entries.append({
                "id": s["id"], "name": s["name"], "repo": s.get("repo", ""),
                "mode": s["mode"], "note": s.get("note", ""),
                "ok": False, "status": f"已暂停采集（上游数据停更 {age} 天）",
                "channels": [], "lists_used": 0, "bytes": 0, "sha256": "",
                "data_date": "", "checked_at": now_cst().strftime("%Y-%m-%d %H:%M"),
                "elapsed": 0, "paused": True,
            })
            log(f"  {s['name']}: 跳过，数据已停更 {age} 天")
            continue
        if age is not None and age > STALE_DAYS:
            s = dict(s)
            s["_demote_age"] = age
            s["priority"] = 9          # 排到最后，只补别人没有的频道
            log(f"  {s['name']}: 数据 {age} 天未更新，降级为兜底源")
        active_sources.append(s)

    with ThreadPoolExecutor(max_workers=DOWNLOAD_WORKERS) as ex:
        futures = {ex.submit(fetch_source, s): s for s in active_sources}
        for fut in as_completed(futures):
            e = fut.result()
            d_age = futures[fut].get("_demote_age")
            if d_age:
                e["status"] = f"{e['status']}（数据 {d_age} 天未更新，降级为兜底）"
                e["demoted"] = d_age
            log(f"  {e['name']}: {e['status']} / {len(e['channels'])} 个频道 ({e['elapsed']}s)")
            entries.append(e)
    entries.sort(key=lambda e: [s["id"] for s in SOURCES].index(e["id"]))
    enrich_pushed_at(entries)

    total_raw = sum(len(e["channels"]) for e in entries)
    log(f"\n  原始频道合计: {total_raw}")

    log("\n[2/6] 去重 / 聚类...")
    merged, candidates, by_name = build_pool(entries)
    log(f"  去重后 {len(merged)} 个，频道名 {len(by_name)} 个，送测池 {len(candidates)} 个")

    log("\n[3/6] 可用性测速...")
    alive = test_all(candidates, no_test=args.no_test)
    log(f"  可用 {len(alive)} 个")

    log("\n[4/6] 每频道择优保留...")
    channels = finalize(alive)
    add_custom_channels(channels)
    log(f"  最终 {len(channels)} 路")

    log("\n[5/6] 生成文件...")
    stale = []
    for e in entries:
        d = (e.get("data_date") or "")[:10]
        if e.get("paused"):
            stale.append(f"{e['name']}（已暂停采集）")
            continue
        if not d:
            continue
        try:
            age = (now_cst().date() - datetime.strptime(d, "%Y-%m-%d").date()).days
            if age > STALE_DAYS:
                stale.append(f"{e['name']}（数据 {age} 天未更新，已降级）")
        except ValueError:
            pass
    stats = {"merged": len(merged), "tested": min(len(candidates), MAX_TEST), "stale": stale}
    files = write_outputs(channels, entries, stats)
    # 同步一份到仓库根目录（App 订阅的是根目录下的 direct_sources.m3u）
    for f in files + [STATUS_FILE]:
        dst = os.path.join(BASE_DIR, os.path.basename(f))
        if os.path.abspath(dst) != os.path.abspath(f):
            shutil.copy2(f, dst)
    changed = save_state(entries)
    if changed:
        log(f"  上游有变化: {', '.join(changed)}")

    # 同步 App 内置兜底源（仅在真实测速后，避免把未验证的源写进 APK）
    app_asset = os.path.join(os.path.dirname(BASE_DIR), "app", "src", "main", "assets", "direct_sources.m3u")
    if not args.no_test and os.path.isdir(os.path.dirname(app_asset)):
        shutil.copy2(os.path.join(OUTPUT_DIR, "direct_sources.m3u"), app_asset)
        log("  已同步 App 内置兜底源")

    log("\n[6/6] 发布...")
    stamp = now_cst().strftime("%Y-%m-%d %H:%M")
    msg = f"自动更新直播源 {stamp}" + (f"（上游变化: {', '.join(changed)}）" if changed else "")
    payload = files + [STATE_FILE, STATUS_FILE]
    if args.push == "none":
        log("  跳过推送（--push none）。本地文件在 output/ 下")
    elif args.no_test:
        log("  ✗ --no-test 模式不发布（结果未经测速）")
    elif args.push == "api":
        if not GITHUB_TOKEN:
            log("  ✗ 缺少 GITHUB_TOKEN")
        else:
            push_api(payload, msg)
    else:
        push_git(msg)

    log("\n" + "=" * 64)
    log(f"  完成，用时 {time.time() - t0:.0f}s")
    log(f"  订阅地址 https://raw.githubusercontent.com/{GITHUB_USER}/{GITHUB_REPO}/main/direct_sources.m3u")
    log("=" * 64)


if __name__ == "__main__":
    main()