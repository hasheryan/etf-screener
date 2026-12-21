# -*- coding: utf-8 -*-
"""云端内存缓存层（Streamlit Community Cloud 适配）。

- ``st.cache_resource`` 持有一个进程级可变单例 ``MemoryStore``：ETF 列表快照、
  后复权日线、份额快照、断点状态、meta、筛选结果全部在内存里，不写任何本地文件。
- ``st.cache_data`` 缓存不可变的拉取结果（逐只日线）与筛选结果快照，跨 rerun /
  跨会话复用，减少重复请求与云端启动耗时。
- 云平台重启后内存自然丢失，由页面「更新数据」按钮重新拉取并刷新缓存。
"""
from __future__ import annotations

import json
import threading
from typing import Iterable

import pandas as pd
import streamlit as st

_DAILY_COLS = ["date", "open", "close", "high", "low", "amount", "raw_close", "raw_date"]


class MemoryStore:
    """进程级内存缓存容器；所有方法线程安全（Streamlit 多会话共享同一进程）。"""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.meta: dict[str, str] = {}
        self.etf_list = pd.DataFrame()
        self.daily: dict[str, pd.DataFrame] = {}
        self.shares: dict[str, dict[str, float]] = {}
        self.fetch_state: dict[str, tuple] = {}

    # ---- meta ----
    def get_meta(self, key: str, default: str = "") -> str:
        with self.lock:
            v = self.meta.get(key)
        return v if v is not None else default

    def set_meta(self, key: str, value: str) -> None:
        with self.lock:
            self.meta[key] = str(value)

    # ---- ETF 列表快照 ----
    def save_etf_list(self, df: pd.DataFrame) -> None:
        if df is None or df.empty:
            return
        with self.lock:
            self.etf_list = df.copy().reset_index(drop=True)

    def load_etf_list(self) -> pd.DataFrame:
        with self.lock:
            return self.etf_list.copy()

    # ---- 后复权日线 ----
    def save_daily(self, code: str, df: pd.DataFrame) -> int:
        if df is None or df.empty:
            return 0
        frame = df.reindex(columns=_DAILY_COLS).copy()
        with self.lock:
            old = self.daily.get(code)
            if old is not None and not old.empty:
                frame = (pd.concat([old, frame], ignore_index=True)
                         .drop_duplicates(subset=["date"], keep="last")
                         .sort_values("date"))
            self.daily[code] = frame[_DAILY_COLS].reset_index(drop=True)
        return len(frame)

    def load_daily(self, code: str) -> pd.DataFrame:
        with self.lock:
            df = self.daily.get(code)
            df = df.copy() if df is not None else pd.DataFrame(columns=_DAILY_COLS)
        for c in ["open", "close", "high", "low", "amount", "raw_close"]:
            if c in df.columns:
                df[c] = pd.to_numeric(df[c], errors="coerce")
        return df

    def daily_max_date(self, code: str) -> str | None:
        with self.lock:
            df = self.daily.get(code)
        if df is None or df.empty:
            return None
        return str(df["date"].max())[:10]

    def daily_count(self) -> int:
        with self.lock:
            return sum(len(d) for d in self.daily.values())

    def distinct_daily_dates(self) -> list[str]:
        with self.lock:
            ds = {str(x)[:10] for d in self.daily.values()
                  for x in d["date"].astype(str).tolist()}
        return sorted(ds)

    # ---- 份额快照（日频 / T-1）----
    def save_share_snapshot(self, rows: Iterable[tuple[str, str, float]]) -> int:
        n = 0
        with self.lock:
            for code, date, share in rows:
                self.shares.setdefault(str(code), {})[str(date)[:10]] = float(share)
                n += 1
        return n

    def load_share_snapshot(self, code: str) -> pd.DataFrame:
        with self.lock:
            d = dict(self.shares.get(str(code), {}))
        if not d:
            return pd.DataFrame(columns=["date", "share"])
        df = pd.DataFrame(sorted(d.items()), columns=["date", "share"])
        df["share"] = pd.to_numeric(df["share"], errors="coerce")
        return df.dropna(subset=["share"])

    def share_snapshot_count(self) -> int:
        with self.lock:
            return sum(len(v) for v in self.shares.values())

    # ---- 断点续传状态（进程内存）----
    def get_fetch_state(self, code: str) -> tuple:
        with self.lock:
            return self.fetch_state.get(str(code), (None, 0, 0, None))

    def set_fetch_state(self, code: str, last_date: str | None, full_done: int,
                        fail_count: int = 0, note: str | None = None) -> None:
        with self.lock:
            self.fetch_state[str(code)] = (last_date, full_done, fail_count, note)

    def clear_daily_for_rebuild(self) -> None:
        with self.lock:
            self.daily.clear()
            self.fetch_state.clear()
            self.meta.pop("last_full_build", None)
            self.meta.pop("cache_update_time", None)

    # ---- 筛选结果快照 ----
    def set_screen_result(self, records: list[dict]) -> None:
        out = []
        for r in records:
            x = {}
            for k, v in r.items():
                if k.startswith("_"):
                    continue
                x[k] = list(v) if isinstance(v, tuple) else v
            out.append(x)
        self.set_meta("screen_result", json.dumps(out, ensure_ascii=False, default=str))

    def get_screen_result(self) -> str:
        return self.get_meta("screen_result", "[]")


@st.cache_resource(show_spinner=False)
def get_store() -> MemoryStore:
    """进程级单例：云平台重启后重建，页面「更新数据」即重新拉取。"""
    return MemoryStore()


# ---------------------------------------------------------------------------
# 模块级代理：app.py / pipeline.py 统一以 import memstore 调用这些函数，
# 全部转发到 st.cache_resource 单例，不写本地文件（云端重启后内存清空）。
# ---------------------------------------------------------------------------
def get_meta(key: str, default: str = "") -> str:
    return get_store().get_meta(key, default)


def set_meta(key: str, value: str) -> None:
    get_store().set_meta(key, value)


def save_etf_list(df: pd.DataFrame) -> None:
    get_store().save_etf_list(df)


def load_etf_list() -> pd.DataFrame:
    return get_store().load_etf_list()


def save_daily(code: str, df: pd.DataFrame) -> int:
    return get_store().save_daily(code, df)


def load_daily(code: str) -> pd.DataFrame:
    return get_store().load_daily(code)


def daily_max_date(code: str) -> str | None:
    return get_store().daily_max_date(code)


def daily_count() -> int:
    return get_store().daily_count()


def distinct_daily_dates() -> list[str]:
    return get_store().distinct_daily_dates()


def save_share_snapshot(rows: Iterable[tuple[str, str, float]]) -> int:
    return get_store().save_share_snapshot(rows)


def load_share_snapshot(code: str) -> pd.DataFrame:
    return get_store().load_share_snapshot(code)


def share_snapshot_count() -> int:
    return get_store().share_snapshot_count()


def get_fetch_state(code: str) -> tuple:
    return get_store().get_fetch_state(code)


def set_fetch_state(code: str, last_date: str | None, full_done: int,
                    fail_count: int = 0, note: str | None = None) -> None:
    get_store().set_fetch_state(code, last_date, full_done, fail_count, note)


def clear_daily_for_rebuild() -> None:
    get_store().clear_daily_for_rebuild()


def set_screen_result(records: list[dict]) -> None:
    get_store().set_screen_result(records)


# ---------------------------------------------------------------------------
# st.cache_data：不可变结果缓存（跨 rerun / 跨会话复用，控制请求量与耗时）
# ---------------------------------------------------------------------------
@st.cache_data(ttl=21600, max_entries=3000, show_spinner=False)
def fetch_daily_cached(code: str, start: str, since: str
                       ) -> tuple[pd.DataFrame | None, float | None, str | None]:
    """缓存单只 ETF 的后复权日线与不复权现价；命中缓存不再发网络请求。

    返回 (日线DataFrame 或 None[失败] 或 空表[无新增], 现价, 现价日期)。
    """
    from datasource import fetch_hist_hfq, fetch_raw_close
    df = fetch_hist_hfq(code, start)
    if df is None or df.empty:
        return df, None, None
    rc, rd = fetch_raw_close(code, since)
    return df, rc, rd


@st.cache_data(ttl=21600, max_entries=16, show_spinner=False)
def result_snapshot(version: str) -> str:
    """按缓存版本返回筛选结果 JSON 快照；新 version 自然形成新缓存条目。"""
    return get_store().get_screen_result()


def invalidate_result() -> None:
    """点击「更新数据」后刷新结果缓存（日线缓存保留，增量更新不必重拉历史）。"""
    result_snapshot.clear()
