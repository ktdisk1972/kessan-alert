#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
決算スクリーニング通知プログラム（日経225）

  1. 決算短信が出た日経225銘柄で ROE（年換算）12%以上・営業利益率8%以上・自己資本比率40%以上
     → 「監視銘柄」に入れて通知
       年換算：1Q×4、上期×2、3Q×4/3、通期×1。自己資本は四半期なら前期末、通期なら当期末
  2. 監視銘柄の終値が「PER15倍の株価（15×年換算1株益）」以下になったら買いサインを通知
     （決算発表の翌日から次の決算発表日まで。1回の決算につき1回。保有中なら（保有中）と付ける）
  3. 保有銘柄は「買った月の6か月後の月末」の7日前から売り予定を通知

  データ：J-Quants API V2（ライトプラン以上、APIキーで認証）
  記録・一覧・メール：Googleフォーム＋スプレッドシート（gas/Code.gs）
  使い方は README.md
"""
import argparse
import calendar
import configparser
import csv
import datetime as dt
import json
import logging
import os
import urllib.parse
import re
import sys
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CONFIG_PATH = BASE_DIR / "config.ini"
STATE_BACKUP = DATA_DIR / "state_backup.json"
N225_PATH = DATA_DIR / "nikkei225.csv"
LOG_PATH = DATA_DIR / "kessan_alert.log"

API_BASE = "https://api.jquants.com/v2"
N225_URL = "https://indexes.nikkei.co.jp/nkave/index/component?idx=nk225"
N225_CSV_URL = "https://indexes.nikkei.co.jp/nkave/archives/file/nikkei_stock_average_weight_jp.csv"
N225_FILES = ["nikkei_stock_average_weight_jp.csv", "nikkei225.csv"]
JST = dt.timezone(dt.timedelta(hours=9))

ANNUAL_FACTOR = {"1Q": 4.0, "2Q": 2.0, "3Q": 4.0 / 3.0, "FY": 1.0}

log = logging.getLogger("kessan_alert")


# ---------------------------------------------------------------- 設定
ENV_KEYS = {  # config.ini がないとき（GitHub Actionsなど）は環境変数から読む
    ("jquants", "api_key"): "JQUANTS_API_KEY",
    ("google", "gas_url"): "GAS_URL",
    ("google", "gas_secret"): "GAS_SECRET",
    ("notify", "method"): "NOTIFY_METHOD",
    ("notify", "notify_when_empty"): "NOTIFY_WHEN_EMPTY",
    ("discord", "webhook_url"): "DISCORD_WEBHOOK_URL",
    ("line", "channel_access_token"): "LINE_CHANNEL_ACCESS_TOKEN",
    ("line", "user_id"): "LINE_USER_ID",
}


class Settings:
    def __init__(self, path=CONFIG_PATH):
        self.cfg = configparser.ConfigParser()
        if path.exists():
            self.cfg.read(path, encoding="utf-8")

    def get(self, section, key, default=None):
        v = self.cfg.get(section, key, fallback=None)
        if v in (None, ""):
            env = ENV_KEYS.get((section, key))
            v = os.environ.get(env) if env else None
        return v if v not in (None, "") else default

    def need(self, section, key):
        v = self.get(section, key)
        if not v:
            env = ENV_KEYS.get((section, key), "")
            sys.exit(f"設定がありません：[{section}] {key}（config.ini、または環境変数 {env}）")
        return v


def rule_values(st):
    g = lambda k, d: float(st.get("rule", k, d))
    return {"roe": g("roe_min", 12.0), "opm": g("op_margin_min", 8.0), "eqr": g("equity_ratio_min", 40.0),
            "per": g("per_max", 15.0), "hold_months": int(g("hold_months", 6)),
            "max_watch_days": int(g("max_watch_days", 130))}


def today_jst():
    return dt.datetime.now(JST).date()


def parse_date(s):
    s = s.replace("/", "-")
    if len(s) == 8 and s.isdigit():
        s = f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return dt.date.fromisoformat(s)


def num(v):
    """J-Quantsの値は文字列。空文字や変換できない値は None"""
    if v is None:
        return None
    try:
        s = str(v).replace(",", "").strip()
        return float(s) if s != "" else None
    except ValueError:
        return None


def code4(code):
    """5桁コード（末尾0）→4桁。英字入りコード（例 285A0）も末尾の0を落とす"""
    code = str(code).strip()
    return code[:-1] if len(code) == 5 and code.endswith("0") else code


def month_end_after(d, months):
    m = d.month + months
    y = d.year + (m - 1) // 12
    m = (m - 1) % 12 + 1
    return dt.date(y, m, calendar.monthrange(y, m)[1])


# ---------------------------------------------------------------- J-Quants
class JQuants:
    def __init__(self, api_key, min_interval=1.1):
        self.s = requests.Session()
        self.s.headers.update({"x-api-key": api_key})
        self.min_interval = min_interval  # ライトプランは60回/分
        self._last = 0.0

    def get(self, path, **params):
        """ページネーションをたどって data をすべて返す"""
        out = []
        params = {k: v for k, v in params.items() if v is not None}
        while True:
            wait = self.min_interval - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            for attempt in range(4):
                self._last = time.time()
                r = self.s.get(f"{API_BASE}{path}", params=params, timeout=60)
                if r.status_code == 429 or r.status_code >= 500:
                    time.sleep(5 * (attempt + 1))
                    continue
                break
            if r.status_code == 401 or r.status_code == 403:
                raise RuntimeError(f"J-Quantsの認証に失敗しました（{r.status_code}）。APIキーとプランを確認してください。{r.text[:200]}")
            r.raise_for_status()
            js = r.json()
            out.extend(js.get("data", []))
            pk = js.get("pagination_key")
            if not pk:
                return out
            params["pagination_key"] = pk

    def fins_by_date(self, d):
        return self.get("/fins/summary", date=d.strftime("%Y%m%d"))

    def fins_by_code(self, code):
        return self.get("/fins/summary", code=code)

    def bars_by_date(self, d):
        return self.get("/equities/bars/daily", date=d.strftime("%Y%m%d"))

    def bars_by_code(self, code, d_from, d_to):
        return self.get("/equities/bars/daily", code=code,
                        **{"from": d_from.strftime("%Y%m%d"), "to": d_to.strftime("%Y%m%d")})

    def master(self):
        return self.get("/equities/master")


# ---------------------------------------------------------------- 日経225
def parse_n225_csv(raw):
    """日経のウエート一覧CSV（または code,name のCSV）から {コード: 銘柄名} を作る"""
    for enc in ("utf-8-sig", "cp932"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        return {}
    found = {}
    for row in csv.reader(text.splitlines()):
        cells = [c.strip() for c in row]
        for i, c in enumerate(cells):
            if re.fullmatch(r"\d{3}[0-9A-Z]", c):
                # 銘柄名：コード以外で、日付・数字・空欄でない最初のセル
                name = next((x for x in cells if x and x != c and not re.fullmatch(r"[\d.,/%+-]+", x)), "")
                found.setdefault(c, name)
                break
    return found


def load_n225():
    """リポジトリやdataフォルダに置いたCSVを読む"""
    for folder in (BASE_DIR, DATA_DIR, Path.cwd()):
        for fn in N225_FILES:
            f = folder / fn
            if f.exists():
                n = parse_n225_csv(f.read_bytes())
                if len(n) >= 200:
                    log.info("日経225の一覧を %s から読みました（%d銘柄）", f.name, len(n))
                    return n
    return {}


def update_n225(state):
    """日経の構成銘柄ページから取得（週1回）。失敗したら前回の一覧を使う"""
    saved = load_n225() or state.get("n225")  # 置いたCSVを優先
    last = state.get("n225_date")
    if saved and last and (today_jst() - parse_date(last)).days < 7:
        return saved
    try:  # まず日経のウエート一覧CSV
        r = requests.get(N225_CSV_URL, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        found = parse_n225_csv(r.content)
        if 200 <= len(found) <= 230:
            state["n225"], state["n225_date"] = found, today_jst().isoformat()
            log.info("日経225の構成銘柄を更新：%d銘柄", len(found))
            return found
    except Exception as e:  # noqa
        log.warning("日経225のCSVを取得できませんでした（%s）", e)
    try:
        r = requests.get(N225_URL, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        html = r.text
        # 「>7203<」のようなコードのセルと、その次の文字（銘柄名）を拾う
        text = re.sub(r"\s+", " ", html)
        found = {}
        for m in re.finditer(r">\s*(\d{3}[0-9A-Z])\s*<", text):
            rest = text[m.end():m.end() + 400]
            nm = re.search(r">\s*([^<>]{1,40}?)\s*<", rest)
            found.setdefault(m.group(1), nm.group(1).strip() if nm else "")
        if 200 <= len(found) <= 230:
            state["n225"], state["n225_date"] = found, today_jst().isoformat()
            log.info("日経225の構成銘柄を更新：%d銘柄", len(found))
            return found
        log.warning("日経225ページの読み取り結果が%d銘柄だったため、前回の一覧を使います", len(found))
    except Exception as e:  # noqa
        log.warning("日経225ページを取得できませんでした（%s）。前回の一覧を使います", e)
    if not saved:
        sys.exit("日経225の銘柄一覧を取得できませんでした。日経のウエート一覧CSV（nikkei_stock_average_weight_jp.csv）を"
                 "kessan_alert.py と同じ場所に置いてください。")
    return saved


# ---------------------------------------------------------------- 保有（Googleフォームの記録から）
def holdings_from_records(records):
    """フォームの回答（1行目が見出し）から、まだ売っていない買いを返す"""
    if not records or len(records) < 2:
        return []
    head = [str(h) for h in records[0]]

    def col(*keys):
        for i, h in enumerate(head):
            if any(k in h for k in keys):
                return i
        return None
    i_ts, i_kind, i_code = col("タイムスタンプ", "Timestamp"), col("区分"), col("コード")
    i_price, i_sh, i_date, i_memo = col("株価"), col("株数"), col("日付"), col("メモ")
    rows = []
    for r in records[1:]:
        g = lambda i: (str(r[i]).strip() if i is not None and i < len(r) and r[i] is not None else "")
        code, kind = g(i_code).upper(), g(i_kind)
        if not code or kind not in ("買い", "売り"):
            continue
        ds = g(i_date) or g(i_ts)
        try:
            d = parse_date(ds[:10])
        except ValueError:
            continue
        rows.append({"kind": kind, "code": code, "date": d, "ts": g(i_ts),
                     "price": num(g(i_price)), "shares": num(g(i_sh)), "memo": g(i_memo)})
    rows.sort(key=lambda x: (x["date"], x["ts"]))
    lots = []
    for r in rows:
        if r["kind"] == "買い":
            lots.append({"code": r["code"], "buy_date": r["date"].isoformat(), "buy_price": r["price"],
                         "shares": r["shares"], "memo": r["memo"]})
            continue
        # 売り：株数があれば古い買いから順に減らす。なければその銘柄を全部売ったとみなす
        remain = r["shares"]
        for lot in lots:
            if lot["code"] != r["code"] or lot.get("sold"):
                continue
            if remain is None or lot["shares"] is None:
                lot["sold"] = r["date"].isoformat()
                continue
            take = min(lot["shares"], remain)
            lot["shares"] -= take
            remain -= take
            if lot["shares"] <= 0:
                lot["sold"] = r["date"].isoformat()
            if remain <= 0:
                break
    return [l for l in lots if not l.get("sold")]


def holding_codes(holdings):
    return {h["code"] for h in holdings}


# ---------------------------------------------------------------- 判定
def is_statement(rec):
    return "FinancialStatements" in rec.get("DocType", "")


def prior_fy_record(history, cur_fy_start):
    """前期末（当期開始日の前日）の通期決算レコード。訂正があれば最新を使う"""
    target = (cur_fy_start - dt.timedelta(days=1)).isoformat()
    cands = [h for h in history
             if h.get("CurPerType") == "FY" and h.get("CurPerEn", "")[:10] == target
             and is_statement(h) and num(h.get("ShEq")) and num(h.get("TA"))]
    if not cands:
        return None
    cands.sort(key=lambda h: (h.get("DiscDate", ""), h.get("DiscTime", "")))
    return cands[-1]


def evaluate(rec, history, rule):
    """1件の決算レコードを判定。dictを返す（passed=True/False、理由など）"""
    per_type = rec.get("CurPerType")
    if per_type not in ANNUAL_FACTOR:
        return None
    factor = ANNUAL_FACTOR[per_type]
    sales, op, np_, eps = (num(rec.get(k)) for k in ("Sales", "OP", "NP", "EPS"))
    res = {"code": code4(rec["Code"]), "disc_date": rec.get("DiscDate", "")[:10],
           "disc_time": rec.get("DiscTime", ""), "period": per_type,
           "period_end": rec.get("CurPerEn", "")[:10], "doc": rec.get("DocType", "")}
    if sales is None or op is None or np_ is None or eps is None or sales <= 0:
        res.update(passed=False, reason="売上・営業利益・純利益・1株益のどれかがない（銀行・保険など）")
        return res

    note = ""
    if per_type == "FY":
        sheq, ta = num(rec.get("ShEq")), num(rec.get("TA"))
        basis = "当期末"
    else:
        fy_start = parse_date(rec["CurFYSt"][:10])
        prior = prior_fy_record(history, fy_start)
        if prior:
            sheq, ta = num(prior.get("ShEq")), num(prior.get("TA"))
            basis = "前期末"
        else:
            sheq, ta = num(rec.get("ShEq")), num(rec.get("TA"))
            basis = "今期末（前期のデータなし）"
            note = "前期末の自己資本が見つからず、今回の決算の自己資本で計算"
    if not sheq or not ta:
        res.update(passed=False, reason="自己資本・総資産がない")
        return res

    roe = np_ * factor / sheq * 100
    opm = op / sales * 100
    eqr = sheq / ta * 100
    ann_eps = eps * factor
    threshold = rule["per"] * ann_eps
    res.update(roe=round(roe, 1), opm=round(opm, 1), eqr=round(eqr, 1), eps=eps,
               ann_eps=round(ann_eps, 2), threshold=round(threshold, 1), equity_basis=basis, note=note)
    fails = []
    if roe < rule["roe"]:
        fails.append(f"ROE {roe:.1f}%")
    if opm < rule["opm"]:
        fails.append(f"営業利益率 {opm:.1f}%")
    if eqr < rule["eqr"]:
        fails.append(f"自己資本比率 {eqr:.1f}%")
    if ann_eps <= 0:
        fails.append("1株益がマイナス")
    res["passed"] = not fails
    res["reason"] = "、".join(fails) + " が基準未満" if fails else ""
    return res


# ---------------------------------------------------------------- 1日分の処理
def check_prices(state, bars, d, held, rule, events):
    """監視銘柄の終値をチェック（決算翌日〜次の決算日まで）"""
    for code, w in list(state["watch"].items()):
        if w.get("status") != "watching":
            continue
        if d <= parse_date(w["disc_date"]) or w.get("checked") == d.isoformat():
            continue
        b = bars.get(code)
        if not b:
            continue
        w["checked"] = d.isoformat()
        close, adj = num(b.get("C")), num(b.get("AdjFactor")) or 1.0
        if adj != 1.0:  # 分割・併合があれば基準株価も合わせる
            w["threshold"] = round(w["threshold"] * adj, 2)
            w["split_note"] = (w.get("split_note", "") + f" {d.isoformat()}に株式分割等（係数{adj}）").strip()
        if close is None:
            continue
        w["last_close"], w["last_date"] = close, d.isoformat()
        if close <= w["threshold"]:
            w["status"] = "signaled"
            w["signal_date"], w["signal_close"] = d.isoformat(), close
            per = close / (w["threshold"] / rule["per"])
            events["buy"].append({**w, "per_now": round(per, 1), "held": code in held})


def process_fins(state, api, recs, n225, names, rule, events, quiet=False):
    """決算短信を判定し、監視リストを更新"""
    by_code = {}
    seen = set(state.setdefault("seen", []))
    for r in recs:
        c = code4(r.get("Code", ""))
        if f"{r.get('DiscNo', '')}-{c}" in seen:
            continue
        if c in n225 and is_statement(r) and r.get("CurPerType") in ANNUAL_FACTOR:
            prev = by_code.get(c)  # 同じ日に訂正などが複数あれば最後のもの
            if not prev or (r.get("DiscDate", ""), r.get("DiscTime", ""), r.get("DiscNo", "")) >= \
                    (prev.get("DiscDate", ""), prev.get("DiscTime", ""), prev.get("DiscNo", "")):
                by_code[c] = r
    for c, r in sorted(by_code.items()):
        state["seen"].append(f"{r.get('DiscNo', '')}-{c}")
        history = api.fins_by_code(c) if r.get("CurPerType") != "FY" else []
        res = evaluate(r, history, rule)
        if res is None:
            continue
        res["name"] = names.get(c) or n225.get(c, "")
        old = state["watch"].get(c)
        if res["passed"]:
            res["status"] = "watching"
            state["watch"][c] = res
            if not quiet:
                events["new_watch"].append(res)
        else:
            if old and old.get("status") == "watching" and not quiet:
                events["removed"].append(res)
            state["watch"].pop(c, None)
            if not quiet:
                events["failed"].append(res)


def expire_watch(state, d, rule):
    for c, w in list(state["watch"].items()):
        if (d - parse_date(w["disc_date"])).days > rule["max_watch_days"]:
            state["watch"].pop(c)


def sell_reminders(holdings, d, rule, events, names):
    for h in holdings:
        sell = month_end_after(parse_date(h["buy_date"]), rule["hold_months"])
        if d > sell or (sell - d).days <= 7:
            events["sell"].append({**h, "name": names.get(h["code"], ""), "sell_date": sell.isoformat(),
                                   "overdue": d > sell})


def new_events():
    return {"buy": [], "new_watch": [], "removed": [], "failed": [], "sell": []}


def run_day(api, state, d, n225, names, rule, holdings):
    events = new_events()
    held = holding_codes(holdings)
    bars = {code4(b["Code"]): b for b in api.bars_by_date(d)}
    if bars:
        check_prices(state, bars, d, held, rule, events)
        state["last_bars"] = {c: num(b.get("C")) for c, b in bars.items()
                              if c in state["watch"] or c in held}
    # 前営業日の分も読み直す（18時以降の開示や、24時30分の確報で入った分を拾う）
    prev = d - dt.timedelta(days=1)
    while prev.weekday() >= 5:
        prev -= dt.timedelta(days=1)
    recs = api.fins_by_date(prev) + api.fins_by_date(d)
    process_fins(state, api, recs, n225, names, rule, events)
    if bars:
        check_prices(state, bars, d, held, rule, events)
    for e in events["new_watch"]:
        b = bars.get(e["code"])
        if b and num(b.get("C")):
            e["last_close"] = num(b["C"])
            e["per_now"] = round(e["last_close"] / (e["threshold"] / rule["per"]), 1)
    expire_watch(state, d, rule)
    sell_reminders(holdings, d, rule, events, names)
    state["last_run"] = d.isoformat()
    state["seen"] = state.get("seen", [])[-1500:]
    return events


# ---------------------------------------------------------------- 通知文
def yen(v):
    return f"{v:,.0f}" if abs(v) >= 100 else f"{v:,.2f}"


def ptype(p):
    return {"FY": "通期", "1Q": "1Q", "2Q": "上期", "3Q": "3Q"}.get(p, p)


def form_link(links, kind, code):
    """銘柄コードと区分が入った記録用リンク"""
    t = links.get("prefill")
    if not t:
        return links.get("form_url", "")
    url = re.sub(r"(entry\.\d+=)9999", r"\g<1>" + urllib.parse.quote(code), t)
    if kind == "売り":
        url = url.replace(urllib.parse.quote("買い"), urllib.parse.quote("売り"))
    return url


def build_message(d, events, state, rule, links):
    L = []
    if events["buy"]:
        L.append(f"■ 買いサイン（終値がPER{rule['per']:.0f}倍以下）")
        for e in events["buy"]:
            tag = "（保有中）" if e["held"] else ""
            L.append(f"・{e['code']} {e['name']}{tag}")
            L.append(f"   終値 {yen(e['signal_close'])}円 ≦ 基準 {yen(e['threshold'])}円（PER {e['per_now']}倍）")
            L.append(f"   決算 {e['disc_date']} {ptype(e['period'])}：ROE {e['roe']}%／営業利益率 {e['opm']}%／自己資本比率 {e['eqr']}%")
            if e.get("split_note"):
                L.append(f"   ※{e['split_note']}")
            if e.get("note"):
                L.append(f"   ※{e['note']}")
            L.append(f"   買ったら記録 → {form_link(links, '買い', e['code'])}")
        L.append("")
    if events["new_watch"]:
        L.append("■ 新しく監視に入った銘柄（3条件合格）")
        for e in events["new_watch"]:
            per = f"、終値 {yen(e['last_close'])}円（PER {e['per_now']}倍）" if e.get("last_close") else ""
            L.append(f"・{e['code']} {e['name']}：{ptype(e['period'])} ROE {e['roe']}%／営業利益率 {e['opm']}%／自己資本比率 {e['eqr']}%")
            L.append(f"   PER{rule['per']:.0f}倍の株価 {yen(e['threshold'])}円{per}")
            if e.get("note"):
                L.append(f"   ※{e['note']}")
        L.append("")
    if events["removed"]:
        L.append("■ 監視から外れた銘柄（新しい決算で不合格）")
        for e in events["removed"]:
            L.append(f"・{e['code']} {e['name']}：{e['reason']}")
        L.append("")
    if events["sell"]:
        L.append(f"■ 売り予定（買った月の{rule['hold_months']}か月後の月末）")
        for e in events["sell"]:
            mark = "売り予定日を過ぎています" if e["overdue"] else "まもなく"
            L.append(f"・{e['code']} {e['name']}：{e['buy_date']} 買い → 売り予定 {e['sell_date']}（{mark}）")
            L.append(f"   売ったら記録 → {form_link(links, '売り', e['code'])}")
        L.append("")
    if events["failed"]:
        L.append("（参考）決算で不合格：" + "、".join(f"{e['code']} {e['name']}" for e in events["failed"]))
        L.append("")
    return "\n".join(L)


def has_news(events):
    return any(events[k] for k in ("buy", "new_watch", "removed", "sell"))


def footer(state, links):
    n = sum(1 for w in state["watch"].values() if w.get("status") == "watching")
    L = [f"監視中：{n}銘柄（一覧はスプレッドシートの「監視中」）"]
    if links.get("sheet_url"):
        L.append(links["sheet_url"])
    if links.get("form_url"):
        L.append(f"売買の記録フォーム：{links['form_url']}")
    return "\n".join(L)


def sheet_rows(state, holdings, names, rule):
    """スプレッドシートの「監視中」「保有中」に書く表"""
    last = state.get("last_bars", {})
    held = holding_codes(holdings)
    watch = [["コード", "銘柄", "決算日", "決算", "ROE%", "営業利益率%", "自己資本比率%",
              "PER15倍の株価", "最新終値", "基準まで%", "状態", "保有中"]]
    ws = sorted(state["watch"].values(), key=lambda w: (w.get("status") != "watching",
                (w.get("last_close") or 9e9) / w["threshold"]))
    for w in ws:
        lc = w.get("last_close") or ""
        gap = round(lc / w["threshold"] * 100 - 100, 1) if lc else ""
        stt = "監視中" if w["status"] == "watching" else f"買いサイン済（{w.get('signal_date', '')}）"
        watch.append([w["code"], w.get("name", ""), w["disc_date"], ptype(w["period"]), w["roe"], w["opm"],
                      w["eqr"], round(w["threshold"], 1), lc, gap, stt, "保有中" if w["code"] in held else ""])
    hold = [["コード", "銘柄", "買った日", "買値", "株数", "売り予定日", "最新終値", "損益%", "メモ"]]
    for h in sorted(holdings, key=lambda h: h["buy_date"]):
        lc = last.get(h["code"]) or ""
        pl = round(lc / h["buy_price"] * 100 - 100, 1) if lc and h.get("buy_price") else ""
        hold.append([h["code"], names.get(h["code"], ""), h["buy_date"], h.get("buy_price") or "",
                     h.get("shares") or "", month_end_after(parse_date(h["buy_date"]), rule["hold_months"]).isoformat(),
                     lc, pl, h.get("memo", "")])
    return watch, hold


def log_rows(d, events):
    rows = []
    for e in events["buy"]:
        rows.append([d.isoformat(), "買いサイン" + ("（保有中）" if e["held"] else ""), e["code"], e["name"],
                     f"終値{yen(e['signal_close'])} ≦ 基準{yen(e['threshold'])}（PER{e['per_now']}）"])
    for e in events["new_watch"]:
        rows.append([d.isoformat(), "監視に追加", e["code"], e["name"],
                     f"{ptype(e['period'])} ROE{e['roe']}% 営業利益率{e['opm']}% 自己資本比率{e['eqr']}% 基準{yen(e['threshold'])}"])
    for e in events["removed"]:
        rows.append([d.isoformat(), "監視から外す", e["code"], e["name"], e["reason"]])
    return rows


# ---------------------------------------------------------------- Google（フォーム・スプレッドシート）
class GoogleStore:
    def __init__(self, url, secret):
        self.url, self.secret = url, secret

    def load(self):
        r = requests.get(self.url, params={"secret": self.secret}, timeout=120)
        r.raise_for_status()
        js = r.json()
        if not js.get("ok"):
            raise RuntimeError(f"スプレッドシートを読めません：{js.get('error')}")
        return js

    def save(self, **payload):
        payload["secret"] = self.secret
        r = requests.post(self.url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                          headers={"Content-Type": "application/json"}, timeout=120)
        r.raise_for_status()
        js = r.json()
        if not js.get("ok"):
            raise RuntimeError(f"スプレッドシートに書けません：{js.get('error')}")


def load_all(store):
    js = store.load()
    state = json.loads(js["state"]) if js.get("state") else {}
    for k, v in (("watch", {}), ("seen", []), ("last_run", None)):
        state.setdefault(k, v)
    links = {k: js.get(k) for k in ("prefill", "form_url", "sheet_url")}
    return state, holdings_from_records(js.get("records", [])), links


def save_all(store, state, holdings, names, rule, logs=None, mail=None):
    DATA_DIR.mkdir(exist_ok=True)
    STATE_BACKUP.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    watch, hold = sheet_rows(state, holdings, names, rule)
    store.save(state=json.dumps(state, ensure_ascii=False, separators=(",", ":")),
               watch=watch, holdings=hold, logs=logs or [], mail=mail)


# ---------------------------------------------------------------- 通知
def send(st, store, subject, body, state, holdings, names, rule, logs):
    """Gmail（Googleから送信）はスプレッドシート保存と同時に送る"""
    methods = [m.strip().lower() for m in st.get("notify", "method", "gmail").split(",") if m.strip()]
    mail = {"subject": subject, "body": body} if (body and "gmail" in methods) else None
    save_all(store, state, holdings, names, rule, logs, mail)
    if not body:
        return
    for m in methods:
        try:
            if m == "gmail":
                pass
            elif m == "discord":
                text = f"**{subject}**\n{body}"
                for i in range(0, len(text), 1900):
                    requests.post(st.need("discord", "webhook_url"), json={"content": text[i:i + 1900]},
                                  timeout=30).raise_for_status()
            elif m == "line":
                requests.post("https://api.line.me/v2/bot/message/push", timeout=30,
                              headers={"Authorization": f"Bearer {st.need('line', 'channel_access_token')}"},
                              json={"to": st.need("line", "user_id"),
                                    "messages": [{"type": "text", "text": f"{subject}\n{body}"[:4900]}]}
                              ).raise_for_status()
            else:
                print(f"{subject}\n{body}")
            log.info("通知しました（%s）", m)
        except Exception as e:  # noqa
            log.error("通知に失敗しました（%s）：%s", m, e)


# ---------------------------------------------------------------- コマンド
def get_names(api):
    try:
        return {code4(m["Code"]): m.get("CoName", "") for m in api.master()}
    except Exception as e:  # noqa
        log.warning("銘柄名を取得できませんでした：%s", e)
        return {}


def setup_common(st):
    rule = rule_values(st)
    api = JQuants(st.need("jquants", "api_key"))
    store = GoogleStore(st.need("google", "gas_url"), st.need("google", "gas_secret"))
    state, holdings, links = load_all(store)
    return rule, api, store, state, holdings, links


def cmd_daily(st, args):
    rule, api, store, state, holdings, links = setup_common(st)
    if not state.get("last_run") and not args.date:
        sys.exit("監視リストがまだありません。先に init を実行してください。")
    n225 = update_n225(state)
    names = get_names(api)
    end = parse_date(args.date) if args.date else today_jst()
    start = end
    if state.get("last_run") and not args.date:
        # 前回から間が空いていたら、その日数分さかのぼって処理（最大14日）
        start = max(min(end, parse_date(state["last_run"]) + dt.timedelta(days=1)), end - dt.timedelta(days=14))
    parts, logs, nbuy = [], [], 0
    d = start
    while d <= end:
        if d.weekday() < 5:
            ev = run_day(api, state, d, n225, names, rule, holdings)
            log.info("%s 処理：買いサイン%d、新規監視%d", d, len(ev["buy"]), len(ev["new_watch"]))
            logs += log_rows(d, ev)
            nbuy += len(ev["buy"])
            if has_news(ev):
                parts.append(f"【{d:%m/%d}】\n" + build_message(d, ev, state, rule, links))
        d += dt.timedelta(days=1)
    body = ""
    if parts or st.get("notify", "notify_when_empty", "false").lower() == "true":
        body = ("\n".join(parts) if parts else "今日は該当なし\n") + "\n" + footer(state, links)
    subject = f"決算スクリーニング {end:%m/%d}" + (f"：買いサイン{nbuy}件" if nbuy else "")
    send(st, store, subject, body, state, holdings, names, rule, logs)
    if args.verbose and not parts:
        print("通知する内容はありませんでした")


def cmd_init(st, args):
    """過去N日分の決算から監視リストを作る（初回だけ）"""
    rule, api, store, _, holdings, links = setup_common(st)
    state = {"watch": {}, "last_run": None, "seen": []}
    n225 = update_n225(state)
    names = get_names(api)
    end = today_jst() - dt.timedelta(days=1)
    d = end - dt.timedelta(days=args.days)
    print(f"{d}〜{end} の決算を読み込みます（数分かかります）")
    while d <= end:
        if d.weekday() < 5:
            process_fins(state, api, api.fins_by_date(d), n225, names, rule, new_events(), quiet=True)
        d += dt.timedelta(days=1)
    expire_watch(state, end, rule)
    for c, w in state["watch"].items():  # 決算翌日〜昨日に買いサインが出ていたか
        s = parse_date(w["disc_date"]) + dt.timedelta(days=1)
        if s > end:
            continue
        for b in sorted(api.bars_by_code(c, s, end), key=lambda b: b["Date"]):
            adj = num(b.get("AdjFactor")) or 1.0
            if adj != 1.0:
                w["threshold"] = round(w["threshold"] * adj, 2)
            close = num(b.get("C"))
            if close is None:
                continue
            w["last_close"], w["last_date"] = close, b["Date"][:10]
            if close <= w["threshold"]:
                w["status"], w["signal_date"], w["signal_close"] = "signaled", b["Date"][:10], close
                break
    state["last_run"] = end.isoformat()
    state["last_bars"] = {c: w.get("last_close") for c, w in state["watch"].items() if w.get("last_close")}
    watching = [w for w in state["watch"].values() if w["status"] == "watching"]
    signaled = [w for w in state["watch"].values() if w["status"] == "signaled"]
    L = [f"監視リストを作りました（{args.days}日分の決算から）", ""]
    L.append(f"■ すでに買いサインが出た銘柄（{len(signaled)}）")
    for w in signaled:
        L.append(f"・{w['code']} {w['name']}：{w['signal_date']} 終値 {yen(w['signal_close'])}円 ≦ 基準 {yen(w['threshold'])}円")
    L.append("")
    L.append(f"■ 監視中（{len(watching)}）")
    for w in watching:
        gap = f"（基準まで {w['last_close'] / w['threshold'] * 100 - 100:+.1f}%）" if w.get("last_close") else ""
        L.append(f"・{w['code']} {w['name']}：{w['disc_date']} {ptype(w['period'])} ROE {w['roe']}%／"
                 f"営業利益率 {w['opm']}%／自己資本比率 {w['eqr']}%、基準 {yen(w['threshold'])}円{gap}")
    L += ["", footer(state, links)]
    body = "\n".join(L)
    print(body)
    send(st, store, "決算スクリーニング：監視リストを作りました", body, state, holdings, names, rule, [])


def cmd_test(st, args):
    rule = rule_values(st)
    store = GoogleStore(st.need("google", "gas_url"), st.need("google", "gas_secret"))
    state, holdings, links = load_all(store)
    print(f"スプレッドシートに接続できました。保有中：{len(holdings)}件")
    for h in holdings:
        print(f"  {h['code']} {h['buy_date']} 買値{h.get('buy_price')} 株数{h.get('shares')}")
    if st.get("jquants", "api_key"):
        api = JQuants(st.get("jquants", "api_key"))
        d = today_jst() - dt.timedelta(days=1)
        while d.weekday() >= 5:
            d -= dt.timedelta(days=1)
        print(f"J-Quantsに接続できました。{d} の株価 {len(api.bars_by_date(d))}件")
    body = "この通知が届けば設定は正しくできています。\n\n" + footer(state, links) + \
        f"\n\n記録用リンクの例（7203を買った）：{form_link(links, '買い', '7203')}"
    send(st, store, "決算スクリーニング：通知テスト", body, state, holdings, {}, rule, [])


def main():
    DATA_DIR.mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8"), logging.StreamHandler()])
    p = argparse.ArgumentParser(description="決算スクリーニング通知（日経225）")
    sp = p.add_subparsers(dest="cmd", required=True)
    a = sp.add_parser("daily", help="毎日の処理（決算チェック・PERチェック・通知）")
    a.add_argument("--date", help="処理する日（YYYY-MM-DD）。省略時は今日")
    a.add_argument("--verbose", action="store_true")
    a = sp.add_parser("init", help="初回：過去の決算から監視リストを作る")
    a.add_argument("--days", type=int, default=100)
    sp.add_parser("test", help="接続と通知のテスト")
    args = p.parse_args()
    st = Settings()
    {"daily": cmd_daily, "init": cmd_init, "test": cmd_test}[args.cmd](st, args)


if __name__ == "__main__":
    main()
