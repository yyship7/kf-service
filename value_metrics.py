"""value_metrics.py — 价值产出类·第一批 5 个指标的可运行实现。

配套文档：output_AI客服指标体系设计文档.md
对应表格：output_1_价值产出类指标.csv.xlsx

第一批（纯数据查询、不依赖任何模型）：
  ① 客服转化率  ② 成交金额贡献(GMV)  ③ 复购率  ④ 连带销售率  ⑤ 推荐率(NPS)
第二/三批（挽回价值=需流失模型、新需求识别率=需人工标注）不在本文件，另行落地。

核心动作只有一个：把「接触过客服的用户」和「其后续订单」按 user_id 关联，
再判断订单是否落在「接触客服后 N 天」的归因窗口内 —— 见 build_attributed_orders()。

依赖：pandas（uv pip install pandas 或 pip install pandas）
生产改造：把示例的三个 DataFrame 换成 pd.read_sql(query, conn) 读真实库即可，
         函数逻辑不用动。
"""
from __future__ import annotations

import pandas as pd

# ============ 关键业务参数（务必让业务方拍板）============
# 归因窗口：用户接触客服后，几天内下单才算客服的功劳？
# 电商常用 7 天；客单价高/决策周期长的行业可放到 15 或 30 天。
# 该参数直接影响下面所有指标数值。
N_DAYS = 7

# NPS 打分口径：9-10=推荐者(promoter)，0-6=贬低者(detractor)，7-8=中立(不计)
NPS_PROMOTER_MIN = 9
NPS_DETRACTOR_MAX = 6


def build_attributed_orders(session_log: pd.DataFrame,
                            orders: pd.DataFrame,
                            n_days: int = N_DAYS) -> pd.DataFrame:
    """归因核心：找出「接触客服后 n_days 天内」的订单。

    入参字段要求：
      session_log: user_id, contact_time   （每次客服接触；同一用户可多行，取最早一次接触为归因起点）
      orders:      user_id, order_time, amount, from_rec
    返回：orders 的子集，附加列 contact_time；即被归因到客服的订单。
    """
    # 每个用户的首次接触客服时间（作为归因窗口起点）
    first_contact = (session_log.groupby("user_id", as_index=False)["contact_time"]
                     .min().rename(columns={"contact_time": "contact_time"}))

    merged = orders.merge(first_contact, on="user_id", how="inner")
    # 订单必须在 [接触时间, 接触时间 + n_days] 窗口内
    lo = merged["contact_time"]
    hi = merged["contact_time"] + pd.Timedelta(days=n_days)
    win = merged[(merged["order_time"] >= lo) & (merged["order_time"] <= hi)].copy()
    return win


def conversion_rate(session_log, win) -> float:
    """① 客服转化率 = 窗口内下单用户数 / 接触客服用户数。"""
    contacted = session_log["user_id"].nunique()
    if contacted == 0:
        return 0.0
    return win["user_id"].nunique() / contacted


def gmv_contribution(win) -> float:
    """② 成交金额贡献(GMV) = 窗口内订单金额合计。"""
    return float(win["amount"].sum())


def repurchase_rate(session_log, win) -> float:
    """③ 复购率 = 窗口内下单 >=2 次的用户数 / 接触客服用户数。"""
    contacted = session_log["user_id"].nunique()
    if contacted == 0:
        return 0.0
    per_user = win.groupby("user_id").size()
    return int((per_user >= 2).sum()) / contacted


def cross_sell_rate(win) -> float:
    """④ 连带销售率 = 推荐成功(from_rec=1)订单金额 / 窗口内总订单金额。

    依赖埋点：orders.from_rec 标记订单是否来自客服推荐。
    """
    total = win["amount"].sum()
    if total == 0:
        return 0.0
    rec_amount = win[win["from_rec"] == 1]["amount"].sum()
    return float(rec_amount / total)


def nps(ratings: pd.DataFrame) -> float:
    """⑤ 推荐率(NPS) = 推荐者占比 - 贬低者占比。

    入参字段：ratings.user_id, ratings.nps_score (0-10)
    返回范围 [-1, 1]（乘 100 即常见的 NPS 值域 [-100, 100]）。
    """
    total = len(ratings)
    if total == 0:
        return 0.0
    promoters = (ratings["nps_score"] >= NPS_PROMOTER_MIN).sum()
    detractors = (ratings["nps_score"] <= NPS_DETRACTOR_MAX).sum()
    return (promoters - detractors) / total


def compute_all(session_log, orders, ratings, n_days: int = N_DAYS) -> dict:
    """一次算出第一批 5 个指标。"""
    win = build_attributed_orders(session_log, orders, n_days)
    return {
        "n_days": n_days,
        "客服转化率": conversion_rate(session_log, win),
        "GMV贡献": gmv_contribution(win),
        "复购率": repurchase_rate(session_log, win),
        "连带销售率": cross_sell_rate(win),
        "推荐率(NPS)": nps(ratings),
    }


def _demo():
    """示例数据 self-check（不接数据库也能跑，验证口径正确）。"""
    session_log = pd.DataFrame({
        "user_id": ["u1", "u2", "u3", "u4", "u5"],
        "contact_time": pd.to_datetime([
            "2026-07-01", "2026-07-01", "2026-07-02", "2026-07-02", "2026-07-03"]),
        "session_id": ["s1", "s2", "s3", "s4", "s5"],
    })
    # u1: 窗口内买2次(其中1次来自推荐)；u2: 窗口内买1次(来自推荐)；
    # u3: 窗口外下单(不算)；u4/u5: 没买
    orders = pd.DataFrame({
        "user_id": ["u1", "u1", "u2", "u3"],
        "order_time": pd.to_datetime([
            "2026-07-03", "2026-07-05", "2026-07-04", "2026-07-20"]),
        "amount": [300, 400, 300, 999],
        "from_rec": [1, 0, 1, 0],
    })
    ratings = pd.DataFrame({
        "user_id": ["u1", "u2", "u3", "u4", "u5"],
        "nps_score": [10, 9, 5, 8, 3],  # 推荐者2 贬低者2 中立1
    })

    r = compute_all(session_log, orders, ratings)
    print("=== 价值产出·第一批 5 指标（示例数据）===")
    print(f"归因窗口 N_DAYS = {r['n_days']} 天\n")
    print(f"① 客服转化率   : {r['客服转化率']:.0%}   (u1,u2 窗口内下单 / u1-u5 接触 = 2/5)")
    print(f"② GMV贡献      : {r['GMV贡献']:.0f}   (300+400+300，u3的999在窗口外不计)")
    print(f"③ 复购率       : {r['复购率']:.0%}   (u1窗口内买2次 / 5接触 = 1/5)")
    print(f"④ 连带销售率   : {r['连带销售率']:.0%}   (推荐订单300+300 / 总1000)")
    print(f"⑤ 推荐率(NPS)  : {r['推荐率(NPS)']:.0%}   (推荐者2 - 贬低者2)/5 = 0)")


if __name__ == "__main__":
    _demo()
