#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""湖南电信 IPTV（中兴规则）→ 常德可播 M3U 自动生成（v3）。

相对 v2 的修正：
  1. 官方源数据优先：每条源按「组播地址 / 单播 importId」查湖南官方抓取结果，
     名称、分组、清晰度一律以官方为准；官方查不到才回退仓库名称规则。
     （v2 只用仓库名称标注，导致 18 条尾标与实际源清晰度不符、2 条分组错误）
  2. 清晰度映射按实测校准：官方 UHD=3840x2160→4K，HD=1920x1080→FHD，SD=720x576→SD
     （已用 ffprobe 抽样实测 12 条源确认）
  3. 台标改用 https://gcore.jsdelivr.net/gh/taksssss/tv/icon/{key}.png，
     key 取自仓库 tools/verify/台标keys.json（3267 个可用 key），逐级匹配，不存在则不输出。

输入（本目录下的仓库原始文件）：
  ku9-组播加回看.m3u / 组播转单播.txt / 中兴单播源.txt / php-list.txt

数据（tools/verify/）：
  组播实测_常德.txt   "<ip:port> <code>:<bytes>"   实机收流结果
  单播实测_常德.txt   "<importId> <code>"          实机可达结果
  官方源数据.json     addr/id → {name, disp, group, q}
  官方分组映射.json   importId/名称 → 分组
  台标keys.json       台标库可用 key 清单

输出：常德可播.m3u、tools/verify/生成报告.md
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sys

# ---------------------------------------------------------------- 常量

UNICAST_HOST = "124.232.231.172:8089"
UNICAST_LIVE_QUERY = "zte_offset=30&ispcode=2"
CATCHUP_QUERY = ("starttime=${(b)yyyyMMdd|UTC}T${(b)HHmmss|UTC}"
                 "&endtime=${(e)yyyyMMdd|UTC}T${(e)HHmmss|UTC}")
CATCHUP_DAYS = 7
DEFAULT_FCC = "124.232.149.47:15970"
LOGO_TPL = "https://gcore.jsdelivr.net/gh/taksssss/tv/icon/{key}.png"

# 名称标注 → 档位（用户规则）
TAG_TO_RES = {"[3840*2160]": "4K", "[1920*1080]": "FHD",
              "[1047*576]": "HD", "[768*576]": "SD"}
# 官方 quality → 档位（ffprobe 实测校准）
QUALITY_TO_RES = {"UHD": "4K", "HD": "FHD", "SD": "SD"}
RES_RANK = {"4K": 4, "FHD": 3, "HD": 2, "SD": 1}
KIND_LABEL = {"mc": "组播", "uni": "单播"}

RES_TAG_RE = re.compile(r"\[\s*\d+\s*[*xX×]\s*\d+\s*\]")
# 英文档位需前后非字母数字（避免破坏 CCTV4K 这类频道标识）；中文分辨率词无条件删除
RES_TOKEN_RE = re.compile(
    r"(?<![0-9A-Za-z])(4K|8K|2160P|1080P|720P|576P|FHD|UHD|HD|SD)(?![0-9A-Za-z])"
    r"|(超高清|高清|标清)", re.I)
CANDIDATE_TAIL_RE = re.compile(r"\$(组播|单播)([0-9A-Za-z]*)$")

OFFICIAL_GROUPS = ["央视", "卫视", "地方台", "付费频道", "少儿频道",
                   "教育频道", "央视网台", "体育频道", "4K频道"]
CCTV_GROUPS = {"央视", "央视频道"}
CCTV_NAME_FIX = {"CCTV1": "CCTV-1综合"}


# ---------------------------------------------------------------- 名称 / 尾标

def detect_resolution(name: str) -> str | None:
    """从仓库原始频道名识别分辨率；无法唯一确定返回 None。"""
    body = CANDIDATE_TAIL_RE.sub("", name)
    found = set()
    for tag, res in TAG_TO_RES.items():
        if tag in body:
            found.add(res)
    for mark in re.findall(r"(?<![0-9A-Za-z])(4K|FHD|HD|SD)(?![0-9A-Za-z])", body, re.I):
        found.add(mark.upper())
    if len(found) == 1:
        return found.pop()
    return None


def clean_name(name: str) -> str:
    """删除分辨率信息，仅保留频道本身名称。"""
    s = RES_TAG_RE.sub("", name)
    s = RES_TOKEN_RE.sub("", s)
    s = re.sub(r"[\s\-·]+$", "", s).strip()
    s = re.sub(r"^[\s\-·]+", "", s)
    return re.sub(r"\s{2,}", " ", s).strip()


def complete_cctv_name(name: str, group: str) -> str:
    """央视组内，独立完整的 "CCTV1" → "CCTV-1综合"；更长/其他名称不动。"""
    if group not in CCTV_GROUPS:
        return name
    m = CANDIDATE_TAIL_RE.search(name)
    body = name[: m.start()] if m else name
    tail = name[m.start():] if m else ""
    fixed = CCTV_NAME_FIX.get(body)
    if not fixed or fixed == body:
        return name
    return fixed + tail


def apply_tail(url: str, kind: str, res: str | None) -> str:
    """尾标紧跟地址末尾；res 为 None 时保持原样。"""
    if not res:
        return url
    target = f"${KIND_LABEL[kind]}{res}"
    m = CANDIDATE_TAIL_RE.search(url)
    if not m:
        return url + target
    if m.group(0) == target:
        return url
    return url[: m.start()] + target


def canon(name: str) -> str:
    """配对/分组键：剥离 [w*h] 与 1080P/720P/高清 等，但保留 4K/8K 频道区分。"""
    s = RES_TAG_RE.sub("", name)
    s = re.sub(r"(?<![0-9A-Za-z])(2160P|1080P|720P|576P|超高清|高清|标清|FHD|UHD|HD|SD)(?![0-9A-Za-z])",
               "", s, flags=re.I)
    s = re.sub(r"[\s\-·]+$", "", s).strip()
    s = re.sub(r"^[\s\-·]+", "", s)
    s = s.replace(" ", "").replace("（", "(").replace("）", ")")
    m = re.match(r"^(CCTV|CETV|CGTN)-?(\d{1,2})(\+)?(.*)$", s, re.I)
    if m:
        pre, num, plus, rest = (m.group(1).upper(), m.group(2), m.group(3) or "",
                                m.group(4) or "")
        marks = ""
        if "8K" in rest.upper():
            marks += "8K"
        elif "4K" in rest.upper():
            marks += "4K"
        if "欧洲" in rest:
            marks += "EU"
        if "美洲" in rest:
            marks += "AM"
        return f"{pre}{num}{plus}" + (f"_{marks}" if marks else "")
    return s.upper()


# ---------------------------------------------------------------- 台标 key

class LogoKeys:
    def __init__(self, path):
        self.keys = set()
        if path and os.path.exists(path):
            self.keys = set(json.load(open(path, encoding="utf-8")))

    PROVINCE = ("北京|天津|上海|重庆|河北|山西|辽宁|吉林|黑龙江|江苏|浙江|安徽|福建|江西|山东|"
                "河南|湖北|湖南|广东|海南|四川|贵州|云南|陕西|甘肃|青海|台湾|内蒙古|广西|西藏|"
                "宁夏|新疆|香港|澳门")

    def resolve(self, *candidates):
        """按候选顺序返回第一个存在于台标库的 key（只用库内真实存在的 key，避免 404）。"""
        tried = []

        def probe(v):
            if v and v not in tried:
                tried.append(v)
                if v in self.keys:
                    return v
            return None

        for c in candidates:
            if not c:
                continue
            for v in (c, c.replace(" ", ""), c.replace("-", ""),
                      c.replace(" ", "").replace("-", "")):
                hit = probe(v)
                if hit:
                    return hit
            hit = probe(canon(c))          # CCTV 家族归一到台号
            if hit:
                return hit
            m = re.match(rf"^(?:{self.PROVINCE})(.+卫视)$", c)   # 四川康巴卫视 → 康巴卫视
            if m:
                hit = probe(m.group(1))
                if hit:
                    return hit
        return None

    def url(self, key):
        return LOGO_TPL.format(key=key) if key else ""


# ---------------------------------------------------------------- 解析

def parse_txt(path):
    groups = collections.OrderedDict()
    cur = None
    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            m = re.match(r"^(.*?),#genre#", line)
            if m:
                cur = m.group(1).strip()
                groups.setdefault(cur, [])
                continue
            if "," not in line:
                continue
            name, url = line.split(",", 1)
            groups.setdefault(cur or "未分组", []).append((name.strip(), url.strip()))
    return groups


def parse_m3u(path):
    out, cur = [], None
    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#EXTINF"):
                cur = [line, []]
                out.append(cur)
            elif cur is not None and not line.startswith("#"):
                cur[1].append(line)
    return out


def attr(extinf, key):
    m = re.search(key + r'="([^"]*)"', extinf)
    return m.group(1) if m else ""


def parse_verify(path):
    res = {}
    if not path or not os.path.exists(path):
        return res
    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            parts = raw.replace("\r", " ").split()
            if len(parts) < 2:
                continue
            key, val = parts[0], parts[1]
            if ":" in val:
                code, _, size = val.partition(":")
                res[key] = code == "200" and int(size or 0) > 0
            else:
                res[key] = val in ("200", "302")
    return res


def load_json(path, default):
    if path and os.path.exists(path):
        return json.load(open(path, encoding="utf-8"))
    return default


# ---------------------------------------------------------------- 地址改写

MC_RE = re.compile(r"/rtp/([\d.]+:\d+)")
FCC_RE = re.compile(r"[?&]fcc=([\d.]+:\d+)")
ID_RE = re.compile(r"(?:/000000002000/|id=)(\d+)")
HUAWEI_RE = re.compile(r"^(?:rtsp|http)://61\.150\.16[12]\.")


def to_multicast_url(url):
    m = MC_RE.search(url)
    if not m:
        return None
    fcc = FCC_RE.search(url)
    return f"rtp://{m.group(1)}?fcc={fcc.group(1) if fcc else DEFAULT_FCC}"


def to_unicast_url(url):
    if HUAWEI_RE.match(url):
        return None
    m = ID_RE.search(url)
    if not m:
        return None
    return f"http://{UNICAST_HOST}/000000002000/{m.group(1)}/index.m3u8?{UNICAST_LIVE_QUERY}"


def catchup_url(tid):
    return f"http://{UNICAST_HOST}/000000002000/{tid}/index.m3u8?{CATCHUP_QUERY}"


# ---------------------------------------------------------------- 官方数据

class Official:
    def __init__(self, src_path, grp_path):
        src = load_json(src_path, {})
        self.addr = src.get("addr", {})
        self.id = src.get("id", {})
        grp = load_json(grp_path, {})
        self.id2g = grp.get("id2g", {})
        self.canon2g = grp.get("canon2g", {})

    def by_source(self, addr=None, tid=None):
        if addr and addr in self.addr:
            return self.addr[addr]
        if tid and tid in self.id:
            return self.id[tid]
        return None

    def group_of(self, raw_name, tid=None):
        if tid and tid in self.id2g:
            return self.id2g[tid]
        for key in (canon(raw_name), canon(clean_name(raw_name))):
            if key in self.canon2g:
                return self.canon2g[key]
        return None

    @staticmethod
    def fallback_group(raw_name):
        n = raw_name
        if re.search(r"(?<![0-9A-Za-z])(4K|8K|超高清)(?![0-9A-Za-z])", n, re.I):
            return "4K频道"
        if re.match(r"^(CCTV|CGTN|CHC|央视)", n, re.I):
            return "央视"
        if re.match(r"^(CETV)", n, re.I) or "教育" in n:
            return "教育频道"
        if "卫视" in n or "凤凰" in n:
            return "卫视"
        if re.search(r"(少儿|卡通|动漫|宝贝)", n):
            return "少儿频道"
        if re.search(r"(体育|足球|网球|台球|乒羽|武术)", n):
            return "体育频道"
        if re.search(r"(湖南|长沙|株洲|湘潭|衡阳|邵阳|岳阳|常德|张家界|益阳|郴州|永州|怀化|娄底|湘西|"
                     r"宁乡|浏阳|临澧|冷水江|安乡|新化|桂东|桃源|武冈|洞口|津市|湘乡|溆浦|茶陵|蓝山|道县)",
                     n):
            return "地方台"
        return "付费频道"


# ---------------------------------------------------------------- 主流程

def build(base, verify_dir, use_verify=True):
    ku9 = parse_m3u(os.path.join(base, "ku9-组播加回看.m3u"))
    mc_txt = parse_txt(os.path.join(base, "组播转单播.txt"))
    uni_txt = parse_txt(os.path.join(base, "中兴单播源.txt"))
    php_txt = parse_txt(os.path.join(base, "php-list.txt"))

    mc_ok = parse_verify(os.path.join(verify_dir, "组播实测_常德.txt")) if use_verify else {}
    uni_ok = parse_verify(os.path.join(verify_dir, "单播实测_常德.txt")) if use_verify else {}
    off = Official(os.path.join(verify_dir, "官方源数据.json"),
                   os.path.join(verify_dir, "官方分组映射.json"))
    logos = LogoKeys(os.path.join(verify_dir, "台标keys.json"))

    blocks = collections.OrderedDict()
    order = []
    report = {"dropped_mc": [], "dropped_uni": [], "dropped_huawei": [],
              "official_hit": 0, "fallback": [], "no_tail": [], "no_logo": [],
              "unpaired_mc": [], "unpaired_uni": [], "groups_used": {}}

    def block_for(key, display=None):
        if key not in blocks:
            blocks[key] = {"key": key, "names": [], "ids": [],
                           "mc": collections.OrderedDict(), "uni": collections.OrderedDict()}
            order.append(key)
        b = blocks[key]
        if display and display not in b["names"]:
            b["names"].append(display)
        return b

    def add_mc(b, raw_name, url, origin):
        u = to_multicast_url(url)
        if not u:
            return
        addr = MC_RE.search(url).group(1)
        if mc_ok and not mc_ok.get(addr, False):
            report["dropped_mc"].append((b["key"], raw_name, addr, "实机无流"))
            return
        b["mc"].setdefault(u, {"name": raw_name, "origin": origin, "addr": addr})

    def add_uni(b, raw_name, url, origin):
        if HUAWEI_RE.match(url):
            report["dropped_huawei"].append((b["key"], raw_name, url.split("/")[2]))
            return
        u = to_unicast_url(url)
        if not u:
            return
        tid = ID_RE.search(url).group(1)
        if uni_ok and not uni_ok.get(tid, False):
            report["dropped_uni"].append((b["key"], raw_name, tid, "实机不可达"))
            return
        b["uni"].setdefault(tid, {"name": raw_name, "origin": origin})
        if tid not in b["ids"]:
            b["ids"].append(tid)

    for extinf, urls in ku9:
        name = extinf.rsplit(",", 1)[-1].strip()
        b = block_for(canon(name), name)
        for u in urls:
            add_mc(b, name, u, "ku9")
        cid = re.search(r"/000000002000/(\d+)/", attr(extinf, "catchup-source"))
        if cid:
            add_uni(b, name, f"http://{UNICAST_HOST}/000000002000/{cid.group(1)}/index.m3u8",
                    "ku9-catchup")

    for group, items in mc_txt.items():
        for name, url in items:
            add_mc(block_for(canon(name), name), name, url, "组播转单播.txt")

    for src, data in (("中兴单播源.txt", uni_txt), ("php-list.txt", php_txt)):
        for group, items in data.items():
            for name, url in items:
                add_uni(block_for(canon(name), name), name, url, src)

    lines = ["#EXTM3U"]
    stats = {"channels": 0, "entries": 0, "mc": 0, "uni": 0, "catchup": 0,
             "both": 0, "tailed": 0, "logo": 0}
    groups_used = collections.Counter()

    for key in order:
        b = blocks[key]
        if not b["mc"] and not b["uni"]:
            continue
        raw0 = b["names"][0] if b["names"] else key

        # 频道级分组（官方优先）
        base_group = None
        for tid in b["ids"]:
            base_group = off.group_of(raw0, tid)
            if base_group:
                break
        if not base_group:
            base_group = off.group_of(raw0, None)
        if not base_group or base_group not in OFFICIAL_GROUPS:
            base_group = Official.fallback_group(raw0)
            report["fallback"].append((clean_name(raw0), base_group))

        primary = None
        if b["uni"]:
            def rank(item):
                tid, meta = item
                o = off.by_source(tid=tid)
                res = QUALITY_TO_RES.get((o or {}).get("q", "")) or \
                    detect_resolution(meta["name"]) or ""
                return (RES_RANK.get(res, 0), tid)
            primary = max(b["uni"].items(), key=rank)[0]

        def emit(kind, url, raw_name, addr=None, tid=None):
            o = off.by_source(addr=addr, tid=tid)
            if o:
                report["official_hit"] += 1
                name_src = o.get("name") or raw_name
                group = o.get("group") or base_group
                res = QUALITY_TO_RES.get(o.get("q") or "")
            else:
                name_src = raw_name
                group = base_group
                res = detect_resolution(raw_name)
            if group not in OFFICIAL_GROUPS:
                group = base_group
            groups_used[group] += 1

            disp = complete_cctv_name(clean_name(name_src), group)
            head = f'#EXTINF:-1 tvg-id="{disp}" tvg-name="{disp}"'
            logo_key = logos.resolve(o.get("name") if o else None,
                                     o.get("disp") if o else None,
                                     name_src, clean_name(name_src), disp)
            if logo_key:
                head += f' tvg-logo="{logos.url(logo_key)}"'
                stats["logo"] += 1
            else:
                report["no_logo"].append((disp, name_src))
            head += f' group-title="{group}"'
            if primary:
                head += (f' catchup="default" catchup-source="{catchup_url(primary)}"'
                         f' catchup-days="{CATCHUP_DAYS}"')
            head += f",{disp}"
            lines.append(head)
            lines.append(apply_tail(url, kind, res))
            stats["entries"] += 1
            stats[kind] += 1
            if res:
                stats["tailed"] += 1
            else:
                report["no_tail"].append((disp, kind, raw_name))

        for url, meta in b["mc"].items():
            emit("mc", url, meta["name"], addr=meta["addr"])
        for tid, meta in b["uni"].items():
            emit("uni",
                 f"http://{UNICAST_HOST}/000000002000/{tid}/index.m3u8?{UNICAST_LIVE_QUERY}",
                 meta["name"], tid=tid)

        stats["channels"] += 1
        if primary:
            stats["catchup"] += 1
        if b["mc"] and b["uni"]:
            stats["both"] += 1
        elif b["mc"]:
            report["unpaired_mc"].append((clean_name(raw0), base_group))
        else:
            report["unpaired_uni"].append((clean_name(raw0), base_group))

    report["groups_used"] = dict(groups_used)
    return "\n".join(lines) + "\n", stats, report


def write_report(path, stats, report):
    L = ["# 常德可播 M3U 生成报告（v3）", "",
         f"- 频道 {stats['channels']}，条目 {stats['entries']}"
         f"（组播 {stats['mc']} / 单播 {stats['uni']}）",
         f"- 官方源数据命中 {report['official_hit']} 条；带尾标 {stats['tailed']}；"
         f"台标命中 {stats['logo']}，未命中 {len(report['no_logo'])}",
         f"- 回看频道 {stats['catchup']}，双源频道 {stats['both']}",
         f"- 分组使用：{report['groups_used']}",
         f"- 兜底归组 {len(report['fallback'])}", "",
         "## 丢弃（实机验证）", ""]
    for title, key in (("组播无流", "dropped_mc"), ("单播不可达", "dropped_uni"),
                       ("华为源（常德不可达）", "dropped_huawei")):
        items = report[key]
        L.append(f"### {title}（{len(items)}）")
        for it in items[:300]:
            L.append("- " + " | ".join(str(x) for x in it))
        L.append("")
    for title, key in (("兜底归组", "fallback"), ("台标未命中", "no_logo"),
                       ("未加尾标", "no_tail"), ("仅组播", "unpaired_mc"),
                       ("仅单播", "unpaired_uni")):
        L += [f"## {title}（{len(report[key])}）", ""]
        L += ["- " + " | ".join(str(x) for x in it) for it in report[key][:300]]
        L.append("")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(L) + "\n")


def selftest():
    cases = [
        ("重庆卫视[768*576]", "重庆卫视"),
        ("湖南卫视4K[3840*2160]", "湖南卫视"),
        ("CCTV16 4K[3840*2160]", "CCTV16"),
        ("某频道 1080P", "某频道"),
    ]
    tail = [
        ("CCTV1[1920*1080]", "uni", "http://h/a.m3u8", "http://h/a.m3u8$单播FHD"),
        ("重庆卫视[768*576]", "mc", "rtp://1.2.3.4:9000", "rtp://1.2.3.4:9000$组播SD"),
        ("湖南卫视4K", "mc", "rtp://1.2.3.4:9000$组播", "rtp://1.2.3.4:9000$组播4K"),
        ("CCTV13[768*576]", "uni", "http://h/a.m3u8$组播SD", "http://h/a.m3u8$单播SD"),
        ("某频道[1024*576]", "uni", "http://h/a.m3u8$ZTE", "http://h/a.m3u8$ZTE"),
    ]
    q = [("UHD", "4K"), ("HD", "FHD"), ("SD", "SD")]
    bad = 0
    for raw, want in cases:
        got = clean_name(raw)
        if got != want:
            bad += 1
            print(f"FAIL name {raw!r}: {got!r} != {want!r}")
    for raw, kind, url, want in tail:
        got = apply_tail(url, kind, detect_resolution(raw))
        if got != want:
            bad += 1
            print(f"FAIL tail {raw!r}: {got!r} != {want!r}")
    for k, want in q:
        got = QUALITY_TO_RES.get(k)
        if got != want:
            bad += 1
            print(f"FAIL quality {k}: {got!r} != {want!r}")
    total = len(cases) + len(tail) + len(q)
    print(f"selftest: {total - bad}/{total} passed")
    return bad == 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    ap.add_argument("--out", default=None)
    ap.add_argument("--no-verify", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()

    if args.selftest:
        sys.exit(0 if selftest() else 1)

    base = os.path.abspath(args.base)
    verify_dir = os.path.join(base, "tools", "verify")
    out = args.out or os.path.join(base, "常德可播.m3u")
    text, stats, report = build(base, verify_dir, use_verify=not args.no_verify)
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    write_report(os.path.join(verify_dir, "生成报告.md"), stats, report)
    print(f"写出 {out}")
    print(f"频道 {stats['channels']} / 条目 {stats['entries']}"
          f"（组播 {stats['mc']} 单播 {stats['uni']}）")
    print(f"官方命中 {report['official_hit']} / 带尾标 {stats['tailed']} / "
          f"台标 {stats['logo']}（未命中 {len(report['no_logo'])}）")
    print(f"分组: {report['groups_used']}")


if __name__ == "__main__":
    main()
