# -*- coding: utf-8 -*-
"""指标与标签计算：所有价格口径均基于【后复权】日线（需求二）。

对外：
  compute_metrics(meta, daily, shares) -> dict | None
  apply_hard_filters(records)          -> (kept, log_lines)
"""
from __future__ import annotations

import datetime as dt
import math
from collections import defaultdict

import pandas as pd

from config import (AMP_HIGH, AMP_LOW, AMP_WINDOW, EXCLUDE_KEYWORDS,
                    EXCLUDE_TYPE_KEYWORDS, GREEN_TEXT, LABEL_COLS, MA_WINDOW,
                    MIN_AMOUNT_20_YUAN, MIN_LIST_YEARS, MIN_SCALE_YI,
                    NEW_LOW_WINDOW, PREMIUM_LIMIT, SHARE_LOOKBACK,
                    SHRINK_LOOKBACK, SHRINK_RATIO)
from datasource import log

GRAY = "数据不足"


def _tag(text: str, tone: str) -> tuple[str, str]:
    return (text, tone)


def _f(x) -> float | None:
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except Exception:  # noqa: BLE001
        return None


def compute_metrics(meta: dict, daily: pd.DataFrame, shares: pd.DataFrame) -> dict | None:
    """计算单只 ETF 的全部数值列与 5 个标签。daily 为后复权日线，按日期升序。"""
    if daily is None or daily.empty or "close" not in daily.columns:
        return None
    d = daily.dropna(subset=["close"]).copy()
    if d.empty:
        return None
    d = d.sort_values("date").reset_index(drop=True)
    n = len(d)
    close = d["close"].astype(float)
    high = d["high"].astype(float)
    low = d["low"].astype(float)
    amount = d["amount"].astype(float)
    dates = [str(x)[:10] for x in d["date"]]
    data_date = dates[-1]

    rec: dict = {
        "代码": str(meta.get("code") or ""),
        "名称": str(meta.get("name") or ""),
        "数据日期": data_date,
    }

    # ---- 1. 历史最高点 / 当前后复权价 / 回撤（需求二.3）----
    hist_high = high.max()
    cur = float(close.iloc[-1])
    dd = ((hist_high - cur) / hist_high * 100.0) if (hist_high and hist_high > 0) else None
    rec["距历史最高点回撤%"] = dd

    # ---- 2. MA20（需求二.4）----
    if n >= MA_WINDOW:
        ma20 = float(close.iloc[-MA_WINDOW:].mean())
        rec["MA20状态"] = _tag(GREEN_TEXT["MA20状态"], "green") if cur >= ma20 \
            else _tag("MA20下方", "red")
    else:
        rec["MA20状态"] = _tag(GRAY, "gray")

    # ---- 3. 是否创新低（需求二.5）----
    if n >= 2 * NEW_LOW_WINDOW:
        last5 = float(low.iloc[-NEW_LOW_WINDOW:].min())
        prev5 = float(low.iloc[-2 * NEW_LOW_WINDOW:-NEW_LOW_WINDOW].min())
        rec["是否创新低"] = _tag(GREEN_TEXT["是否创新低"], "green") if last5 >= prev5 \
            else _tag("创新低", "red")
    else:
        rec["是否创新低"] = _tag(GRAY, "gray")

    # ---- 4. 近20日日均振幅（需求二.6），只做标签 ----
    prev_close = close.shift(1)
    amp = ((high - low) / prev_close * 100.0).replace([float("inf"), -float("inf")], pd.NA).dropna()
    amp = pd.to_numeric(amp, errors="coerce").dropna()
    if len(amp) >= AMP_WINDOW:
        avg = float(amp.iloc[-AMP_WINDOW:].mean())
        if AMP_LOW <= avg <= AMP_HIGH:
            rec["近20日日均振幅"] = _tag(GREEN_TEXT["近20日日均振幅"], "green")
        elif avg < AMP_LOW:
            rec["近20日日均振幅"] = _tag("振幅偏小", "red")
        else:
            rec["近20日日均振幅"] = _tag("振幅偏大", "red")
    else:
        rec["近20日日均振幅"] = _tag(GRAY, "gray")

    # ---- 5. 近20日份额变化（需求二.7），不得用规模/成交额/0 替代 ----
    share_delta = None
    if isinstance(shares, pd.DataFrame) and not shares.empty:
        s = shares.dropna(subset=["share"]).sort_values("date").reset_index(drop=True)
        if len(s) >= 2:
            s["date"] = s["date"].astype(str).str[:10]
            latest_date = str(s["date"].iloc[-1])
            # 最新份额所在交易日位置；往前 20 个交易日作为基准日
            positions = [i for i, x in enumerate(dates) if x <= latest_date]
            if positions:
                pos = positions[-1]
                if pos >= SHARE_LOOKBACK:
                    target = dates[pos - SHARE_LOOKBACK]
                    base = s[s["date"] <= target]
                    if not base.empty:
                        share_delta = float(s["share"].iloc[-1]) - float(base["share"].iloc[-1])
    if share_delta is None:
        rec["近20日份额变化"] = _tag(GRAY, "gray")
    elif share_delta > 0:
        rec["近20日份额变化"] = _tag(GREEN_TEXT["近20日份额变化"], "green")
    elif share_delta < 0:
        rec["近20日份额变化"] = _tag("资金流出", "red")
    else:
        rec["近20日份额变化"] = _tag("持平", "gray")

    # ---- 6. 折溢价率（需求二.8）----
    raw_close = None
    if "raw_close" in d.columns:
        rc = d["raw_close"].dropna()
        rd = d["raw_date"].dropna() if "raw_date" in d.columns else pd.Series(dtype=str)
        if not rc.empty and not rd.empty:
            rc_last = str(rd.iloc[-1])[:10]
            if rc_last == data_date:
                raw_close = _f(rc.iloc[-1])
    rec["不复权现价"] = raw_close  # 现价日期 != 数据日期 时留空，不冒充最新

    rate = None
    prem = _f(meta.get("premium"))
    prem_date = meta.get("premium_date")
    nav = _f(meta.get("nav"))
    nav_date = meta.get("nav_date")
    if prem is not None and prem_date and str(prem_date)[:10] == data_date:
        rate = prem  # 优先接口折溢价率字段，且同一交易日
    elif nav is not None and nav_date and str(nav_date)[:10] == data_date and raw_close is not None:
        rate = (raw_close - nav) / nav * 100.0
    if rate is None:
        rec["折溢价率"] = _tag(GRAY, "gray")
    elif abs(rate) <= PREMIUM_LIMIT:
        rec["折溢价率"] = _tag(GREEN_TEXT["折溢价率"], "green")
    else:
        rec["折溢价率"] = _tag("折溢价异常", "red")

    # ---- 7. 连续缩量下跌天数（需求二.9，禁止自指）----
    cnt = 0
    cvals = close.to_numpy(dtype=float)
    avals = amount.to_numpy(dtype=float)
    for i in range(n - 1, SHRINK_LOOKBACK - 1, -1):
        base_arr = avals[i - SHRINK_LOOKBACK:i]  # 该日之前20个交易日，不含当日
        base_arr = base_arr[~pd.isna(base_arr)]
        if len(base_arr) < SHRINK_LOOKBACK:      # 历史不足20日的日子不判定为满足
            break
        base = float(base_arr.mean())
        ai = avals[i]
        if pd.isna(ai) or base <= 0:
            break
        if cvals[i] < cvals[i - 1] and ai < base * SHRINK_RATIO:
            cnt += 1
        else:
            break
    rec["连续缩量下跌天数"] = int(cnt)

    # ---- 8. 绿标数（需求五.6）----
    rec["绿标数"] = int(sum(1 for c in LABEL_COLS if rec[c][1] == "green"))

    # ---- 硬过滤所需内部字段（不进界面）----
    rec["_scale_yi"] = _f(meta.get("scale_yi"))
    amt20 = amount.iloc[-MA_WINDOW:] if n >= MA_WINDOW else pd.Series(dtype=float)
    rec["_amount20"] = float(amt20.mean()) if len(amt20) == MA_WINDOW and amt20.notna().all() else None
    rec["_list_date"] = meta.get("list_date")
    rec["_first_date"] = dates[0]
    rec["_fund_type"] = meta.get("fund_type")
    rec["_invest_type"] = meta.get("invest_type")
    rec["_tracking_index"] = meta.get("tracking_index")
    return rec


def _list_years_ok(rec: dict) -> bool:
    """上市满 2 年：优先上市日期，缺失用最早日线日期（需求三.1）。"""
    ld = rec.get("_list_date")
    if not ld or str(ld).strip() in ("", "nan", "None", "NaT"):
        ld = rec.get("_first_date")
    try:
        start = dt.date.fromisoformat(str(ld)[:10])
        end = dt.date.fromisoformat(rec["数据日期"])
        return (end - start).days >= MIN_LIST_YEARS * 365
    except Exception:  # noqa: BLE001
        return False


def _type_excluded(rec: dict) -> bool:
    """剔除货币/债券/商品/跨境：优先类型字段，字段缺失按名称关键词（需求三.4）。"""
    type_str = f"{rec.get('_fund_type') or ''} {rec.get('_invest_type') or ''}".strip()
    if type_str:
        if any(k in type_str for k in EXCLUDE_TYPE_KEYWORDS):
            return True
    # 名称关键词同时兜底（跨境/商品在类型字段里常表现为"股票基金"）
    name = rec.get("名称") or ""
    return any(k in name for k in EXCLUDE_KEYWORDS)


def apply_hard_filters(records: list[dict]) -> tuple[list[dict], list[str]]:
    """后台硬过滤（需求三），返回通过记录与剔除数量日志。界面不展示这些开关。"""
    counters: dict[str, int] = defaultdict(int)
    kept = []
    for r in records:
        if not _list_years_ok(r):
            counters["上市未满2年"] += 1
            continue
        if r.get("_scale_yi") is None or r["_scale_yi"] < MIN_SCALE_YI:
            counters["规模<5亿元或缺失"] += 1
            continue
        if r.get("_amount20") is None or r["_amount20"] < MIN_AMOUNT_20_YUAN:
            counters["近20日日均成交额<5000万元或缺失"] += 1
            continue
        if _type_excluded(r):
            counters["货币/债券/商品/跨境类型"] += 1
            continue
        kept.append(r)

    lines = [f"[后台硬过滤] 初始候选={len(records)}"]
    for k in ["上市未满2年", "规模<5亿元或缺失", "近20日日均成交额<5000万元或缺失",
              "货币/债券/商品/跨境类型"]:
        lines.append(f"[后台硬过滤] 剔除 {k}: {counters[k]} 只")

    # 同一跟踪指数去重（需求三.5）
    idx_rows = [r for r in kept if r.get("_tracking_index")]
    if not idx_rows:
        lines.append("[后台硬过滤] 跟踪指数字段缺失，未去重")
        log("跟踪指数字段缺失，未去重")
    else:
        groups = defaultdict(list)
        for r in kept:
            key = r.get("_tracking_index") or f"__NOIDX__{r['代码']}"
            groups[key].append(r)
        dedup = []
        removed = 0
        for key, grp in groups.items():
            grp.sort(key=lambda x: (-(x.get("_scale_yi") or 0), -(x.get("_amount20") or 0)))
            dedup.append(grp[0])
            removed += len(grp) - 1
        kept = dedup
        lines.append(f"[后台硬过滤] 同跟踪指数去重剔除: {removed} 只")
    lines.append(f"[后台硬过滤] 通过硬过滤: {len(kept)} 只")
    for line in lines:
        log(line)
    return kept, lines
