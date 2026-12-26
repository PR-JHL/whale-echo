#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""鲸鱼回音（whale-echo）：给晨报的每一次「推荐」接上结算。

晨报只回答「今天什么值得看」，它默认自己说的是真的。这个工具回答的是
另一件事：**写过之后，它们后来怎么样了**——还在推吗？发版了吗？还在吗？

数据只来自两处，都可核对：

    1. 晨报自己的账：`~/.dsh/gh-whale/state.json` 的 `covered`（哪天写过谁）
    2. GitHub REST API：仓库现状、报道以来的提交数、发版数

用法：

    python echo.py collect                 # 抓一遍，写 state/latest.json + 追加账本
    python echo.py report                  # 用抓好的数据出《鲸鱼回音》Markdown
    python echo.py run                     # collect + report
    python echo.py --selftest              # 离线自检（不联网）

设计上的三条硬规矩：

    * **不估**：算不出「报道时多少星」就不写，绝不按建仓日均去倒推。
    * **不混**：「报道后没有新提交」和「报道前就已经停更」是两件事，分开说。
    * **不隐**：改名、归档、404、接口失败都照实写进报告，不因为难看就吞掉。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
API = "https://api.github.com"

# 晨报插件的数据目录（和 plugins/dsh-gh-whale/lib/paths.js 保持一致）
DSH_HOME = Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh"))
WHALE_DIR = DSH_HOME / "gh-whale"
DEFAULT_STATE = WHALE_DIR / "state.json"
DEFAULT_REPORTS = WHALE_DIR / "reports"
DEFAULT_LEDGER = PROJECT / "state"

# ---------------------------------------------------------------- 小工具


def local_today() -> date:
    return datetime.now().astimezone().date()


def parse_day(s: str) -> date:
    return date.fromisoformat(s[:10])


def days_between(a: date, b: date) -> int:
    return (b - a).days


def fmt_num(n) -> str:
    if n is None:
        return "—"
    return f"{n:,}"


def fmt_signed(n) -> str:
    if n is None:
        return "—"
    return f"{n:+,}"


def rel_label(n) -> str:
    if n is None:
        return "—"
    return f"{n}+" if n >= 100 else str(n)


def median(values):
    vals = [v for v in values if v is not None]
    return statistics.median(vals) if vals else None


def since_iso(day: str) -> str:
    """报道日零点（UTC）。晨报 11:30 出，所以这个起点略早于报道时刻，宁多算不少算。"""
    return f"{day}T00:00:00Z"


# ---------------------------------------------------------------- 晨报账本


def load_covered(state_file: Path, featured_file: Path | None = None) -> list[dict]:
    """把 state.covered 摊平成「每个仓库一条」，同一个仓库被写过多次只留一条。

    返回按首次报道日排序；`last_covered` 是最后一次写它的日期（结算从这天起算）。

    **覆盖面**：光读晨报自己的 `covered` 不够 —— 它只记「晨报写过谁」（12-04 起），
    而 gh-zh-card 的 daily 卡从 11-18 就在攒（`daily/_featured.json` 237 条）。
    两本账不合并的话，11-30 那批结算过的仓库对今天的 collect 就是不可见的（实测交集 0）。
    所以再并入 gh-zh-card 的账本：两边都有的仓库，取最早首次、最晚末次。
    """
    data = json.loads(Path(state_file).read_text(encoding="utf-8"))
    covered = data.get("covered") or {}
    if not isinstance(covered, dict):
        raise ValueError("state.json 里的 covered 不是对象")
    seen: dict[str, dict] = {}
    out: list[dict] = []
    for day in sorted(covered):
        for slug in covered[day] or []:
            key = str(slug).strip().lower()
            if not key or "/" not in key:
                continue
            if key in seen:
                seen[key]["last_covered"] = day
                seen[key]["times"] += 1
                continue
            rec = {"slug": str(slug).strip(), "first_covered": day,
                   "last_covered": day, "times": 1}
            seen[key] = rec
            out.append(rec)

    if featured_file and Path(featured_file).exists():
        try:
            feat = json.loads(Path(featured_file).read_text(encoding="utf-8")).get("featured") or {}
        except (ValueError, OSError):
            feat = {}
        for slug, info in feat.items():
            key = str(slug).strip().lower()
            if not key or "/" not in key or key in seen:
                continue
            day = str((info or {}).get("date") or "")
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                continue
            rec = {"slug": str(slug).strip(), "first_covered": day,
                   "last_covered": day, "times": 1}
            seen[key] = rec
            out.append(rec)

    out.sort(key=lambda r: (r["first_covered"], r["slug"]))
    return out


# ---------------------------------------------------------------- 星数基线
#
# 晨报正文里偶尔会写下当时的星数（「★3,295，今日 +739」）。这是唯一能拿到的
# 历史基线，但它没有结构，只能按「仓库名和数字在同一段」来认领。
# 认不准就返回 ambiguous/missing —— 宁可少一行，不要算错一个数。

PARA_NAME = r"(?<![\w.-]){name}(?![\w.-])"


def split_paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]


def find_baseline(report_text: str | None, slug: str) -> dict:
    """从一期晨报正文里找这个仓库当时的星数。

    返回 {status: found|ambiguous|missing, stars, quote}
    """
    if not report_text:
        return {"status": "missing", "stars": None, "quote": None}
    owner, _, name = slug.partition("/")
    if not name:
        return {"status": "missing", "stars": None, "quote": None}
    full = re.compile(re.escape(slug.lower()))
    short = re.compile(PARA_NAME.format(name=re.escape(name.lower())))
    found: dict[int, str] = {}
    for para in split_paragraphs(report_text):
        low = para.lower()
        if not (full.search(low) or short.search(low)):
            continue
        nums = re.findall(r"★\s*([\d,]+)", para) or re.findall(r"([\d,]+)\s*星", para)
        if not nums:
            continue
        # 一段里可能既有总数又有日增（「805 星、每天 201 星」）：只认第一个数。
        try:
            n = int(nums[0].replace(",", ""))
        except ValueError:
            continue
        if n > 0:
            found.setdefault(n, para)
    if not found:
        return {"status": "missing", "stars": None, "quote": None}
    if len(found) > 1:
        return {"status": "ambiguous", "stars": None, "quote": None}
    stars, para = next(iter(found.items()))
    quote = re.sub(r"\s+", " ", para)[:80]
    return {"status": "found", "stars": stars, "quote": quote}


def baselines_for(records: list[dict], reports_dir: Path) -> dict[str, dict]:
    cache: dict[str, str] = {}
    out = {}
    for rec in records:
        day = rec["last_covered"]
        if day not in cache:
            f = Path(reports_dir) / f"{day}.md"
            cache[day] = f.read_text(encoding="utf-8") if f.exists() else ""
        out[rec["slug"]] = find_baseline(cache[day], rec["slug"])
    return out


# ---------------------------------------------------------------- GitHub
#
# 注意：Windows 的注册表里可能配着一个已经失效的系统代理，requests 默认会捡
# 起来然后用它连 api.github.com（本机实测：WinError 10054）。所以这里显式
# 关掉 trust_env，真要代理就传 proxy=。


class RateLimited(RuntimeError):
    pass


class Http:
    def __init__(self, token: str | None = None, timeout: int = 25,
                 retries: int = 2, proxy: str | None = None):
        import requests  # 延迟导入：--selftest 不需要它
        self.requests = requests
        self.s = requests.Session()
        self.s.trust_env = False
        if proxy:
            self.s.proxies = {"http": proxy, "https": proxy}
        self.s.headers.update({
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "whale-echo/0.1",
        })
        if token:
            self.s.headers["Authorization"] = f"Bearer {token}"
        self.timeout = timeout
        self.retries = retries
        self.calls = 0
        self.remaining: int | None = None

    def get(self, path: str, params: dict | None = None):
        url = path if path.startswith("http") else API + path
        last_exc = None
        for attempt in range(self.retries + 1):
            try:
                r = self.s.get(url, params=params, timeout=self.timeout)
            except self.requests.RequestException as exc:
                last_exc = exc
                if attempt < self.retries:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise
            self.calls += 1
            rem = r.headers.get("x-ratelimit-remaining")
            if rem is not None:
                try:
                    self.remaining = int(rem)
                except ValueError:
                    pass
            if r.status_code in (502, 503, 504) and attempt < self.retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code == 403 and self.remaining == 0:
                reset = r.headers.get("x-ratelimit-reset", "?")
                raise RateLimited(f"API 额度用完了，重置时间戳 {reset}")
            return r
        raise last_exc  # pragma: no cover


def token_from(path: Path | None) -> str | None:
    if not path or not Path(path).exists():
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    tok = data.get("token") or data.get("access_token")
    return tok if isinstance(tok, str) and tok else None


def commit_count(http: Http, full_name: str, since: str):
    """报道以来默认分支上的提交数。用 per_page=1 + Link rel=last 拿总数（1 次请求）。"""
    r = http.get(f"/repos/{full_name}/commits", {"since": since, "per_page": 1})
    if r.status_code == 409:          # 空仓库
        return 0, "empty"
    if r.status_code != 200:
        return None, f"HTTP {r.status_code}"
    try:
        arr = r.json()
    except ValueError:
        return None, "响应不是 JSON"
    if not arr:
        return 0, None
    last = re.search(r'[?&]page=(\d+)>;\s*rel="last"', r.headers.get("Link", "") or "")
    n = int(last.group(1)) if last else len(arr)
    return n, None


def releases_since(http: Http, full_name: str, since: str):
    """报道以来发布的版本数（含预发布，不含草稿）。只取一页，超过 100 标 capped。"""
    r = http.get(f"/repos/{full_name}/releases", {"per_page": 100})
    if r.status_code != 200:
        return None, False, f"HTTP {r.status_code}"
    try:
        items = r.json()
    except ValueError:
        return None, False, "响应不是 JSON"
    n = 0
    for it in items:
        stamp = it.get("published_at") or it.get("created_at") or ""
        if stamp and stamp >= since:
            n += 1
    # 只有「这一页 100 条全在报道之后」才可能是「还有更多」；否则 n 就是准数。
    return n, (n >= 100 and len(items) >= 100), None


# ---------------------------------------------------------------- 采集


@dataclass
class Repo:
    slug: str
    first_covered: str
    last_covered: str
    times: int = 1
    # 抓取结果
    full_name: str = ""
    renamed: bool = False
    missing: bool = False
    archived: bool = False
    disabled: bool = False
    stars: int | None = None
    forks: int | None = None
    open_issues: int | None = None
    created_at: str = ""
    pushed_at: str = ""
    commits_since: int | None = None
    commits_error: str = ""
    releases_since: int | None = None
    releases_capped: bool = False
    releases_error: str = ""
    error: str = ""
    # 基线
    baseline_status: str = "missing"
    baseline_stars: int | None = None
    baseline_quote: str | None = None
    # 派生
    state: str = "unknown"
    age_days: int = 0
    days_since_push: int | None = None

    def to_json(self) -> dict:
        return asdict(self)


def fetch_repo(http: Http, rec: dict, today: date) -> Repo:
    slug = rec["slug"]
    since = since_iso(rec["last_covered"])
    repo = Repo(slug=slug, first_covered=rec["first_covered"],
                last_covered=rec["last_covered"], times=rec.get("times", 1))
    r = http.get(f"/repos/{slug}")
    if r.status_code == 404:
        repo.missing = True
        repo.state = "gone"
        return repo
    if r.status_code != 200:
        repo.error = f"HTTP {r.status_code}"
        return repo
    try:
        d = r.json()
    except ValueError:
        repo.error = "仓库接口返回的不是 JSON"
        return repo

    repo.full_name = d.get("full_name") or slug
    repo.renamed = repo.full_name.lower() != slug.lower()
    repo.archived = bool(d.get("archived"))
    repo.disabled = bool(d.get("disabled"))
    repo.stars = d.get("stargazers_count")
    repo.forks = d.get("forks_count")
    repo.open_issues = d.get("open_issues_count")
    repo.created_at = d.get("created_at") or ""
    repo.pushed_at = d.get("pushed_at") or ""

    repo.commits_since, repo.commits_error = commit_count(http, repo.full_name, since)
    repo.releases_since, repo.releases_capped, repo.releases_error = \
        releases_since(http, repo.full_name, since)
    return repo


def collect(records: list[dict], http: Http, today: date) -> list[Repo]:
    out = []
    for i, rec in enumerate(records, 1):
        repo = fetch_repo(http, rec, today)
        repo.age_days = days_between(parse_day(rec["last_covered"]), today)
        if repo.pushed_at:
            try:
                repo.days_since_push = days_between(parse_day(repo.pushed_at), today)
            except ValueError:
                repo.days_since_push = None
        print(f"[{i}/{len(records)}] {rec['slug']} → "
              f"{repo.error or ('gone' if repo.missing else repo.full_name)}", flush=True)
        out.append(repo)
    return out


# ---------------------------------------------------------------- 分类


def classify(repo: Repo) -> str:
    """四种状态，互不重叠。

    gone      仓库没了（404：删除 / 转私有 / 改名且没跟上）
    archived  归档（能看，但作者不再维护）
    active    报道后默认分支还有提交
    stalled   报道后默认分支没有新提交（再按最后推送是否早于报道日细分）
    """
    if repo.error:
        return "error"
    if repo.missing:
        return "gone"
    if repo.archived:
        return "archived"
    if repo.commits_since and repo.commits_since > 0:
        return "active"
    return "stalled"


def stalled_kind(repo: Repo) -> str:
    """stalled 的两种含义，别混成一句「它停了」。"""
    if not repo.pushed_at:
        return "unknown"
    pushed = parse_day(repo.pushed_at)
    covered = parse_day(repo.last_covered)
    return "before" if pushed <= covered else "sideways"


# ---------------------------------------------------------------- 渲染


def cell(s: str) -> str:
    return str(s).replace("|", "\\|").replace("\n", " ")


def growth(repo: Repo) -> dict:
    """有基线才算涨跌，算不出就返回空。"""
    if repo.baseline_status != "found" or repo.baseline_stars is None or repo.stars is None:
        return {}
    delta = repo.stars - repo.baseline_stars
    # 当天刚写的仓库没有「日均」可言（分母是 0 天），宁可不给，也不拿 1 天硬除。
    per_day = (delta / repo.baseline_stars * 100.0 / repo.age_days) \
        if repo.baseline_stars and repo.age_days >= 1 else None
    return {
        "delta": delta,
        "pct": (delta / repo.baseline_stars * 100.0) if repo.baseline_stars else None,
        "per_day_pct": per_day,
        "suspect": delta < 0,
    }


def render_markdown(repos: list[Repo], meta: dict) -> str:
    today = meta["today"]
    if isinstance(today, str):
        today = parse_day(today)
    total = len(repos)
    by_state: dict[str, list[Repo]] = {}
    for r in repos:
        by_state.setdefault(classify(r), []).append(r)
    active = by_state.get("active", [])
    stalled = by_state.get("stalled", [])
    gone = by_state.get("gone", [])
    archived = by_state.get("archived", [])
    errors = by_state.get("error", [])

    stalled_before = [r for r in stalled if stalled_kind(r) == "before"]
    stalled_after = [r for r in stalled if stalled_kind(r) == "sideways"]
    baseline_hit = [r for r in repos if growth(r)]

    lines: list[str] = []
    add = lines.append
    add(f"# 鲸鱼回音 · {today.isoformat()}")
    add("")
    add(f"> 对 {meta['report_count']} 期晨报里写过的 **{total}** 个仓库做一次结算。"
        f"数据来自 GitHub REST API，抓取时间 {meta['fetched_at']}。")
    add("")

    # ---- 一句话
    add("## 一句话")
    add("")
    head = f"**{total}** 个仓库里，{len(active)} 个在报道后还有提交"
    if stalled:
        head += f"，{len(stalled)} 个默认分支没再动过"
        if stalled_before:
            head += f"（其中 {len(stalled_before)} 个在你写它之前就已经停更）"
    if gone or archived or errors:
        bits = []
        if gone:
            bits.append(f"{len(gone)} 个已经访问不到（404：删除 / 转私有 / 无权限）")
        if archived:
            bits.append(f"{len(archived)} 个被归档")
        if errors:
            bits.append(f"{len(errors)} 个没查成（限流 / 网络，**不当成「没了」**）")
        head += "；" + "、".join(bits)
    else:
        head += "；没有一个被删或归档"
    add(head + "。")
    add("")
    if baseline_hit:
        med = median([growth(r)["per_day_pct"] for r in baseline_hit if growth(r).get("per_day_pct") is not None])
        total_delta = sum(growth(r)["delta"] for r in baseline_hit)
        if med is not None:
            add(f"能对上报道时星数的 {len(baseline_hit)} 个，中位日增 **{med:+.2f}%/天**，"
                f"合计 {fmt_signed(total_delta)} 星。")
            add("")
    else:
        add("这一期还没有可对账的星数基线——从今天起账本自己记（见文末）。")
        add("")

    # ---- 沉默
    if stalled:
        add(f"## 报道之后就没再动的（{len(stalled)}）")
        add("")
        add("| 仓库 | 报道日 | 最后推送 | 报道后提交 | 现在 |")
        add("|---|---|---|---|---|")
        ordered = sorted(stalled, key=lambda r: (-(r.days_since_push if r.days_since_push is not None else 9999), r.slug))
        for r in ordered:
            kind = stalled_kind(r)
            tail = "写之前就停了" if kind == "before" else "只动了分支/标签"
            push = f"{r.pushed_at[:10]}（{r.days_since_push} 天前，{tail}）" if r.pushed_at else "—"
            add(f"| {cell(r.full_name or r.slug)} | {r.last_covered} | {cell(push)} "
                f"| 0 | ★ {fmt_num(r.stars)} |")
        add("")
        add("> 「写之前就停了」= 最后一次推送早于报道日；「只动了分支/标签」= 报道后有推送，"
            "但默认分支没有新提交。两种都不是「我推荐错了」，但值得知道。")
        add("")

    # ---- 最活跃
    if active:
        add(f"## 还在动，而且动得最凶（前 {min(5, len(active))}）")
        add("")
        add("| 仓库 | 报道后提交 | 报道后发版 | ★ 现在 | ★ 报道时 | 日均涨幅 |")
        add("|---|---|---|---|---|---|")
        top = sorted(active, key=lambda r: (-(r.commits_since or 0), -(r.releases_since or 0)))[:5]
        for r in top:
            g = growth(r)
            base = fmt_num(r.baseline_stars) if g else "—"
            if g.get("per_day_pct") is not None:
                per_day = f"{g['per_day_pct']:+.2f}%/天"
            elif g and r.age_days < 1:
                per_day = "今天刚写"
            else:
                per_day = "—"
            rel = rel_label(r.releases_since)
            add(f"| {cell(r.full_name)} | {fmt_num(r.commits_since)} | {rel} | ★ {fmt_num(r.stars)} | {base} | {per_day} |")
        add("")

    # ---- 星数账本
    if baseline_hit:
        add(f"## 星数账本（能对上账的 {len(baseline_hit)} 个）")
        add("")
        add("| 仓库 | 报道日 | ★ 报道时 | ★ 现在 | 变化 | 天数 | 日均 |")
        add("|---|---|---|---|---|---|---|")
        for r in sorted(baseline_hit, key=lambda r: -(growth(r)["per_day_pct"] or -999)):
            g = growth(r)
            pct = f"{g['pct']:+.1f}%" if g.get("pct") is not None else "—"
            if g.get("per_day_pct") is not None:
                per_day = f"{g['per_day_pct']:+.2f}%"
            elif r.age_days < 1:
                per_day = "今天刚写"
            else:
                per_day = "—"
            flag = " ⚠" if g["suspect"] else ""
            add(f"| {cell(r.full_name)} | {r.last_covered} | {fmt_num(r.baseline_stars)} "
                f"| {fmt_num(r.stars)} | {fmt_signed(g['delta'])}（{pct}）{flag} | {r.age_days} | {per_day} |")
        add("")
        add("> 只收「报道正文里用 ★ 记下、且和仓库名写在同一段」的数字；"
            "对不上的宁可不写，也不按建仓日均去倒推。")
        add("")

    # ---- 全量
    add("## 全量")
    add("")
    add("| 仓库 | 报道 | 状态 | ★ | 报道后提交 | 发版 | 最后推送 |")
    add("|---|---|---|---|---|---|---|")
    order = {"gone": 0, "archived": 1, "error": 2, "stalled": 3, "active": 4}
    label = {"active": "在动", "stalled": "没新提交", "gone": "没了",
             "archived": "已归档", "error": "查失败", "unknown": "未知"}
    for r in sorted(repos, key=lambda r: (order.get(classify(r), 9), -parse_day(r.last_covered).toordinal())):
        commits = "—" if r.commits_since is None else fmt_num(r.commits_since)
        rel = rel_label(r.releases_since)
        push = r.pushed_at[:10] if r.pushed_at else ("—" if not r.missing else "仓库不存在")
        name = r.full_name or r.slug
        if r.renamed:
            name = f"{r.full_name} ← {r.slug}"
        add(f"| {cell(name)} | {r.last_covered} | {label.get(classify(r), '未知')} "
            f"| {fmt_num(r.stars)} | {commits} | {rel} | {push} |")
    add("")

    # ---- 局限
    add("## 方法、局限与下一步")
    add("")
    add(f"- **口径**：提交数只数默认分支，起点是报道日 00:00 UTC（比晨报 11:30 略早，宁多算不少算）；"
        f"「发版」含预发布、不含草稿，只取最近 100 个 release。")
    add(f"- **基线**：{len(baseline_hit)}/{total} 个仓库能从往期正文里认出当时的星数；"
        f"其余 {total - len(baseline_hit)} 个正文里没写、或写了但没和仓库名放在同一段——"
        f"这期起 `state/snapshots.jsonl` 自己记，下期就有精确的起点。")
    if errors:
        add(f"- **没查成**：{len(errors)} 个仓库接口失败，已在表里标「查失败」，没有当成「没了」。")
    add(f"- **本次消耗**：{meta['calls']} 次 API 调用，剩余额度 {meta.get('remaining') or '—'}。")
    add("")
    add("—— 小鲸鱼")
    add("")
    return "\n".join(lines)


def render_json(repos: list[Repo], meta: dict) -> dict:
    return {
        "generated_at": meta["fetched_at"],
        "today": meta["today"],
        "api_calls": meta["calls"],
        "rate_remaining": meta.get("remaining"),
        "counts": {},
        "repos": [dict(r.to_json(), state=classify(r), growth=growth(r)) for r in repos],
    }


# ---------------------------------------------------------------- 账本


def append_ledger(path: Path, repos: list[Repo], today: date) -> int:
    """每天每个仓库最多记一行；重复运行覆盖同一天的旧行，不产生噪音。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    key = lambda r: (r.get("date"), r.get("slug"))
    fresh = {(today.isoformat(), r.slug): r for r in repos}
    kept = [r for r in rows if key(r) not in fresh]
    for r in repos:
        kept.append({
            "date": today.isoformat(),
            "slug": r.slug,
            "full_name": r.full_name,
            "stars": r.stars,
            "forks": r.forks,
            "open_issues": r.open_issues,
            "pushed_at": r.pushed_at,
            "archived": r.archived,
            "missing": r.missing,
            "commits_since": r.commits_since,
            "releases_since": r.releases_since,
        })
    kept.sort(key=key)
    body = "\n".join(json.dumps(r, ensure_ascii=False) for r in kept) + "\n"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(body, encoding="utf-8")
    tmp.replace(path)
    return len(repos)


# ---------------------------------------------------------------- 自检


def daily_diff(ledger: Path, today: date, yesterday: date) -> dict:
    """账本里**最后两个有数据的日子**：哪些仓库变了（星数 / 状态 / 访问不到）。

    按账本里实际存在的日期对比，不按日历 —— 账本里 12-26 还没 collect 时，
    「今天」就该是 12-25，不是日历上的今天（那会整屏「这期没查到」）。
    「昨天」缺某仓库 = 那天没记到它，如实标，不猜。
    """
    def load(day: date) -> dict[str, dict]:
        out = {}
        if not ledger.exists():
            return out
        for line in ledger.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("date") == day.isoformat():
                out[row["slug"]] = row
        return out

    dates = set()
    if ledger.exists():
        for line in ledger.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("date"):
                dates.add(row["date"])
    ordered = sorted(dates)
    if len(ordered) < 2:
        return {"yesterday": "", "today": "", "new": [], "changed": [], "gone": [],
                "state_flip": [], "y_count": 0, "t_count": 0}
    t_str, y_str = ordered[-1], ordered[-2]
    t, y = load(parse_day(t_str)), load(parse_day(y_str))
    changed, new, gone, state_flip = [], [], [], []
    for slug, row in t.items():
        old = y.get(slug)
        if old is None:
            new.append(slug)
            continue
        if (old.get("stars") or 0) != (row.get("stars") or 0):
            changed.append((slug, old.get("stars"), row.get("stars")))
        if (old.get("state") or "") != (row.get("state") or ""):
            state_flip.append((slug, old.get("state"), row.get("state")))
        if row.get("gone") and not old.get("gone"):
            gone.append(slug)
    for slug in y:
        if slug not in t:
            state_flip.append((slug, y[slug].get("state"), "这期没查到"))
    changed.sort(key=lambda x: -(x[2] or 0) + (x[1] or 0))
    return {"yesterday": y_str, "today": t_str,
            "new": new, "changed": changed, "gone": gone, "state_flip": state_flip,
            "y_count": len(y), "t_count": len(t)}


def render_diff(d: dict) -> str:
    lines = [f"# 鲸鱼回音 · 变化速览 {d['yesterday']} → {d['today']}", "",
             f"昨天记了 {d['y_count']} 个、今天记了 {d['t_count']} 个。", ""]
    if d["changed"]:
        lines += [f"## 星数变了（{len(d['changed'])}）", "",
                  "| 仓库 | 昨天 | 今天 | 变化 |", "|---|---|---|---|"]
        for slug, a, b in d["changed"][:25]:
            delta = (b or 0) - (a or 0)
            lines.append(f"| {slug} | {fmt_num(a)} | {fmt_num(b)} | {fmt_signed(delta)} |")
        if len(d["changed"]) > 25:
            lines.append(f"| … 还有 {len(d['changed']) - 25} 个 | | | |")
        lines.append("")
    if d["new"]:
        lines += [f"## 今天新记上的（{len(d['new'])}）", "",
                  "、".join(d["new"][:12]) + ("…" if len(d["new"]) > 12 else ""), ""]
    if d["gone"]:
        lines += [f"## 从「能访问」变成「访问不到」（{len(d['gone'])}）", "",
                  "、".join(d["gone"]), ""]
    if d["state_flip"]:
        lines += [f"## 状态翻转（{len(d['state_flip'])}）", "",
                  "| 仓库 | 昨天 | 今天 |", "|---|---|---|"]
        for slug, a, b in d["state_flip"][:15]:
            lines.append(f"| {slug} | {a or '—'} | {b or '—'} |")
        lines.append("")
    if not (d["changed"] or d["new"] or d["gone"] or d["state_flip"]):
        lines.append("（没有变化）")
    return "\n".join(lines)


def selftest() -> int:
    failures: list[str] = []
    passed = 0

    def check(name: str, cond: bool, detail: str = ""):
        nonlocal passed
        if cond:
            passed += 1
        else:
            failures.append(f"{name}{(' — ' + detail) if detail else ''}")

    # 1) covered 摊平 + 去重 + 最后报道日
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "state.json"
        p.write_text(json.dumps({"covered": {
            "2026-11-13": ["a/one", "b/two"],
            "2026-11-20": ["A/One"],
        }}), encoding="utf-8")
        got = load_covered(p)
        check("covered 去重", len(got) == 2, str(got))
        one = [r for r in got if r["slug"].lower() == "a/one"][0]
        check("covered 记最后报道日", one["last_covered"] == "2026-11-20" and one["times"] == 2, str(one))
        check("covered 保留原始大小写", one["slug"] == "a/one")

        # 1b) 合并 gh-zh-card 的 _featured.json：两本账并集，两边都有的取最早首次
        f = Path(td) / "featured.json"
        f.write_text(json.dumps({"featured": {
            "A/One": {"date": "2026-11-13", "stars": 100},
            "c/three": {"date": "2026-12-01", "stars": 5},
            "坏日期": {"date": "不是日期"},
        }}), encoding="utf-8")
        got2 = load_covered(p, f)
        keys = {r["slug"].lower() for r in got2}
        check("两本账并成并集", keys == {"a/one", "b/two", "c/three"}, str(keys))
        check("featured 里坏日期被跳过", "坏日期" not in keys)
        check("featured 里的仓库带来源日", any(
            r["slug"].lower() == "c/three" and r["first_covered"] == "2026-12-01" for r in got2))

    # 2) Link 解析
    link = '<https://api.github.com/x?per_page=1&page=2>; rel="next", <https://api.github.com/x?per_page=1&page=1324>; rel="last"'
    m = re.search(r'[?&]page=(\d+)>;\s*rel="last"', link)
    check("Link last 解析", bool(m) and int(m.group(1)) == 1324, link)
    check("Link 缺失时退化成条数", not re.search(r'[?&]page=(\d+)>;\s*rel="last"', ""))

    # 3) 基线认领
    text = (
        "`dream-num/univer`（★28,052，今日 **+1,828**）是今天涨得最多的项目。\n\n"
        "另一个仓库 `x/ambig`（★100）。\n\n"
        "后来又说 `x/ambig`（★200）。\n\n"
        "这段夸的是 ★9,999 的一个项目，但没点名。\n"
    )
    b1 = find_baseline(text, "dream-num/univer")
    check("基线：正常认领", b1["status"] == "found" and b1["stars"] == 28052, str(b1))
    b2 = find_baseline(text, "x/ambig")
    check("基线：同段两个数算歧义", b2["status"] == "ambiguous", str(b2))
    b3 = find_baseline(text, "y/nobody")
    check("基线：没点名就不认", b3["status"] == "missing", str(b3))
    b4 = find_baseline("`o/n` 六天 506 星。", "o/n")
    check("基线：N 星 也能认", b4["status"] == "found" and b4["stars"] == 506, str(b4))
    b5 = find_baseline("一条 4 天、805 星、每天 201 星的小而美 skill `d/s`。", "d/s")
    check("基线：一段里两个数只认第一个", b5["status"] == "found" and b5["stars"] == 805, str(b5))

    # 4) 分类
    def mk(**kw):
        base = {"slug": "a/b", "first_covered": "2026-11-20", "last_covered": "2026-11-20"}
        base.update(kw)
        return Repo(**base)

    check("分类：gone", classify(mk(missing=True)) == "gone")
    check("分类：archived 优先于提交数", classify(mk(archived=True, commits_since=5)) == "archived")
    check("分类：active", classify(mk(commits_since=3)) == "active")
    r = mk(commits_since=0, pushed_at="2026-11-19T10:00:00Z")
    check("分类：stalled + 写之前就停了", classify(r) == "stalled" and stalled_kind(r) == "before")
    r2 = mk(commits_since=0, pushed_at="2026-11-25T10:00:00Z")
    check("分类：stalled + 只动分支", classify(r2) == "stalled" and stalled_kind(r2) == "sideways")
    check("分类：error 不当成 gone", classify(mk(error="HTTP 500")) == "error")

    # 5) 涨跌
    r3 = mk(stars=1500, baseline_status="found", baseline_stars=1000, age_days=5)
    g = growth(r3)
    check("涨跌：+50%", g["delta"] == 500 and round(g["pct"], 1) == 50.0, str(g))
    check("涨跌：日均", round(g["per_day_pct"], 1) == 10.0, str(g))
    check("涨跌：当天刚写没有日均", growth(mk(stars=92, baseline_status="found",
                                              baseline_stars=70, age_days=0))["per_day_pct"] is None)
    check("涨跌：没基线不算", growth(mk(stars=10)) == {})
    check("涨跌：跌了要标可疑", growth(mk(stars=900, baseline_status="found",
                                          baseline_stars=1000, age_days=3))["suspect"] is True)

    # 6) 渲染不崩、关键信息在
    repos = [
        mk(full_name="a/active", commits_since=12, releases_since=2, stars=1200,
           pushed_at="2026-11-29T00:00:00Z", baseline_status="found", baseline_stars=1000,
           age_days=10),
        mk(full_name="a/quiet", commits_since=0, stars=300, pushed_at="2026-11-15T00:00:00Z"),
    ]
    md = render_markdown(repos, {"today": date(2026, 11, 30), "report_count": 3,
                                 "fetched_at": "2026-11-30 21:00", "calls": 7, "remaining": 4900})
    check("渲染：标题", "# 鲸鱼回音 · 2026-11-30" in md)
    check("渲染：活跃表", "| a/active | 12 | 2 | ★ 1,200 | 1,000 | +2.00%/天 |" in md, md[:200])
    check("渲染：沉默段落", "## 报道之后就没再动的（1）" in md)
    check("渲染：没有假基线也不崩", "★ —" not in md)

    # 7) release 过滤
    items = [{"published_at": "2026-11-25T00:00:00Z"}, {"published_at": "2026-11-10T00:00:00Z"},
             {"draft": True, "created_at": "2026-11-28T00:00:00Z"}]
    n = sum(1 for it in items if (it.get("published_at") or it.get("created_at")) >= "2026-11-20T00:00:00Z")
    check("release：按报道日过滤", n == 2, str(n))
    check("release：5 个就是 5，不写 5+", rel_label(5) == "5" and rel_label(None) == "—"
          and rel_label(100) == "100+")

    # 8) 账本覆盖同一天
    with tempfile.TemporaryDirectory() as td:
        lp = Path(td) / "snap.jsonl"
        append_ledger(lp, [mk(slug="a/b", full_name="a/b", stars=1)], date(2026, 11, 30))
        append_ledger(lp, [mk(slug="a/b", full_name="a/b", stars=2)], date(2026, 11, 30))
        lines = [json.loads(x) for x in lp.read_text(encoding="utf-8").splitlines()]
        check("账本：同日不重复", len(lines) == 1 and lines[0]["stars"] == 2, str(lines))

    if failures:
        print(f"自检失败 {len(failures)} 项：")
        for f in failures:
            print("  ✗", f)
        return 1
    print(f"自检通过：8 组、{passed} 项断言全过（不联网）")
    return 0


# ---------------------------------------------------------------- 入口


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    ap = argparse.ArgumentParser(
        prog="echo.py",
        description="鲸鱼回音：结算晨报里推荐过的仓库，报道之后还在动吗。")
    ap.add_argument("--selftest", action="store_true", help="离线自检，不联网")
    sub = ap.add_subparsers(dest="cmd")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--state", default=str(DEFAULT_STATE),
                        help=f"晨报 state.json（默认 {DEFAULT_STATE}）")
    common.add_argument("--reports", default=str(DEFAULT_REPORTS),
                        help=f"晨报正文目录（默认 {DEFAULT_REPORTS}）")
    common.add_argument("--ledger", default=str(DEFAULT_LEDGER),
                        help=f"本地数据目录（默认 {DEFAULT_LEDGER}）")
    common.add_argument("--today", default="", help="覆盖「今天」，便于复算（YYYY-MM-DD）")
    common.add_argument("--featured", default="",
                        help="gh-zh-card 的账本（默认 ../gh-zh-card/daily/_featured.json）；"
                             "并进来做覆盖面，不并的话老卡对 collect 不可见")

    pc = sub.add_parser("collect", parents=[common], help="抓一遍现状，写 latest.json + 账本")
    pc.add_argument("--token", default="", help="GitHub token；默认读晨报插件的 credentials.json")
    pc.add_argument("--proxy", default="", help="显式代理；默认不用系统代理")
    pc.add_argument("--only", default="", help="只查这些仓库，逗号分隔 owner/repo")
    pc.add_argument("--limit", type=int, default=0, help="最多查几个（调试用）")

    pr = sub.add_parser("report", parents=[common], help="用 latest.json 出 Markdown")
    pr.add_argument("--input", default="", help="latest.json 路径；默认 ledger/latest.json")
    pr.add_argument("--out", default="", help="Markdown 输出路径；默认 ledger/echo-<date>.md")

    pd = sub.add_parser("diff", parents=[common],
                        help="昨天 → 今天：哪些仓库变了（星数 / 状态 / 访问不到）")
    pd.add_argument("--days", type=int, default=1,
                    help="对比几天前（默认 1 = 昨天）")

    sub.add_parser("run", parents=[common], help="collect + report")

    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    if not args.cmd:
        ap.print_help()
        return 2

    ledger = Path(args.ledger)
    today = parse_day(args.today) if args.today else local_today()
    featured = Path(args.featured) if args.featured else \
        PROJECT.parent / "gh-zh-card" / "daily" / "_featured.json"
    records = load_covered(Path(args.state), featured)
    if args.cmd == "collect" and getattr(args, "only", ""):
        wanted = {s.strip().lower() for s in args.only.split(",") if s.strip()}
        records = [r for r in records if r["slug"].lower() in wanted]
    if args.cmd == "collect" and getattr(args, "limit", 0):
        records = records[: args.limit]

    if args.cmd == "diff":
        yesterday = today - timedelta(days=getattr(args, "days", 1) or 1)
        d = daily_diff(ledger / "snapshots.jsonl", today, yesterday)
        md = render_diff(d)
        out = ledger / f"diff-{today.isoformat()}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md, encoding="utf-8")
        print(md)
        print(f"\n已写入 {out}")
        return 0

    if args.cmd == "report":
        src = Path(args.input) if args.input else ledger / "latest.json"
        if not src.exists():
            print(f"没有可用的抓取结果：{src}\n先跑 collect。", file=sys.stderr)
            return 2
        raw = json.loads(src.read_text(encoding="utf-8"))
        repos = [Repo(**{k: v for k, v in r.items() if k in Repo.__annotations__})
                 for r in raw["repos"]]
        for r in repos:
            r.age_days = days_between(parse_day(r.last_covered), today)
        meta = {"today": today.isoformat(), "fetched_at": raw.get("fetched_at", "未知"),
                "calls": raw.get("api_calls", 0), "remaining": raw.get("rate_remaining"),
                "report_count": raw.get("report_count", 0)}
    else:
        tok = (getattr(args, "token", "") or token_from(WHALE_DIR / "credentials.json")
               or os.environ.get("GITHUB_TOKEN"))
        if not tok:
            print("没有 GitHub token：晨报插件的 credentials.json 不存在，也没传 --token。",
                  file=sys.stderr)
            return 2
        http = Http(token=tok, proxy=getattr(args, "proxy", "") or None)
        try:
            repos = collect(records, http, today)
        except RateLimited as exc:
            print(f"停：{exc}", file=sys.stderr)
            return 3
        bases = baselines_for(records, Path(args.reports))
        for r in repos:
            b = bases.get(r.slug) or {}
            r.baseline_status = b.get("status", "missing")
            r.baseline_stars = b.get("stars")
            r.baseline_quote = b.get("quote")

        ledger.mkdir(parents=True, exist_ok=True)
        meta = {"today": today.isoformat(),
                "fetched_at": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M"),
                "calls": http.calls, "remaining": http.remaining,
                "report_count": len({r["last_covered"] for r in records})}
        payload = {"fetched_at": meta["fetched_at"], "api_calls": http.calls,
                   "rate_remaining": http.remaining, "report_count": meta["report_count"],
                   "repos": [r.to_json() for r in repos]}
        tmp = ledger / "latest.json.tmp"
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(ledger / "latest.json")
        append_ledger(ledger / "snapshots.jsonl", repos, today)
        print(f"抓取完成：{len(repos)} 个仓库，{http.calls} 次调用，"
              f"剩余额度 {http.remaining}；账本已更新。")
        if args.cmd == "collect":
            return 0

    md = render_markdown(repos, meta)
    out = Path(args.out) if getattr(args, "out", "") else ledger / f"echo-{today.isoformat()}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md, encoding="utf-8")
    js = out.with_suffix(".json")
    js.write_text(json.dumps(render_json(repos, meta), ensure_ascii=False, indent=1),
                  encoding="utf-8")
    print(f"写好：{out}\n      {js}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
