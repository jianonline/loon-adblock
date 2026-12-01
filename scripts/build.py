#!/usr/bin/env python3
"""合并多个上游的去广告规则，输出 Loon 可直接订阅的 .list。

设计要点
--------
* Loon 的规则行是两字段 `TYPE, VALUE`，策略由订阅处 `URL,POLICY` 决定 ——
  所以这里只产出一种策略的文件：广告域名（给 policy=REJECT）与白名单（给 policy=DIRECT）分开装。
* 上游可能给出的三种写法都能吃：
    1. `DOMAIN-SUFFIX, foo.com`          两字段（Loon .list / .lsr）
    2. `DOMAIN-SUFFIX, foo.com, REJECT`  三字段（QuanX / Shadowrocket 风格，第三段是策略）
    3. `foo.com`                         纯域名（hosts 风格）
* 去重分两步：精确去重 → 后缀吸收（有 `a.com` 的规则就不再需要 `b.a.com`）。
* 有下限与跌幅校验，上游挂掉返回空/半截文件时任务直接失败，避免把设备指向废清单。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

TYPES = {
    "DOMAIN": 0,
    "DOMAIN-SUFFIX": 1,
    "DOMAIN-KEYWORD": 2,
    "USER-AGENT": 3,
    "URL-REGEX": 4,
    "IP-CIDR": 5,
    "IP-CIDR6": 6,
    "IP-ASN": 7,
    "GEOIP": 8,
}
POLICIES = {"REJECT", "REJECT-DROP", "REJECT-TINYGIF", "DIRECT", "PROXY", "PASS"}
DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)+[a-z0-9][a-z0-9-]{0,61}[a-z0-9]$"
)
SKIP_PREFIX = ("#", "//", ";", "!", "[", "$", "@")


# --------------------------------------------------------------------------- 抓取
def fetch(url: str, ua: str, timeout: int = 60, retries: int = 3) -> str:
    last = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": ua,
                "Accept": "*/*",
                "Accept-Encoding": "gzip, deflate",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                enc = (resp.headers.get("Content-Encoding") or "").lower()
                if enc == "gzip":
                    import gzip

                    raw = gzip.decompress(raw)
                elif enc == "deflate":
                    import zlib

                    raw = zlib.decompress(raw)
                return raw.decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001 - 网络层什么错都可能有
            last = exc
            time.sleep(1.5 * attempt)
    raise RuntimeError(f"fetch failed: {url} ({last})")


# --------------------------------------------------------------------------- 解析
def normalize_value(rtype: str, value: str) -> str | None:
    value = value.strip().strip('"').strip("'")
    if not value:
        return None
    if rtype in ("DOMAIN", "DOMAIN-SUFFIX"):
        value = value.lower().lstrip("*").lstrip(".")
        if value.startswith("+."):
            value = value[2:]
        value = value.rstrip(".")
        if not DOMAIN_RE.match(value):
            return None
    elif rtype == "DOMAIN-KEYWORD":
        value = value.lower()
        if not value or "/" in value:
            return None
    return value


def parse_line(line: str, default_policy: str):
    """返回 (type, value, policy, extra) 或 None。"""
    line = line.strip()
    if not line or line.startswith(SKIP_PREFIX):
        return None
    # 逻辑规则 (AND/OR/NOT) 不参与合并
    if line.upper().startswith(("AND,", "OR,", "NOT,")):
        return None

    parts = [p.strip() for p in line.split(",")]
    head = parts[0].upper()

    # 形式 1/2：TYPE, VALUE[, POLICY|OPTION]
    if head in TYPES and len(parts) >= 2:
        policy = default_policy
        extra = ""
        for token in parts[2:]:
            upper = token.upper()
            if upper in POLICIES:
                policy = upper
            elif token:
                extra = token
        value = normalize_value(head, parts[1])
        if value is None:
            return None
        return head, value, policy, extra

    # 形式 3：裸域名（hosts / 纯域名表）
    if len(parts) == 1:
        value = normalize_value("DOMAIN-SUFFIX", parts[0])
        if value is None:
            return None
        return "DOMAIN-SUFFIX", value, default_policy, ""

    return None


HOSTS_LINE = re.compile(r"^(?:0\.0\.0\.0|127\.0\.0\.1|::1?)\s+(\S+)$")
ADGUARD_LINE = re.compile(r"^\|\|([A-Za-z0-9.\-_]+)\^?(?:\$[a-z0-9,\-]+)?$")


def convert_line(line: str, fmt: str) -> str:
    """把 hosts / AdGuard(ABP) 写法转成 Loon 的 `TYPE, VALUE`。"""
    if fmt == "hosts":
        body = line.split("#")[0].strip()
        m = HOSTS_LINE.match(body)
        return f"DOMAIN-SUFFIX,{m.group(1)}" if m else ""
    if fmt == "adguard":
        body = line.strip()
        if not body or body[0] in "!#[":
            return ""
        m = ADGUARD_LINE.match(body)
        return f"DOMAIN-SUFFIX,{m.group(1)}" if m else ""
    return line


def rule_lines(text: str, fmt: str) -> list[str]:
    """取出一份文件里真正的规则行（插件只取 [Rule] 段）。"""
    if fmt != "plugin":
        return text.splitlines()

    lines, in_rule = [], False
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_rule = stripped.lower() == "[rule]"
            continue
        if in_rule:
            lines.append(raw)
    return lines


def collect_source(src: dict, cfg: dict) -> dict:
    stats = {
        "id": src["id"],
        "name": src.get("name", src["id"]),
        "tier": src.get("tier", "bulk"),
        "url": src["url"],
        "ok": False,
        "lines": 0,
        "kept": 0,
        "error": "",
        "rules": [],
    }
    if not src.get("enabled", True):
        stats["error"] = "disabled"
        return stats

    ua = cfg.get("ua", "Loon/3.5.1")
    default_policy = cfg.get("default_policy", "REJECT")
    urls = [src["url"], *src.get("fallback_urls", [])]
    last_err = ""
    for url in urls:
        try:
            text = fetch(url, ua)
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
            continue
        if len(text) < 200:
            last_err = f"suspiciously small payload ({len(text)} bytes) from {url}"
            continue
        raw_lines = rule_lines(text, src.get("format", "list"))
        fmt = src.get("format", "list")
        kept = []
        for line in raw_lines:
            parsed = parse_line(convert_line(line, fmt), default_policy)
            if parsed:
                kept.append(parsed)
        if not kept:
            last_err = f"no parsable rules in {url}"
            continue
        stats.update(ok=True, url=url, lines=len(raw_lines), kept=len(kept), rules=kept)
        return stats

    stats["error"] = last_err or "fetch failed"
    return stats


# --------------------------------------------------------------------------- 合并
def merge(rules: list[tuple[str, str, str, str]]) -> tuple[dict, dict]:
    """精确去重 + 白名单剔除。返回 (blocks, whitelist)，键为 (type, value)。"""
    blocks: dict[tuple[str, str], str] = {}
    whites: dict[tuple[str, str], str] = {}

    for rtype, value, policy, extra in rules:
        key = (rtype, value)
        if policy == "DIRECT":
            whites.setdefault(key, extra)
        elif policy in ("REJECT", "REJECT-DROP", "REJECT-TINYGIF"):
            blocks.setdefault(key, extra)
        # 其它策略（代理名等）与去广告无关，忽略

    # 白名单优先级最高：同名规则从拦截集合里踢掉，白名单的后缀连子域一起放行
    for (rtype, value) in list(whites):
        blocks.pop((rtype, value), None)
    white_suffixes = {v for (t, v) in whites if t == "DOMAIN-SUFFIX"}
    white_domains = {v for (t, v) in whites if t == "DOMAIN"}

    for key in list(blocks):
        rtype, value = key
        if rtype in ("DOMAIN", "DOMAIN-SUFFIX"):
            if value in white_suffixes or value in white_domains:
                del blocks[key]
                continue
            if any(value.endswith("." + s) for s in white_suffixes):
                del blocks[key]

    return blocks, whites


def absorb(blocks: dict) -> tuple[dict, int]:
    """后缀吸收：已有 a.com 的规则，b.a.com / DOMAIN b.a.com 都是冗余。"""
    suffixes = {v for (t, v) in blocks if t == "DOMAIN-SUFFIX"}
    removed = 0
    out = {}
    for (rtype, value), extra in blocks.items():
        if rtype in ("DOMAIN", "DOMAIN-SUFFIX"):
            parent = value
            redundant = False
            while "." in parent:
                parent = parent.split(".", 1)[1]
                if parent in suffixes:
                    redundant = True
                    break
            if redundant:
                removed += 1
                continue
        out[(rtype, value)] = extra
    return out, removed


def render(blocks: dict, title: str, built_at: str, note: str) -> str:
    head = [
        f"# {title}",
        f"# {note}",
        f"# built: {built_at} | rules: {len(blocks)} | by github-actions",
    ]
    body = []
    for (rtype, value), extra in sorted(
        blocks.items(), key=lambda kv: (TYPES.get(kv[0][0], 99), kv[0][1])
    ):
        body.append(f"{rtype},{value},{extra}" if extra else f"{rtype},{value}")
    return "\n".join(head + body) + "\n"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


# --------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", default="sources.json")
    ap.add_argument("--out", default="dist")
    ap.add_argument("--no-shrink-check", action="store_true")
    args = ap.parse_args()

    with open(args.sources, encoding="utf-8") as fh:
        cfg = json.load(fh)

    sources = [s for s in cfg["sources"]]
    workers = min(8, max(1, len(sources)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda s: collect_source(s, cfg), sources))

    failed = [r for r in results if not r["ok"] and r["error"] != "disabled"]
    for r in results:
        state = "ok" if r["ok"] else f"SKIP ({r['error']})"
        print(f"[{r['id']}] {state} lines={r['lines']} kept={r['kept']}")

    # 允许个别源挂掉，但核心源全灭就没有意义了
    if len(failed) >= len([r for r in results if r["error"] != "disabled"]):
        print("FATAL: 所有源都抓取失败", file=sys.stderr)
        return 2

    def rules_of(tier: str | None):
        out = []
        for r in results:
            if not r["ok"]:
                continue
            if tier and r["tier"] != tier:
                continue
            out.extend(r["rules"])
        return out

    full_rules = rules_of(None)
    core_rules = rules_of("core")

    merged_full, whites_full = merge(full_rules)
    full_blocks, full_absorbed = absorb(merged_full)

    merged_lite, whites_lite = merge(core_rules)
    lite_blocks, lite_absorbed = absorb(merged_lite)

    # 白名单以全量源里的为准（core 也该带上），合并两边的 DIRECT 规则
    whites = dict(whites_full)
    whites.update(whites_lite)

    built_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    threshold = cfg.get("thresholds", {})
    os.makedirs(args.out, exist_ok=True)

    files = {}
    for key, blocks, title, note in (
        (
            "full",
            full_blocks,
            "Saya AdBlock (full)",
            "全量合并版 · 逐日构建 · 来源与许可证见仓库 README",
        ),
        (
            "lite",
            lite_blocks,
            "Saya AdBlock (lite)",
            "轻量核心版 · 只含社区精选 App/小程序广告域名",
        ),
        (
            "whitelist",
            whites,
            "Saya AdBlock (whitelist)",
            "上游标记为 DIRECT 的放行域名 · 订阅时用 policy=DIRECT",
        ),
    ):
        text = render(blocks, title, built_at, note)
        path = os.path.join(args.out, f"adblock-{key}.list")
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        files[key] = {"count": len(blocks), "bytes": len(text), "sha256": sha(text)}

    # 下限校验
    if files["full"]["count"] < threshold.get("full_min", 0):
        print(
            f"FATAL: full 只有 {files['full']['count']} 条，低于下限 {threshold['full_min']}",
            file=sys.stderr,
        )
        return 2
    if files["lite"]["count"] < threshold.get("lite_min", 0):
        print(
            f"FATAL: lite 只有 {files['lite']['count']} 条，低于下限 {threshold['lite_min']}",
            file=sys.stderr,
        )
        return 2

    # 跌幅校验：和上一次构建比，规则数掉太多通常意味着上游改结构或半截响应
    meta_path = os.path.join(args.out, "meta.json")
    prev = None
    if os.path.exists(meta_path):
        try:
            with open(meta_path, encoding="utf-8") as fh:
                prev = json.load(fh)
        except Exception:  # noqa: BLE001
            prev = None
    ratio = float(threshold.get("shrink_ratio", 0.8))
    if prev and not args.no_shrink_check:
        prev_full = prev.get("files", {}).get("full", {}).get("count", 0)
        if prev_full and files["full"]["count"] < prev_full * ratio:
            print(
                f"FATAL: full 从 {prev_full} 掉到 {files['full']['count']} "
                f"(<{ratio:.0%})，疑似上游异常",
                file=sys.stderr,
            )
            return 2

    meta = {
        "built_at": built_at,
        "files": files,
        "stats": {
            "raw_rules": len(full_rules) + len(core_rules),
            "full": {
                "after_dedup": len(merged_full),
                "suffix_absorbed": full_absorbed,
            },
            "lite": {
                "after_dedup": len(merged_lite),
                "suffix_absorbed": lite_absorbed,
            },
            "whitelist": len(whites),
        },
        "sources": [
            {
                "id": r["id"],
                "name": r["name"],
                "tier": r["tier"],
                "url": r["url"],
                "ok": r["ok"],
                "lines": r["lines"],
                "kept": r["kept"],
                "error": r["error"],
            }
            for r in results
        ],
    }
    with open(meta_path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    print(
        f"built: full={files['full']['count']} lite={files['lite']['count']} "
        f"whitelist={files['whitelist']['count']} → {args.out}/"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
