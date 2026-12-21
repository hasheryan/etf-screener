# -*- coding: utf-8 -*-
"""拉取流水线（需求七）：列表初筛 -> 全量/增量日线 -> 断点续传 -> 硬过滤 -> 结果快照。

首次或强制重建才拉全量历史；之后只增量更新最新交易日。
"""
from __future__ import annotations

import datetime as dt
import json
from typing import Callable

import pandas as pd

from config import (EXCLUDE_KEYWORDS, EXCLUDE_TYPE_KEYWORDS, LABEL_COLS,
                    MIN_LIST_YEARS, MIN_SCALE_YI, PRESCREEN_MIN_AMOUNT_YUAN,
                    SHARE_LOOKBACK)
from datasource import (build_universe, fetch_raw_sources,
                        fetch_share_snapshot_sse, log, probe_fields)
from metrics import apply_hard_filters, compute_metrics
import memstore


def prescreen(lst: pd.DataFrame) -> list[str]:
    """列表级基础过滤（需求七.2 / 云端一.3）：先拉全市场 ETF 快照做初筛，
    只对通过初筛的池子拉历史日线，控制请求量与耗时，避免云端启动超时。

    名称/类型/规模/成交额/上市年限，宽进；精确硬过滤仍在日线之后执行。
    """
    codes = []
    today = dt.date.today()
    for r in lst.to_dict("records"):
        name = str(r.get("name") or "")
        type_str = f"{r.get('fund_type') or ''} {r.get('invest_type') or ''}".strip()
        if any(k in name for k in EXCLUDE_KEYWORDS):
            continue
        if type_str and any(k in type_str for k in EXCLUDE_TYPE_KEYWORDS):
            continue
        scale = r.get("scale_yi")
        if scale is not None and float(scale) < MIN_SCALE_YI:
            continue
        amt = r.get("spot_amount")
        # 0 / 缺失表示盘前无成交额，按字段缺失降级，不误杀
        if amt is not None and float(amt) > 0 and float(amt) < PRESCREEN_MIN_AMOUNT_YUAN:
            continue
        # 列表层已能识别上市日期时提前剔除明显不满 2 年者，减少逐只历史请求
        ld = r.get("list_date")
        if ld:
            try:
                if (today - dt.date.fromisoformat(str(ld)[:10])).days < MIN_LIST_YEARS * 365:
                    continue
            except Exception:  # noqa: BLE001
                pass
        codes.append(str(r["code"]))
    return codes


def _date_plus_one(d: str) -> str:
    return (dt.date.fromisoformat(d) + dt.timedelta(days=1)).isoformat().replace("-", "")


def _update_progress(cb, i: int, total: int, code: str, msg: str) -> None:
    if cb:
        try:
            cb(i, total, code, msg)
        except Exception:  # noqa: BLE001
            pass


def update_data(force_rebuild: bool = False, progress_cb: Callable | None = None) -> dict:
    """一次完整更新。返回统计字典。"""
    stat = {"full": False, "fetched": 0, "skipped": 0, "failed": 0,
            "candidates": 0, "hard_pass": 0, "default_result": 0}

    # ---- 1. 字段探测 + 列表/份额快照（启动时先输出探测日志）----
    _update_progress(progress_cb, 0, 1, "", "拉取全市场ETF列表并探测字段")
    raw = fetch_raw_sources()
    probe = probe_fields(raw)
    lst, share_snap = build_universe(raw)
    memstore.save_etf_list(lst)
    memstore.save_share_snapshot(share_snap)
    memstore.set_meta("probe_log", json.dumps({
        k: v for k, v in probe.items() if isinstance(v, (dict, list, bool, str, int))
    }, ensure_ascii=False, default=str))
    log(f"[列表] ETF列表快照={len(lst)} 只, 份额快照={len(share_snap)} 条")

    # 最新可得交易日（净值/行情日期）
    nav_dates = [str(x)[:10] for x in lst["nav_date"].dropna().tolist()]
    market_date = max(nav_dates) if nav_dates else dt.date.today().isoformat()
    if market_date > dt.date.today().isoformat():
        market_date = dt.date.today().isoformat()

    # ---- 2. 初筛 ----
    codes = prescreen(lst)
    stat["candidates"] = len(codes)
    log(f"[初筛] 名称/类型/规模/成交额初筛通过={len(codes)} 只（只对初筛通过者拉历史日线）")

    # ---- 3. 全量 or 增量 ----
    full = force_rebuild or memstore.daily_count() == 0
    if force_rebuild:
        memstore.clear_daily_for_rebuild()
        log("[重建] 手动强制重建：清空日线缓存，执行全量历史拉取")
    stat["full"] = full
    log(f"[模式] {'全量历史' if full else '增量更新最新交易日'}")

    # ---- 4. 逐只拉取（限速/重试/跳过并记录/断点续传 + st.cache_data 结果缓存）----
    total = len(codes)
    since = (dt.date.fromisoformat(market_date) - dt.timedelta(days=60)).isoformat().replace("-", "")
    log(f"[云端] 列表快照基础过滤后候选={total} 只；逐只日线结果由 st.cache_data 缓存复用")
    for i, code in enumerate(codes, start=1):
        last_date, full_done, fail_count, note = memstore.get_fetch_state(code)
        cached_max = memstore.daily_max_date(code)
        if full and cached_max and full_done:
            # 断点续传：全量模式下已完成过的转为增量
            start = _date_plus_one(cached_max)
        elif full:
            start = "19700101"
        else:
            start = _date_plus_one(cached_max) if cached_max else "19700101"
        if cached_max and cached_max >= market_date:
            stat["skipped"] += 1
            memstore.set_fetch_state(code, cached_max, 1, 0, None)
            _update_progress(progress_cb, i, total, code, "已是最新，跳过")
            continue

        df, rc, rd = memstore.fetch_daily_cached(code, start, since)
        if df is None:
            stat["failed"] += 1
            memstore.set_fetch_state(code, cached_max, int(bool(full_done)), fail_count + 1,
                                    "后复权日线获取失败")
            _update_progress(progress_cb, i, total, code, "拉取失败，跳过并记录")
            continue
        if df.empty:
            # 接口正常但无新增交易日（如盘前/非交易日），不算失败
            stat["skipped"] += 1
            memstore.set_fetch_state(code, cached_max, 1, 0, None)
            _update_progress(progress_cb, i, total, code, "无新增交易日，跳过")
            continue

        # 不复权最新收盘价（只写最新一行；日期不一致时留空）
        df["raw_close"] = None
        df["raw_date"] = None
        if rc is not None and rd == str(df["date"].iloc[-1])[:10]:
            df.loc[df.index[-1], "raw_close"] = rc
            df.loc[df.index[-1], "raw_date"] = rd
        memstore.save_daily(code, df)
        new_max = str(df["date"].iloc[-1])[:10]
        memstore.set_fetch_state(code, new_max, 1, 0, None)
        stat["fetched"] += 1
        _update_progress(progress_cb, i, total, code, f"写入 {len(df)} 条日线，最新 {new_max}")

    log(f"[拉取] 完成: 成功={stat['fetched']} 跳过={stat['skipped']} 失败={stat['failed']}")

    # ---- 5. 份额历史快照（补 20 个交易日前的上交所份额，批量一次请求、幂等）----
    # 断点续传时首次全量可能未完成，只要有新增日线就补一次，保证份额历史可用
    if full or stat["fetched"] > 0:
        all_dates = memstore.distinct_daily_dates()
        if len(all_dates) > SHARE_LOOKBACK + 2:
            target = all_dates[-(SHARE_LOOKBACK + 2)]  # 最新份额(T-1)往前20个交易日
            snap = fetch_share_snapshot_sse(target)
            got = memstore.save_share_snapshot(snap)
            log(f"[份额] 补充历史份额快照 日期={target} 写入={got} 条（份额数据截至上一交易日）")
        else:
            log("[份额] 交易日序列不足20日，份额历史不足 -> 相关标签灰色【数据不足】")
    else:
        log("[份额] 增量模式：仅累积最新份额快照，历史不足20日的标签维持【数据不足】")

    # ---- 6. 计算指标 + 后台硬过滤 ----
    _update_progress(progress_cb, total, total, "", "计算指标并执行后台硬过滤")
    meta_idx = lst.set_index("code").to_dict("index")
    records = []
    for code, m in meta_idx.items():
        daily = memstore.load_daily(str(code))
        if daily.empty:
            continue
        shares = memstore.load_share_snapshot(str(code))
        rec = compute_metrics({"code": code, **m}, daily, shares)
        if rec:
            records.append(rec)
    kept, hf_lines = apply_hard_filters(records)
    stat["hard_pass"] = len(kept)
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    memstore.set_meta("hard_filter_log", "\n".join(hf_lines))
    memstore.set_screen_result(kept)
    memstore.set_meta("cache_update_time", ts)
    memstore.set_meta("last_full_build" if full else "last_incremental", ts)
    memstore.set_meta("market_date", market_date)
    memstore.invalidate_result()   # 点击「更新数据」后刷新 st.cache_data 结果快照

    # 默认条件（回撤>=50、缩量>=3）下的结果数量，便于确认一次运行成功
    default_n = sum(
        1 for r in kept
        if (r.get("距历史最高点回撤%") is not None and r["距历史最高点回撤%"] >= 50)
        and r.get("连续缩量下跌天数", 0) >= 3
    )
    stat["default_result"] = default_n
    log(f"[结果] 本次筛选结果数量(默认条件 回撤>=50% 且 缩量>=3天)={default_n} 只")
    log(f"[结果] 通过后台硬过滤={len(kept)} 只，界面只展示这部分")
    log(f"[缓存] 缓存更新时间={memstore.get_meta('cache_update_time')}, 最新可得交易日={market_date}")
    return stat


def load_screen_result(version: str | None = None) -> list[dict]:
    """读取通过硬过滤的结果快照（st.cache_data 缓存，version=缓存更新时间）。"""
    if version is None:
        version = memstore.get_meta("cache_update_time", "empty")
    try:
        rows = json.loads(memstore.result_snapshot(version))
    except Exception:  # noqa: BLE001
        return []
    for r in rows:
        for c in LABEL_COLS:
            if isinstance(r.get(c), list):
                r[c] = tuple(r[c])
    return rows
