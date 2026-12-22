# -*- coding: utf-8 -*-
"""ETF 深度回撤与缩量下跌筛选器 —— Streamlit Community Cloud 版（盘前/盘后）。

界面只有两个可调筛选框 + 一个「更新数据」按钮；排序/搜索为显式控件；
结果用自定义 HTML/CSS 独立卡片渲染 2.5D 胶囊标签，不依赖 st.dataframe 原生列头排序。
数据全部驻留内存（st.cache_resource / st.cache_data），不写本地文件。
"""
from __future__ import annotations

import html

import pandas as pd
import streamlit as st

from config import (DATA_NOT_READY, DISCLAIMER, EMPTY_HINT, LABEL_COLS,
                    SHARE_NOTE, SORT_FIELDS, TABLE_COLS)
from datasource import get_logs, log
import memstore
import pipeline

st.set_page_config(
    page_title="ETF 深度回撤与缩量下跌筛选器", page_icon="◈",
    layout="wide", initial_sidebar_state="collapsed",
)

CSS = """
<style>
:root{
  --bg:#08090C; --panel:#111319; --panel2:#151820; --line:#232833;
  --txt:#EDEFF4; --muted:#767E90; --gold:#E9B44C;
  --green:#34d399; --red:#f87171; --gray:#94a3b8;
}
html,body,[data-testid="stAppViewContainer"]{background:var(--bg)!important;}
.main .block-container{padding:14px 16px 64px;max-width:1280px;}
#MainMenu,footer,header,[data-testid="stToolbar"]{visibility:hidden;height:0;}
div[data-testid="stMarkdownContainer"] p{color:var(--txt);}
.stButton>button{
  background:var(--panel2)!important;color:var(--txt)!important;
  border:1px solid var(--line)!important;border-radius:10px!important;
  font-weight:600!important;transition:.18s ease;width:100%;
}
.stButton>button:hover{border-color:var(--gold)!important;color:var(--gold)!important;transform:translateY(-1px);}
div[data-baseweb="input"] input,div[data-baseweb="input"],div[data-baseweb="select"]>div{
  background:var(--panel)!important;color:var(--txt)!important;
  border-color:var(--line)!important;border-radius:10px!important;
}
label,[data-testid="stWidgetLabel"] p{color:var(--muted)!important;font-size:12px!important;}

/* ---- 顶部 ---- */
.brand{display:flex;align-items:center;justify-content:space-between;gap:12px;
  padding:8px 0 16px;border-bottom:1px solid var(--line);margin-bottom:16px;
  flex-wrap:wrap;color:var(--txt);}
.brand-left{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap;}
.mark{color:var(--gold);font-size:19px;letter-spacing:.24em;font-weight:700;}
.title{font-size:20px;font-weight:650;letter-spacing:-.01em;}
.mode{color:var(--muted);font-size:11px;letter-spacing:.14em;font-family:ui-monospace,monospace;}
.meta-badges{display:flex;gap:8px;flex-wrap:wrap;}
.meta-badge{font-size:11px;color:var(--muted);border:1px solid var(--line);
  border-radius:999px;padding:5px 11px;white-space:nowrap;background:var(--panel);}
.meta-badge b{color:var(--txt);font-weight:600;font-variant-numeric:tabular-nums;}
.hint{background:linear-gradient(135deg,var(--panel) 0%,var(--panel2) 100%);
  border:1px solid var(--line);border-left:2px solid var(--gold);border-radius:12px;
  padding:13px 16px;font-size:12.5px;line-height:1.8;color:var(--txt);margin-bottom:8px;}
.hint b{color:var(--txt);font-weight:650;}
.hint em{color:var(--muted);font-style:normal;font-size:11.5px;}
.state{font-size:11.5px;line-height:1.7;color:var(--muted);border:1px solid var(--line);
  border-radius:10px;padding:9px 13px;margin:0 0 14px;background:var(--panel);}
.state b{color:var(--txt);}
.state.warn{border-color:rgba(233,180,76,.42);color:#e9c983;
  background:linear-gradient(90deg,rgba(233,180,76,.09),var(--panel) 70%);}
.note{font-size:11px;color:var(--muted);margin:0 0 18px 2px;letter-spacing:.04em;}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;
  padding:16px 18px;margin-bottom:14px;}
.sec{font-size:11px;letter-spacing:.22em;color:var(--muted);text-transform:uppercase;
  margin:22px 0 10px;font-weight:600;}
.count{font-size:12px;color:var(--muted);margin:10px 0;}
.count b{color:var(--gold);font-size:15px;font-variant-numeric:tabular-nums;}

/* ---- 更新完成 / 失败提示条（紧凑深底，不用 Streamlit 默认 alert） ---- */
div[data-testid="stMarkdownContainer"]:has(.notice){margin-bottom:0!important;}
div[data-testid="stMarkdownContainer"] p{margin:0;}
.notice{display:flex;align-items:center;gap:8px;padding:8px 14px;border-radius:11px;
  font-size:13px;line-height:1.3;letter-spacing:.01em;margin:0 0 12px;
  border:1px solid transparent;}
.notice .ico{font-size:12px;line-height:1;flex:0 0 auto;}
.notice.ok{background:rgba(16,185,129,0.12);color:#d1fae5;
  border:1px solid rgba(52,211,153,0.35);}
.notice.err{background:rgba(239,68,68,0.12);color:#e5e7eb;
  border:1px solid rgba(248,113,113,0.45);}
.notice.err .ico{color:#fca5a5;}

/* ---- 2.5D 立体胶囊标签（纯 CSS：渐变 + 多层阴影 + 内高光） ---- */
.badge{display:inline-block;border-radius:999px;padding:4px 12px;font-size:12px;
  font-weight:700;line-height:1.35;white-space:nowrap;letter-spacing:.01em;
  text-shadow:0 1px 0 rgba(0,0,0,.28);}
.badge.green{
  background:linear-gradient(180deg,rgba(52,211,153,0.28),rgba(16,185,129,0.10));
  color:#6ee7b7;border:1px solid rgba(52,211,153,0.55);
  box-shadow:0 2px 0 rgba(6,78,59,0.9),0 4px 10px rgba(16,185,129,0.25),
             inset 0 1px 0 rgba(255,255,255,0.35);}
.badge.red{
  background:linear-gradient(180deg,rgba(248,113,113,0.30),rgba(239,68,68,0.10));
  color:#fca5a5;border:1px solid rgba(248,113,113,0.55);
  box-shadow:0 2px 0 rgba(127,29,29,0.9),0 4px 10px rgba(239,68,68,0.25),
             inset 0 1px 0 rgba(255,255,255,0.35);}
.badge.gray{
  background:linear-gradient(180deg,rgba(148,163,184,0.22),rgba(100,116,139,0.10));
  color:#cbd5e1;border:1px solid rgba(148,163,184,0.40);
  box-shadow:0 2px 0 rgba(51,65,85,0.9),inset 0 1px 0 rgba(255,255,255,0.18);}
.bd-dot{font-size:9px;margin-right:5px;vertical-align:1px;color:#6ee7b7;}

/* ---- 绿标数：圆点组 + 分数 ---- */
.gscore{display:inline-flex;align-items:center;gap:8px;}
.gdots{display:inline-flex;gap:3px;}
.gdots i{display:block;width:6px;height:6px;border-radius:50%;background:rgba(148,163,184,.22);}
.gdots i.on{background:#34d399;box-shadow:0 0 7px rgba(52,211,153,.55);}
.gscore b{font-size:13px;color:#6ee7b7;font-weight:700;font-variant-numeric:tabular-nums;}

/* ---- 结果卡片（无表格网格线） ---- */
.cards{display:flex;flex-direction:column;gap:12px;}
.etf-card{background:linear-gradient(180deg,#111827,#0f172a);
  border:1px solid rgba(148,163,184,0.18);border-radius:14px;padding:14px 16px;
  transition:background .18s ease,border-color .18s ease;}
.etf-card:hover{background:linear-gradient(180deg,#172033,#101827);
  border-color:rgba(148,163,184,0.34);}
.card-top{display:flex;align-items:baseline;justify-content:space-between;gap:12px;
  flex-wrap:wrap;padding-bottom:10px;margin-bottom:11px;
  border-bottom:1px solid rgba(148,163,184,0.12);}
.card-id{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;min-width:0;}
.card-code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  font-size:13px;font-weight:700;letter-spacing:.06em;color:#e2e8f0;}
.card-name{font-size:14px;font-weight:600;color:var(--txt);overflow-wrap:anywhere;}
.card-date{font-size:11px;color:var(--muted);white-space:nowrap;
  font-variant-numeric:tabular-nums;}
.card-metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));
  gap:10px;margin-bottom:12px;}
.metric{display:flex;flex-direction:column;gap:4px;min-width:0;}
.metric .k{font-size:10.5px;color:var(--muted);letter-spacing:.03em;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.metric .v{font-size:15px;font-weight:650;color:var(--txt);line-height:1.25;
  font-variant-numeric:tabular-nums;}
.card-tags{display:flex;flex-wrap:wrap;align-items:center;gap:8px;}
.na{color:#5b6476;}
.empty{background:var(--panel);border:1px solid var(--line);border-radius:14px;
  padding:26px 20px;text-align:center;color:var(--muted);font-size:13px;line-height:1.8;}

/* ---- 手机端：卡片内信息堆叠，不横向溢出 ---- */
@media (max-width:720px){
  .title{font-size:17px;} .mark{font-size:16px;}
  .main .block-container{padding:12px 10px 48px;}
  .hint{font-size:12px;padding:11px 13px;}
  .etf-card{padding:13px 14px;}
  .card-metrics{grid-template-columns:repeat(2,minmax(0,1fr));}
  .card-tags{gap:7px;}
}
</style>
"""

st.markdown(CSS, unsafe_allow_html=True)


@st.cache_resource
def startup_log() -> None:
    """启动时输出字段探测日志 / 硬过滤剔除数量 / 结果数量（读内存缓存快照，不发请求）。"""
    p = memstore.get_meta("probe_log", "")
    if p:
        log(f"[启动] 字段探测日志(内存缓存快照) {p[:400]}")
    else:
        log("[启动] 内存缓存为空，点击「更新数据」时输出字段探测日志")
    hf = memstore.get_meta("hard_filter_log", "")
    if hf:
        log("[启动] 后台硬过滤剔除数量(内存缓存快照)\n" + hf)
    rows = pipeline.load_screen_result()
    log(f"[启动] 内存缓存中通过硬过滤结果数量={len(rows)} 只，缓存更新时间="
        f"{memstore.get_meta('cache_update_time', '暂无')}")
    log("[启动] 云端模式：st.cache_resource / st.cache_data 内存缓存，不写本地文件")


startup_log()

# ---------------------------------------------------------------------------
# 顶部：缓存更新时间 / 数据日期 / 数据状态 / 免责提示
# ---------------------------------------------------------------------------
cache_time = memstore.get_meta("cache_update_time", "")
market_date = memstore.get_meta("market_date", "")
cache_txt = cache_time if cache_time else "未更新"
date_txt = market_date if market_date else "—"

st.markdown(
    f'<div class="brand"><div class="brand-left">'
    f'<span class="mark">◈</span><span class="title">ETF 深度回撤与缩量下跌筛选器</span>'
    f'<span class="mode">CLOUD · PRE / POST MARKET</span></div>'
    f'<div class="meta-badges">'
    f'<span class="meta-badge">缓存更新时间 <b>{html.escape(cache_txt)}</b></span>'
    f'<span class="meta-badge">数据日期 <b>{html.escape(date_txt)}</b></span>'
    f'</div></div>',
    unsafe_allow_html=True,
)

if not cache_time:
    st.markdown(f'<div class="state warn">⚠ {DATA_NOT_READY}</div>', unsafe_allow_html=True)
else:
    st.markdown(
        f'<div class="state">当前数据日期 <b>{html.escape(date_txt)}</b>（最新可得交易日），'
        f'缓存更新时间 <b>{html.escape(cache_txt)}</b>。'
        f'盘前/盘后只会展示该实际日期的数据，不用缓存旧数据冒充最新交易日；'
        f'如需拉取最新可得数据请点击「更新数据」，不做自动轮询。</div>',
        unsafe_allow_html=True,
    )

st.markdown(
    '<div class="hint"><b>绿色标签=相对偏好，不是上涨；红色=不偏好，不是下跌；不是买入信号。</b>'
    '<br><em>标签越多仅表示相对偏好。本工具不预测涨跌。</em></div>',
    unsafe_allow_html=True,
)
st.markdown(
    f'<div class="note">{SHARE_NOTE}；每张卡片的「数据日期」为该 ETF 实际数据日期，'
    f'不用缓存旧数据冒充最新交易日。</div>',
    unsafe_allow_html=True,
)

# ---------------------------------------------------------------------------
# 两个筛选条件 + 唯一的更新按钮
# ---------------------------------------------------------------------------
c1, c2, c3 = st.columns([1, 1, 1.1])
with c1:
    dd_min = st.number_input("距历史最高点回撤 ≥ （%）", min_value=0, max_value=95,
                             value=50, step=5)
with c2:
    shrink_min = st.number_input("连续缩量下跌天数 ≥（0=关闭）", min_value=0, max_value=20,
                                 value=3, step=1)
with c3:
    st.markdown("<div style='height:26px'></div>", unsafe_allow_html=True)
    do_update = st.button("更新数据", use_container_width=True)

st.markdown(
    '<div class="note">首次「更新数据」需对初筛池逐只拉取历史日线（约数分钟，页面显示进度），'
    '请保持页面打开；后续更新复用内存缓存并只增量更新最新交易日，明显更快。</div>',
    unsafe_allow_html=True,
)

rebuild = st.query_params.get("rebuild") == "1"
if do_update:
    bar = st.progress(0.0)
    info = st.empty()

    def cb(i: int, total: int, code: str, msg: str) -> None:
        bar.progress(min(1.0, i / max(total, 1)))
        info.caption(f"拉取进度 {i}/{total}　{code}　{msg}")

    try:
        stat = pipeline.update_data(force_rebuild=rebuild, progress_cb=cb)
        bar.progress(1.0)
        st.session_state["update_notice"] = (
            f"更新完成：{'全量' if stat['full'] else '增量'}，"
            f"成功 {stat['fetched']} / 跳过 {stat['skipped']} / 失败 {stat['failed']}，"
            f"通过硬过滤 {stat['hard_pass']} 只，默认条件下结果 {stat['default_result']} 只"
        )
        if rebuild:
            st.query_params.pop("rebuild", None)
        st.rerun()
    except Exception as exc:  # noqa: BLE001
        log(f"[界面] 更新失败: {type(exc).__name__}: {exc}")
        st.session_state["update_notice"] = f"更新失败：{type(exc).__name__}: {exc}"
        st.rerun()

notice = st.session_state.get("update_notice")
if notice:
    st.session_state["update_notice"] = None
    if notice.startswith("更新失败"):
        st.markdown(f'<div class="notice err"><span class="ico">●</span>'
                    f'{html.escape(notice)}</div>', unsafe_allow_html=True)
    else:
        st.markdown(f'<div class="notice ok"><span class="ico">●</span>'
                    f'{html.escape(notice)}</div>', unsafe_allow_html=True)
    cache_time = memstore.get_meta("cache_update_time", "")
    market_date = memstore.get_meta("market_date", "")

# ---------------------------------------------------------------------------
# 2.5D 胶囊标签 / 自定义 HTML 结果卡片
# ---------------------------------------------------------------------------
def render_tag(value) -> str:
    """2.5D 立体胶囊标签：绿=偏好(带●)、红=不偏好、灰=数据不足。"""
    if isinstance(value, (tuple, list)) and len(value) == 2:
        text, tone = str(value[0]), str(value[1])
    else:
        text, tone = "数据不足", "gray"
    if tone not in ("green", "red", "gray"):
        tone = "gray"
    dot = '<span class="bd-dot">●</span>' if tone == "green" else ""
    return f'<span class="badge {tone}">{dot}{html.escape(text)}</span>'


def render_green_score(value) -> str:
    """绿标数：5 个圆点 + 分数（如 3/5）。"""
    try:
        n = 0 if pd.isna(value) else int(value)
    except Exception:  # noqa: BLE001
        n = 0
    n = max(0, min(5, n))
    dots = "".join(f'<i class="{"on" if i < n else ""}"></i>' for i in range(5))
    return f'<span class="gscore"><span class="gdots">{dots}</span><b>{n}/5</b></span>'


def fmt2(value) -> str:
    if value is None or pd.isna(value):
        return '<span class="na">—</span>'
    return f"{float(value):.2f}"


def fmt_int(value) -> str:
    if value is None or pd.isna(value):
        return '<span class="na">—</span>'
    return f"{int(value)}"


def esc(value) -> str:
    return html.escape("" if value is None or pd.isna(value) else str(value))


def build_cards(df: pd.DataFrame) -> str:
    """排序后逐只 ETF 渲染独立深色卡片；无表格网格线，无 st.dataframe 原生列头排序。"""
    metric_defs = [
        ("不复权现价", lambda r: fmt2(r["不复权现价"])),
        ("距历史最高点回撤%", lambda r: fmt2(r["距历史最高点回撤%"])),
        ("连续缩量下跌天数", lambda r: fmt_int(r["连续缩量下跌天数"])),
        ("绿标数", lambda r: render_green_score(r["绿标数"])),
    ]
    cards = []
    for _, r in df.iterrows():
        top = (f'<div class="card-top"><div class="card-id">'
               f'<span class="card-code">{esc(r["代码"])}</span>'
               f'<span class="card-name">{esc(r["名称"])}</span></div>'
               f'<span class="card-date">数据日期 {esc(r["数据日期"])}</span></div>')
        metrics = "".join(
            f'<div class="metric"><span class="k" title="{html.escape(k)}">'
            f'{html.escape(k)}</span><span class="v">{fn(r)}</span></div>'
            for k, fn in metric_defs)
        tags = "".join(render_tag(r[c]) for c in LABEL_COLS)
        cards.append(f'<div class="etf-card">{top}'
                     f'<div class="card-metrics">{metrics}</div>'
                     f'<div class="card-tags">{tags}</div></div>')
    return f'<div class="cards">{"".join(cards)}</div>'


# ---------------------------------------------------------------------------
# 读取结果（通过后台硬过滤后的内存快照）
# ---------------------------------------------------------------------------
rows = pipeline.load_screen_result(cache_time or "empty")
if not rows:
    st.markdown(
        '<div class="empty">内存缓存为空：云端重启后缓存会清空，'
        '点击「更新数据」拉取全市场 ETF 快照并生成筛选结果。</div>',
        unsafe_allow_html=True,
    )
    with st.expander("运行日志"):
        st.code("\n".join(get_logs(40)) or "（暂无）", language="text")
    st.stop()

df = pd.DataFrame(rows)
for c in TABLE_COLS:
    if c not in df.columns:
        df[c] = None
df = df[TABLE_COLS].copy()

# 数值列强制数值类型：排序绝不使用带 "%" / "亿" 的字符串
for c in ["不复权现价", "距历史最高点回撤%", "连续缩量下跌天数", "绿标数"]:
    df[c] = pd.to_numeric(df[c], errors="coerce")

# 两个筛选条件
if shrink_min > 0:
    df = df[(df["距历史最高点回撤%"] >= float(dd_min)) &
            (df["连续缩量下跌天数"] >= int(shrink_min))]
else:
    df = df[df["距历史最高点回撤%"] >= float(dd_min)]

# ---------------------------------------------------------------------------
# 显式排序控件 + 搜索控件（不是筛选开关）
# ---------------------------------------------------------------------------
s1, s2, s3 = st.columns([1.15, 1, 1.2])
with s1:
    sort_field = st.selectbox("排序字段", SORT_FIELDS, index=0)
with s2:
    sort_order = st.radio("排序方式", ["降序", "升序"], index=0, horizontal=True)
with s3:
    query = st.text_input("搜索代码 / 名称", placeholder="输入代码或名称关键字")

if query.strip():
    q = query.strip()
    df = df[df["代码"].astype(str).str.contains(q, case=False, na=False) |
            df["名称"].astype(str).str.contains(q, case=False, na=False)]

# 空值 / 数据不足统一排在末尾
if sort_field == "数据日期":
    df["_date_num"] = pd.to_numeric(
        df["数据日期"].astype(str).str.replace("-", "", regex=False), errors="coerce")
    df = df.sort_values("_date_num", ascending=(sort_order == "升序"),
                        na_position="last", kind="mergesort").drop(columns=["_date_num"])
else:
    df = df.sort_values(sort_field, ascending=(sort_order == "升序"),
                        na_position="last", kind="mergesort")
df = df.reset_index(drop=True)

st.markdown('<div class="sec">筛选结果</div>', unsafe_allow_html=True)
log(f"[界面] 本次筛选结果数量={len(df)}（回撤>={dd_min}%, 缩量>={shrink_min}天, "
    f"排序={sort_field}{sort_order}）")
st.markdown(
    f'<div class="count">结果 <b>{len(df)}</b> 只　·　数据日期 {html.escape(date_txt)}'
    f'　·　缓存更新时间 {html.escape(cache_txt)}</div>',
    unsafe_allow_html=True,
)

if df.empty:
    st.markdown(f'<div class="empty">{EMPTY_HINT}</div>', unsafe_allow_html=True)
else:
    st.markdown(build_cards(df), unsafe_allow_html=True)

with st.expander("运行日志"):
    st.code("\n".join(get_logs(40)) or "（暂无）", language="text")
