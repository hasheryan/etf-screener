# -*- coding: utf-8 -*-
"""数据源层：启动时字段探测日志、请求限速/重试、akshare 接口封装与缺失字段降级。

缺失字段一律按需求降级为 None / 空 DataFrame，绝不抛错退出。
"""
from __future__ import annotations

import datetime as dt
import re
import threading
import time
from typing import Any, Callable

import pandas as pd

from config import (MAX_RETRIES, REQUEST_INTERVAL, RETRY_BASE_DELAY,
                    REQUEST_TIMEOUT)
import akshare as ak

_LAST_CALL = 0.0
_RATE_LOCK = threading.Lock()
# 内存日志缓冲（云端不写本地文件；Cloud 控制台可看 stdout，界面可读取最近日志）
_LOG_BUFFER: list[str] = []
_LOG_LOCK = threading.Lock()


def log(msg: str) -> None:
    """输出到 stdout（Streamlit Cloud 日志）+ 进程内存缓冲，不落任何本地文件。"""
    line = f"[{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with _LOG_LOCK:
        _LOG_BUFFER.append(line)
        if len(_LOG_BUFFER) > 500:
            del _LOG_BUFFER[:-500]


def get_logs(limit: int = 60) -> list[str]:
    with _LOG_LOCK:
        return list(_LOG_BUFFER[-limit:])


def _throttle() -> None:
    global _LAST_CALL
    with _RATE_LOCK:
        gap = time.time() - _LAST_CALL
        if gap < REQUEST_INTERVAL:
            time.sleep(REQUEST_INTERVAL - gap)
        _LAST_CALL = time.time()


def limited_call(name: str, fn: Callable, *args, **kwargs) -> tuple[Any, str | None]:
    """限速 + 失败重试 3 次 + 跳过并记录（需求七.3）。返回 (结果, 错误文本)。"""
    last_err = ""
    for attempt in range(1, MAX_RETRIES + 1):
        _throttle()
        try:
            return fn(*args, **kwargs), None
        except Exception as exc:  # noqa: BLE001
            last_err = f"{type(exc).__name__}: {str(exc)[:160]}"
            if attempt < MAX_RETRIES:
                delay = RETRY_BASE_DELAY * (2 ** (attempt - 1))
                log(f"[重试] {name} 第{attempt}次失败({last_err})，{delay:.0f}s 后重试")
                time.sleep(delay)
    log(f"[跳过并记录] {name} 连续{MAX_RETRIES}次失败，跳过：{last_err}")
    return None, last_err


# ---------------------------------------------------------------------------
# 字段探测
# ---------------------------------------------------------------------------
def _probe_table(tag: str, df, wanted: list[str]) -> dict:
    """输出单个接口的字段探测日志，返回 {ok, rows, cols, found, missing}。"""
    if df is None or not hasattr(df, "columns"):
        log(f"[字段探测] {tag}: 接口不可用/返回为空 -> 相关字段降级为缺失")
        return {"ok": False, "rows": 0, "cols": [], "found": [], "missing": wanted}
    cols = [str(c) for c in df.columns]
    found = [w for w in wanted if w in cols]
    missing = [w for w in wanted if w not in cols]
    log(f"[字段探测] {tag}: {len(df)}行, 字段={cols}")
    log(f"[字段探测]   -> 命中={found} 缺失={missing}")
    return {"ok": True, "rows": len(df), "cols": cols, "found": found, "missing": missing}


def probe_fields(raw: dict[str, pd.DataFrame | None]) -> dict:
    """启动时先输出字段探测日志（需求二.1 / 八.5）。"""
    log("=" * 72)
    log("[启动] 字段探测开始（缺失字段按需求降级，不报错退出）")
    res = {}
    res["nav_em"] = _probe_table(
        "fund_exchange_nav_em(全市场场内基金净值/折溢价率)", raw.get("nav_em"),
        ["基金代码", "基金简称", "类型", "市价", "折价率"])
    # 动态列名中的单位净值与净值日期
    nav_cols = res["nav_em"]["cols"]
    nav_dates = sorted({m.group(1) for c in nav_cols
                        if (m := re.match(r"(\d{4}-\d{2}-\d{2})-单位净值$", c))})
    log(f"[字段探测]   单位净值日期列={nav_dates or '缺失'} -> 折溢价率与单位净值取同一交易日")
    res["nav_dates"] = nav_dates

    res["spot_ths"] = _probe_table(
        "fund_etf_spot_ths(同花顺ETF列表/基金类型)", raw.get("spot_ths"),
        ["基金代码", "基金名称", "基金类型", "最新-单位净值", "最新-交易日"])

    res["sse"] = _probe_table(
        "fund_etf_scale_sse(上交所ETF份额/日期)", raw.get("sse"),
        ["基金代码", "基金简称", "ETF类型", "统计日期", "基金份额"])

    res["szse"] = _probe_table(
        "fund_etf_scale_szse(深交所ETF份额/上市日期/投资类别)", raw.get("szse"),
        ["基金代码", "基金简称", "基金类别", "投资类别", "上市日期", "基金份额", "净值"])

    res["sina"] = _probe_table(
        "fund_etf_category_sina(ETF基金)(初筛成交额/最新价)", raw.get("sina"),
        ["代码", "名称", "最新价", "成交额"])

    res["hist"] = _probe_table(
        "fund_etf_hist_em(adjust=hfq)(后复权日线样本)", raw.get("hist"),
        ["日期", "开盘", "收盘", "最高", "最低", "成交额"])

    # 跟踪指数字段：所有源都没有可靠的 跟踪指数代码/名称 字段 -> 明确降级
    has_index_field = any(
        any(k in c for k in ("跟踪指数", "标的指数", "指数代码"))
        for r in res.values() if isinstance(r, dict) for c in r.get("cols", [])
    )
    if not has_index_field:
        log("[字段探测] 跟踪指数代码/名称字段: 缺失 -> 不按名称硬猜，未去重")
        log("[后台] 跟踪指数字段缺失，未去重")
    res["tracking_index_available"] = has_index_field

    # 降级汇总
    downgrades = []
    if "基金份额" not in res["sse"]["found"] and "基金份额" not in res["szse"]["found"]:
        downgrades.append("份额字段缺失 -> 近20日份额变化统一灰标签【数据不足】")
    if not nav_dates:
        downgrades.append("单位净值日期列缺失 -> 折溢价率统一灰标签【数据不足】")
    if "上市日期" not in res["szse"]["found"]:
        downgrades.append("上市日期字段仅深市可用 -> 上交所回退到最早日线日期")
    if not res["hist"]["ok"]:
        downgrades.append("后复权日线样本失败 -> 逐只拉取仍会重试，失败则跳过并记录")
    for d in downgrades:
        log(f"[字段探测] 降级说明: {d}")
    log("[启动] 字段探测结束")
    log("=" * 72)
    return res


# ---------------------------------------------------------------------------
# 接口封装
# ---------------------------------------------------------------------------
def _norm_code(x) -> str:
    s = str(x).strip()
    s = re.sub(r"^(sh|sz|SH|SZ)", "", s)
    return s.zfill(6) if s.isdigit() else s


def _num(x) -> float | None:
    try:
        if x is None or (isinstance(x, float) and pd.isna(x)):
            return None
        s = str(x).replace("%", "").replace(",", "").strip()
        if s in ("", "-", "--", "nan", "None"):
            return None
        return float(s)
    except Exception:  # noqa: BLE001
        return None


def fetch_raw_sources() -> dict[str, pd.DataFrame | None]:
    """一次性拉取全部列表级接口（这些接口是全市场批量，不是逐只拉历史）。

    上交所份额接口必须显式传入最新交易日，否则其默认参数是历史旧快照。
    """
    out = {}
    calls = [
        ("nav_em", ak.fund_exchange_nav_em, ()),
        ("spot_ths", ak.fund_etf_spot_ths, ()),
        ("szse", ak.fund_etf_scale_szse, ()),
        ("sina", ak.fund_etf_category_sina, ("ETF基金",)),
        ("hist", ak.fund_etf_hist_em,
         ("510300", "daily", "20261101", "20500101", "hfq")),
    ]
    for key, fn, args in calls:
        df, err = limited_call(f"列表接口 {key}", fn, *args)
        out[key] = df if isinstance(df, pd.DataFrame) else None

    # 最新可得交易日：东财净值列名日期最可靠，其次同花顺「最新-交易日」众数；不得晚于今天
    market_date = None
    nav = out.get("nav_em")
    if isinstance(nav, pd.DataFrame):
        dates = sorted({c[:10] for c in map(str, nav.columns)
                        if re.match(r"\d{4}-\d{2}-\d{2}-单位净值$", c)})
        market_date = dates[-1] if dates else None
    if market_date is None:
        ths = out.get("spot_ths")
        if isinstance(ths, pd.DataFrame) and "最新-交易日" in ths.columns:
            vals = [str(x)[:10] for x in ths["最新-交易日"].dropna().tolist()]
            vals = [v for v in vals if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v)]
            if vals:
                market_date = max(set(vals), key=vals.count)
    if market_date is None or market_date > dt.date.today().isoformat():
        market_date = dt.date.today().isoformat()
    out["_market_date"] = market_date

    # 上交所份额接口对非交易日返回空表，逐个回退到最近可得交易日
    sse_df = None
    for shift in range(0, 4):
        d = (dt.date.fromisoformat(market_date) - dt.timedelta(days=shift)).isoformat()
        df, err = limited_call(f"列表接口 sse({d})", ak.fund_etf_scale_sse, d.replace("-", ""))
        if isinstance(df, pd.DataFrame) and "基金份额" in df.columns:
            sse_df = df
            break
    out["sse"] = sse_df
    if sse_df is None:
        log("[降级] 上交所份额接口无可用日期 -> 上交所 ETF 份额字段缺失，标签灰色【数据不足】")
    else:
        log(f"[列表] 最新可得交易日={market_date}，上交所份额按该日期拉取（份额数据截至上一交易日）")
    return out


def build_universe(raw: dict[str, pd.DataFrame | None]) -> tuple[pd.DataFrame, list[tuple[str, str, float]]]:
    """合并多源为全市场 ETF 列表快照；缺失字段留空（降级），不报错。"""
    nav = raw.get("nav_em")
    ths = raw.get("spot_ths")
    sse = raw.get("sse")
    szse = raw.get("szse")
    sina = raw.get("sina")

    # 代码全集只取明确的 ETF 分类源；净值/同花顺列表仅作元数据补充，避免混入 LOF/封闭式基金
    codes: set[str] = set()
    for df, col in [(sina, "代码"), (sse, "基金代码"), (szse, "基金代码")]:
        if isinstance(df, pd.DataFrame) and col in df.columns:
            codes.update(_norm_code(v) for v in df[col].astype(str))
    codes = {c for c in codes if re.fullmatch(r"\d{6}", c)}
    log(f"[列表] 多源合并后全市场ETF代码数={len(codes)}")

    rows = []
    # 预建索引
    nav_idx = {}
    if isinstance(nav, pd.DataFrame) and "基金代码" in nav.columns:
        nav_cols = [str(c) for c in nav.columns]
        nav_date_cols = sorted([c for c in nav_cols if re.match(r"\d{4}-\d{2}-\d{2}-单位净值$", c)])
        latest_nav_col = nav_date_cols[-1] if nav_date_cols else None
        nav_date = latest_nav_col[:10] if latest_nav_col else None
        for r in nav.to_dict("records"):
            nav_idx[_norm_code(r["基金代码"])] = {
                "name": r.get("基金简称"),
                "fund_type": r.get("类型"),
                "nav": _num(r.get(latest_nav_col)) if latest_nav_col else None,
                "nav_date": nav_date,
                "premium": _num(r.get("折价率")),
                "premium_date": nav_date,
                "market_price": _num(r.get("市价")),
            }
    ths_idx = {}
    if isinstance(ths, pd.DataFrame) and "基金代码" in ths.columns:
        for r in ths.to_dict("records"):
            ths_idx[_norm_code(r["基金代码"])] = {
                "name": r.get("基金名称"),
                "fund_type": r.get("基金类型"),
                "ths_nav": _num(r.get("最新-单位净值")),
                "ths_date": r.get("最新-交易日"),
            }
    sse_idx = {}
    if isinstance(sse, pd.DataFrame) and "基金代码" in sse.columns:
        for r in sse.to_dict("records"):
            sse_idx[_norm_code(r["基金代码"])] = {
                "share": _num(r.get("基金份额")),
                "share_date": r.get("统计日期"),
                "etf_type": r.get("ETF类型"),
                "name": r.get("基金简称"),
            }
    szse_idx = {}
    if isinstance(szse, pd.DataFrame) and "基金代码" in szse.columns:
        for r in szse.to_dict("records"):
            szse_idx[_norm_code(r["基金代码"])] = {
                "share": _num(r.get("基金份额")),
                "list_date": r.get("上市日期"),
                "invest_type": r.get("投资类别"),
                "name": r.get("基金简称"),
                "nav": _num(r.get("净值")),
            }
    sina_idx = {}
    if isinstance(sina, pd.DataFrame) and "代码" in sina.columns:
        for r in sina.to_dict("records"):
            amt = _num(r.get("成交额"))
            # 盘前/未开盘时成交额全为 0，按字段缺失降级，不当作"成交额过小"剔除
            if amt is not None and amt <= 0:
                amt = None
            sina_idx[_norm_code(r["代码"])] = {
                "name": r.get("名称"),
                "spot_amount": amt,
                "spot_price": _num(r.get("最新价")),
            }

    # 同花顺「最新-交易日」偶有非交易日/未来值，净值日期统一以东财净值列名为准做上限
    _nav_base = None
    if isinstance(nav, pd.DataFrame):
        _dcols = sorted([c for c in map(str, nav.columns)
                         if re.match(r"\d{4}-\d{2}-\d{2}-单位净值$", c)])
        _nav_base = _dcols[-1][:10] if _dcols else None

    for code in sorted(codes):
        n = nav_idx.get(code, {})
        t = ths_idx.get(code, {})
        e = sse_idx.get(code, {})
        z = szse_idx.get(code, {})
        s = sina_idx.get(code, {})
        name = n.get("name") or t.get("name") or s.get("name") or z.get("name") or e.get("name")
        share = e.get("share") if e.get("share") is not None else z.get("share")
        share_date = e.get("share_date")
        nav_v = n.get("nav") if n.get("nav") is not None else (z.get("nav") or t.get("ths_nav"))
        scale = (share * nav_v / 1e8) if (share is not None and nav_v is not None) else None
        ths_date = t.get("ths_date")
        if ths_date and _nav_base and str(ths_date)[:10] > _nav_base:
            ths_date = None
        rows.append({
            "code": code,
            "name": name,
            "fund_type": n.get("fund_type") or t.get("fund_type"),
            "invest_type": z.get("invest_type") or e.get("etf_type"),
            "list_date": z.get("list_date"),
            "tracking_index": None,       # 无可靠字段 -> 不硬猜
            "scale_yi": scale,
            "nav": nav_v,
            "nav_date": n.get("nav_date") or ths_date,
            "premium": n.get("premium"),
            "premium_date": n.get("premium_date"),
            "market_price": n.get("market_price") or s.get("spot_price"),
            "spot_amount": s.get("spot_amount"),
        })
    df = pd.DataFrame(rows)
    # 份额快照（最新一次），日期统一按接口可得的日期，缺失则用净值日期
    snap = []
    snap_date = None
    if isinstance(sse, pd.DataFrame) and "统计日期" in sse.columns and len(sse):
        snap_date = str(sse["统计日期"].iloc[0])
    if snap_date is None and isinstance(nav, pd.DataFrame):
        cols = [str(c) for c in nav.columns]
        dates = sorted({c[:10] for c in cols if re.match(r"\d{4}-\d{2}-\d{2}-单位净值$", c)})
        snap_date = dates[-1] if dates else None
    # 由各源索引构造份额快照（最新一次份额，日频/T-1）
    for code in sorted(codes):
        e = sse_idx.get(code, {})
        z = szse_idx.get(code, {})
        share = e.get("share") if e.get("share") is not None else z.get("share")
        if share is not None and snap_date:
            snap.append((code, str(snap_date)[:10], float(share)))
    log(f"[列表] 份额快照写入 {len(snap)} 条, 份额日期={snap_date}（份额数据截至上一交易日）")
    return df, snap


# 东财 push2 行情接口被 IP 限流时的熔断与降级（需求七.3 防限流、二.1 缺失字段降级）
_EM_STATE = {"fail_streak": 0, "broken": False, "probe_counter": 0, "fell_back": 0}
_SINA_RAW_CACHE: dict[str, tuple[float, str]] = {}
_DAILY_COLS = ["date", "open", "close", "high", "low", "amount", "raw_close", "raw_date"]


def _empty_daily() -> pd.DataFrame:
    """接口成功但没有新增交易日数据（非失败）。"""
    return pd.DataFrame(columns=_DAILY_COLS)


def _em_available(code: str) -> bool:
    if not _EM_STATE["broken"]:
        return True
    _EM_STATE["probe_counter"] += 1
    if _EM_STATE["probe_counter"] % 25 == 0:
        return True  # 周期性探测东财是否恢复
    return False


def _em_fail() -> None:
    _EM_STATE["fail_streak"] += 1
    if _EM_STATE["fail_streak"] >= 3 and not _EM_STATE["broken"]:
        _EM_STATE["broken"] = True
        log("[降级] 东财后复权日线连续失败，触发限流熔断：改用新浪日线+累计分红构造后复权价")


def _em_ok() -> None:
    _EM_STATE["fail_streak"] = 0
    if _EM_STATE["broken"]:
        _EM_STATE["broken"] = False
        log("[恢复] 东财后复权日线接口恢复")


def _sina_symbol(code: str) -> str:
    return ("sh" if code.startswith("5") else "sz") + code


def fetch_hist_hfq_sina(code: str, start_date: str) -> pd.DataFrame | None:
    """稳定免费接口降级源：新浪不复权日线 + 累计分红 -> 后复权价格。

    后复权口径 = 不复权价 + 截至该日累计分红 u(t)，与东财 fqt=2 后复权一致
    （实测 510300 2024-01-02: 3.453+0.600=4.053，成交额一致）。
    """
    sym = _sina_symbol(code)
    df, err = limited_call(f"新浪日线 {code}", ak.fund_etf_hist_sina, sym)
    if df is None:
        return None
    if df.empty:
        return _empty_daily()
    need = ["date", "open", "high", "low", "close", "amount"]
    if not all(c in df.columns for c in need):
        return None
    fac, _ = limited_call(f"新浪累计分红 {code}", ak.fund_etf_dividend_sina, sym)
    out = df[need].copy()
    out["date"] = out["date"].astype(str).str[:10]
    for c in ["open", "high", "low", "close", "amount"]:
        out[c] = pd.to_numeric(out[c], errors="coerce")

    # u(t) = 截至该交易日最后一次除息的累计分红；无分红记录则 0
    u = pd.Series(0.0, index=out.index)
    if isinstance(fac, pd.DataFrame) and not fac.empty and "日期" in fac.columns:
        f = fac.copy()
        f["日期"] = f["日期"].astype(str).str[:10]
        f["累计分红"] = pd.to_numeric(f["累计分红"], errors="coerce")
        f = f.dropna(subset=["累计分红"]).sort_values("日期")
        for d, val in zip(f["日期"], f["累计分红"]):
            u.loc[out["date"] >= d] = float(val)
    for c in ["open", "high", "low", "close"]:
        out[c] = out[c] + u

    out["raw_close"] = None
    out["raw_date"] = None
    out = out.dropna(subset=["close", "high", "low"]).sort_values("date").reset_index(drop=True)
    # 顺带缓存不复权最新收盘价，避免重复请求
    _SINA_RAW_CACHE[code] = (float(df["close"].tail(1).iloc[0]),
                             str(df["date"].tail(1).iloc[0])[:10])
    if len(start_date) == 8 and start_date > "19700101":
        start_iso = f"{start_date[:4]}-{start_date[4:6]}-{start_date[6:]}"
        out = out[out["date"] >= start_iso]
    if out.empty:
        return _empty_daily()  # 已是最新，无新增交易日；不算失败
    return out[_DAILY_COLS].reset_index(drop=True)


def fetch_hist_hfq(code: str, start_date: str) -> pd.DataFrame | None:
    """后复权日线（需求二.2）：返回 date/open/close/high/low/amount/raw_close/raw_date。"""
    if _em_available(code):
        df, err = limited_call(
            f"后复权日线 {code}", ak.fund_etf_hist_em,
            code, "daily", start_date, "20500101", "hfq")
        if isinstance(df, pd.DataFrame):
            if df.empty:
                _em_ok()
                return _empty_daily()  # 接口正常，无新增交易日
            need = ["日期", "开盘", "收盘", "最高", "最低", "成交额"]
            if all(c in df.columns for c in need):
                out = df[need].copy()
                out.columns = ["date", "open", "close", "high", "low", "amount"]
                for c in ["open", "close", "high", "low", "amount"]:
                    out[c] = pd.to_numeric(out[c], errors="coerce")
                out["date"] = out["date"].astype(str).str[:10]
                out["raw_close"] = None
                out["raw_date"] = None
                _em_ok()
                return out[_DAILY_COLS].dropna(subset=["close", "high", "low"]).sort_values("date").reset_index(drop=True)
        _em_fail()
    _EM_STATE["fell_back"] += 1
    return fetch_hist_hfq_sina(code, start_date)


def fetch_raw_close(code: str, since: str) -> tuple[float | None, str | None]:
    """不复权最新收盘价（需求二.2）：东财不复权日线优先，失败降级新浪日线。"""
    if code in _SINA_RAW_CACHE:
        return _SINA_RAW_CACHE[code]
    if _em_available(code):
        df, err = limited_call(
            f"不复权收盘 {code}", ak.fund_etf_hist_em,
            code, "daily", since, "20500101", "")
        if isinstance(df, pd.DataFrame) and not df.empty and "收盘" in df.columns and "日期" in df.columns:
            tail = df.tail(1).iloc[0]
            v = _num(tail["收盘"])
            if v is not None:
                return v, str(tail["日期"])[:10]
    # 降级：新浪不复权日线最新收盘
    df2, _ = limited_call(f"新浪不复权收盘 {code}", ak.fund_etf_hist_sina, _sina_symbol(code))
    if isinstance(df2, pd.DataFrame) and not df2.empty and "close" in df2.columns:
        tail = df2.tail(1).iloc[0]
        v = _num(tail["close"])
        if v is not None:
            return v, str(tail["date"])[:10]
    log(f"[字段降级] {code} 不复权现价获取失败 -> 现价留空(数据不足)，不冒充最新交易日")
    return None, None


def fetch_share_snapshot_sse(date: str) -> list[tuple[str, str, float]]:
    """上交所 ETF 指定统计日期的份额快照（批量，一次请求）。"""
    d = date.replace("-", "")
    df, err = limited_call(f"上交所份额快照 {date}", ak.fund_etf_scale_sse, d)
    if not isinstance(df, pd.DataFrame) or df.empty or "基金份额" not in df.columns:
        return []
    real_date = str(df["统计日期"].iloc[0])[:10] if "统计日期" in df.columns else date
    out = []
    for r in df.to_dict("records"):
        sh = _num(r.get("基金份额"))
        if sh is not None:
            out.append((_norm_code(r["基金代码"]), str(real_date)[:10], float(sh)))
    return out


def trading_days_from_hist(daily_df: pd.DataFrame) -> list[str]:
    return list(daily_df["date"].astype(str))
