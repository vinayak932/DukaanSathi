from collections import Counter, defaultdict
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from itertools import combinations
import math
import statistics
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.orm import joinedload

from database.models import (
    Customer,
    CustomerPayment,
    Expense,
    Product,
    Sale,
    SaleItem,
)

MONEY_PLACES = Decimal("0.01")
QTY_PLACES = Decimal("0.001")


def _get_india_tz():
    try:
        return ZoneInfo("Asia/Kolkata")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=5, minutes=30))


def _utc_naive_to_local(dt):
    if dt is None:
        return None
    tz = _get_india_tz()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz)


def _local_range_to_utc_naive(start_date, end_date):
    tz = _get_india_tz()
    start_local = datetime.combine(start_date, time.min, tzinfo=tz)
    end_local = datetime.combine(end_date, time.max, tzinfo=tz)
    return (
        start_local.astimezone(timezone.utc).replace(tzinfo=None),
        end_local.astimezone(timezone.utc).replace(tzinfo=None),
    )


def _round_money(val):
    return Decimal(str(val or 0)).quantize(MONEY_PLACES, rounding=ROUND_HALF_UP)


def _round_qty(val):
    return Decimal(str(val or 0)).quantize(QTY_PLACES, rounding=ROUND_HALF_UP)


def _pct_change(current, previous):
    cur = Decimal(str(current or 0))
    prev = Decimal(str(previous or 0))
    if prev <= 0:
        return None
    return float((((cur - prev) / prev) * Decimal("100")).quantize(MONEY_PLACES, rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------------------
# 1. Sales Trend Analysis
# ---------------------------------------------------------------------------

def get_sales_trends(shop_id, period="weekly", now=None):
    """
    Calculate daily, weekly, or monthly sales trends and compare with the
    previous equivalent period using IST calendar boundaries.
    """
    tz = _get_india_tz()
    ref_local = _utc_naive_to_local(now) if now else datetime.now(tz)
    today = ref_local.date()

    if period == "daily":
        cur_start, cur_end = today, today
        prev_start, prev_end = today - timedelta(days=1), today - timedelta(days=1)
        period_label = "Today vs Yesterday"
    elif period == "monthly":
        cur_start, cur_end = today - timedelta(days=29), today
        prev_start, prev_end = today - timedelta(days=59), today - timedelta(days=30)
        period_label = "Last 30 days vs Previous 30 days"
    else:
        period = "weekly"
        cur_start, cur_end = today - timedelta(days=6), today
        prev_start, prev_end = today - timedelta(days=13), today - timedelta(days=7)
        period_label = "Last 7 days vs Previous 7 days"

    cur_utc_start, cur_utc_end = _local_range_to_utc_naive(cur_start, cur_end)
    prev_utc_start, prev_utc_end = _local_range_to_utc_naive(prev_start, prev_end)

    cur_sales = (
        Sale.query
        .filter(
            Sale.shop_id == shop_id,
            Sale.created_at >= cur_utc_start,
            Sale.created_at <= cur_utc_end,
        )
        .all()
    )
    prev_sales = (
        Sale.query
        .filter(
            Sale.shop_id == shop_id,
            Sale.created_at >= prev_utc_start,
            Sale.created_at <= prev_utc_end,
        )
        .all()
    )

    cur_rev = sum((_round_money(s.total_amount) for s in cur_sales), Decimal("0.00"))
    prev_rev = sum((_round_money(s.total_amount) for s in prev_sales), Decimal("0.00"))
    cur_count = len(cur_sales)
    prev_count = len(prev_sales)

    avg_tx = (
        float(_round_money(cur_rev / Decimal(cur_count)))
        if cur_count > 0 else 0.0
    )

    dist_totals = {"cash": Decimal("0.00"), "upi": Decimal("0.00"), "udhaar": Decimal("0.00")}
    dist_counts = {"cash": 0, "upi": 0, "udhaar": 0}
    day_totals = defaultdict(Decimal)
    hour_totals = defaultdict(Decimal)
    daily_series_map = defaultdict(lambda: {"revenue": Decimal("0.00"), "transactions": 0})

    for s in cur_sales:
        amt = _round_money(s.total_amount)
        pm = (s.payment_method or "").lower()
        if pm in dist_totals:
            dist_totals[pm] += amt
            dist_counts[pm] += 1
        local_dt = _utc_naive_to_local(s.created_at)
        if local_dt:
            day_totals[local_dt.strftime("%A")] += amt
            hour_totals[local_dt.hour] += amt
            dkey = local_dt.date().isoformat()
            daily_series_map[dkey]["revenue"] += amt
            daily_series_map[dkey]["transactions"] += 1

    payment_distribution = {}
    for pm, amt in dist_totals.items():
        share = float(_round_money((amt / cur_rev) * Decimal("100"))) if cur_rev > 0 else 0.0
        payment_distribution[pm] = {
            "amount": float(_round_money(amt)),
            "count": dist_counts[pm],
            "share_pct": share,
        }

    peak_days = [
        {"day": day, "revenue": float(_round_money(val))}
        for day, val in sorted(day_totals.items(), key=lambda kv: kv[1], reverse=True)
    ]
    peak_hours = [
        {"hour": f"{hr:02d}:00", "revenue": float(_round_money(val))}
        for hr, val in sorted(hour_totals.items(), key=lambda kv: kv[1], reverse=True)[:3]
    ]

    daily_series = [
        {
            "date": dkey,
            "revenue": float(_round_money(info["revenue"])),
            "transactions": info["transactions"],
        }
        for dkey, info in sorted(daily_series_map.items())
    ]

    growth_pct = _pct_change(cur_rev, prev_rev)
    sufficient_comparison = prev_count > 0 and cur_count > 0

    return {
        "period": period,
        "period_label": period_label,
        "current_range": [cur_start.isoformat(), cur_end.isoformat()],
        "previous_range": [prev_start.isoformat(), prev_end.isoformat()],
        "current_revenue": float(_round_money(cur_rev)),
        "previous_revenue": float(_round_money(prev_rev)),
        "revenue_change": float(_round_money(cur_rev - prev_rev)),
        "growth_pct": growth_pct,
        "current_transactions": cur_count,
        "previous_transactions": prev_count,
        "average_transaction_value": avg_tx,
        "payment_distribution": payment_distribution,
        "peak_days": peak_days,
        "peak_hours": peak_hours,
        "daily_series": daily_series,
        "sufficient_comparison": sufficient_comparison,
    }


# ---------------------------------------------------------------------------
# 2. Product Performance Analysis
# ---------------------------------------------------------------------------

def get_product_performance(shop_id, days=30, now=None):
    """
    Rank best-selling and slow-moving products, measure demand changes vs the
    previous equivalent window, compute contribution %, and find frequent combos.
    """
    tz = _get_india_tz()
    ref_local = _utc_naive_to_local(now) if now else datetime.now(tz)
    today = ref_local.date()

    cur_start = today - timedelta(days=days - 1)
    prev_start = today - timedelta(days=(2 * days) - 1)
    prev_end = cur_start - timedelta(days=1)

    cur_utc_start, cur_utc_end = _local_range_to_utc_naive(cur_start, today)
    prev_utc_start, prev_utc_end = _local_range_to_utc_naive(prev_start, prev_end)

    products = Product.query.filter_by(shop_id=shop_id).all()
    product_map = {p.id: p for p in products}

    cur_sales = (
        Sale.query
        .options(joinedload(Sale.items))
        .filter(
            Sale.shop_id == shop_id,
            Sale.created_at >= cur_utc_start,
            Sale.created_at <= cur_utc_end,
        )
        .all()
    )
    prev_sales = (
        Sale.query
        .options(joinedload(Sale.items))
        .filter(
            Sale.shop_id == shop_id,
            Sale.created_at >= prev_utc_start,
            Sale.created_at <= prev_utc_end,
        )
        .all()
    )

    cur_stats = defaultdict(lambda: {"qty": Decimal("0"), "rev": Decimal("0.00"), "tx": 0})
    prev_stats = defaultdict(lambda: {"qty": Decimal("0"), "rev": Decimal("0.00"), "tx": 0})
    combo_counts = Counter()

    total_rev = Decimal("0.00")
    for s in cur_sales:
        item_names_in_sale = []
        for it in s.items:
            st = cur_stats[it.product_id]
            st["qty"] += _round_qty(it.quantity)
            st["rev"] += _round_money(it.line_total)
            st["tx"] += 1
            total_rev += _round_money(it.line_total)
            item_names_in_sale.append(it.product_name)
        unique_names = sorted(set(item_names_in_sale))
        if len(unique_names) >= 2:
            for pair in combinations(unique_names, 2):
                combo_counts[pair] += 1

    for s in prev_sales:
        for it in s.items:
            st = prev_stats[it.product_id]
            st["qty"] += _round_qty(it.quantity)
            st["rev"] += _round_money(it.line_total)
            st["tx"] += 1

    ranked = []
    increasing_demand = []
    declining_demand = []
    slow_moving = []

    for pid, p in product_map.items():
        cur = cur_stats[pid]
        prev = prev_stats[pid]
        contrib = float(_round_money((cur["rev"] / total_rev) * Decimal("100"))) if total_rev > 0 else 0.0
        qty_change_pct = _pct_change(cur["qty"], prev["qty"])

        entry = {
            "product_id": pid,
            "name": p.name,
            "unit": p.unit,
            "quantity_sold": float(cur["qty"]),
            "revenue": float(_round_money(cur["rev"])),
            "transactions": cur["tx"],
            "contribution_pct": contrib,
            "previous_quantity_sold": float(prev["qty"]),
            "demand_change_pct": qty_change_pct,
        }
        if cur["tx"] > 0:
            ranked.append(entry)

        if cur["tx"] == 0 or (cur["tx"] <= 1 and float(p.stock_quantity or 0) > 0):
            slow_moving.append({
                "product_id": pid,
                "name": p.name,
                "unit": p.unit,
                "stock_quantity": float(_round_qty(p.stock_quantity)),
                "quantity_sold": float(cur["qty"]),
            })

        # Only classify demand shift when there is meaningful baseline/current activity
        if prev["tx"] >= 2 and cur["tx"] >= 2 and qty_change_pct is not None:
            if qty_change_pct >= 20.0:
                increasing_demand.append(entry)
            elif qty_change_pct <= -20.0:
                declining_demand.append(entry)

    by_revenue = sorted(ranked, key=lambda x: x["revenue"], reverse=True)
    by_quantity = sorted(ranked, key=lambda x: x["quantity_sold"], reverse=True)
    increasing_demand.sort(key=lambda x: x["demand_change_pct"], reverse=True)
    declining_demand.sort(key=lambda x: x["demand_change_pct"])

    frequent_combinations = [
        {"products": list(pair), "count": cnt}
        for pair, cnt in combo_counts.most_common(5)
        if cnt >= 2
    ]

    return {
        "days": days,
        "total_product_revenue": float(_round_money(total_rev)),
        "best_by_revenue": by_revenue[:5],
        "best_by_quantity": by_quantity[:5],
        "slow_moving": slow_moving[:10],
        "increasing_demand": increasing_demand,
        "declining_demand": declining_demand,
        "frequent_combinations": frequent_combinations,
        "all_ranked": by_revenue,
    }


# ---------------------------------------------------------------------------
# 3. Demand & Inventory Pattern Detection
# ---------------------------------------------------------------------------

def get_inventory_demand_patterns(shop_id, window_days=14, now=None):
    """
    Estimate daily consumption, days to depletion, imminent stockouts, and
    suggested restocking quantities strictly from historical sales + stock.
    Marks predictions unreliable when historical data is insufficient.
    """
    tz = _get_india_tz()
    ref_local = _utc_naive_to_local(now) if now else datetime.now(tz)
    today = ref_local.date()

    cur_start = today - timedelta(days=window_days - 1)
    prev_start = today - timedelta(days=(2 * window_days) - 1)
    prev_end = cur_start - timedelta(days=1)

    cur_utc_start, cur_utc_end = _local_range_to_utc_naive(cur_start, today)
    prev_utc_start, prev_utc_end = _local_range_to_utc_naive(prev_start, prev_end)

    products = Product.query.filter_by(shop_id=shop_id).all()

    cur_sales = (
        Sale.query
        .options(joinedload(Sale.items))
        .filter(
            Sale.shop_id == shop_id,
            Sale.created_at >= cur_utc_start,
            Sale.created_at <= cur_utc_end,
        )
        .all()
    )
    prev_sales = (
        Sale.query
        .options(joinedload(Sale.items))
        .filter(
            Sale.shop_id == shop_id,
            Sale.created_at >= prev_utc_start,
            Sale.created_at <= prev_utc_end,
        )
        .all()
    )

    cur_qty = defaultdict(Decimal)
    cur_days = defaultdict(set)
    cur_tx = defaultdict(int)
    for s in cur_sales:
        d = _utc_naive_to_local(s.created_at).date()
        for it in s.items:
            cur_qty[it.product_id] += _round_qty(it.quantity)
            cur_days[it.product_id].add(d)
            cur_tx[it.product_id] += 1

    prev_qty = defaultdict(Decimal)
    prev_tx = defaultdict(int)
    for s in prev_sales:
        for it in s.items:
            prev_qty[it.product_id] += _round_qty(it.quantity)
            prev_tx[it.product_id] += 1

    items = []
    running_out_soon = []
    unusual_consumption = []
    below_threshold = []

    for p in products:
        stock = _round_qty(p.stock_quantity)
        sold = cur_qty[p.id]
        tx_count = cur_tx[p.id]
        active_days = len(cur_days[p.id])

        # Require >= 2 sales transactions OR >= 2 distinct active days for reliable consumption rate
        prediction_reliable = tx_count >= 2 or active_days >= 2
        avg_daily = (
            float((sold / Decimal(window_days)).quantize(QTY_PLACES, rounding=ROUND_HALF_UP))
            if prediction_reliable and sold > 0 else None
        )

        days_left = None
        if avg_daily and avg_daily > 0:
            days_left = round(float(stock) / avg_daily, 1)

        suggested_restock = None
        if avg_daily and avg_daily > 0:
            target_14d = Decimal(str(avg_daily)) * Decimal("14")
            deficit = target_14d - stock
            if deficit > 0:
                suggested_restock = float(_round_qty(deficit))

        threshold = p.low_stock_threshold
        is_below_threshold = threshold is not None and stock <= _round_qty(threshold)
        if is_below_threshold:
            below_threshold.append({
                "product_id": p.id,
                "name": p.name,
                "actual_stock": float(stock),
                "threshold": float(_round_qty(threshold)),
                "unit": p.unit,
            })

        p_prev = prev_qty[p.id]
        demand_trend = "insufficient_data"
        if prediction_reliable and prev_tx[p.id] >= 2 and p_prev > 0:
            pct = _pct_change(sold, p_prev)
            if pct is not None:
                if pct >= 25.0:
                    demand_trend = "increasing"
                elif pct <= -25.0:
                    demand_trend = "decreasing"
                else:
                    demand_trend = "stable"
                if pct >= 80.0 and sold > Decimal("0"):
                    unusual_consumption.append({
                        "product_id": p.id,
                        "name": p.name,
                        "current_qty": float(sold),
                        "previous_qty": float(p_prev),
                        "change_pct": pct,
                        "unit": p.unit,
                    })

        record = {
            "product_id": p.id,
            "name": p.name,
            "unit": p.unit,
            "actual_stock": float(stock),
            "is_below_threshold": is_below_threshold,
            "sold_in_window": float(sold),
            "sales_count_in_window": tx_count,
            "prediction_reliable": prediction_reliable,
            "predicted_daily_consumption": avg_daily,
            "estimated_days_to_depletion": days_left,
            "suggested_restock_quantity": suggested_restock,
            "demand_trend": demand_trend,
        }
        items.append(record)

        if (days_left is not None and days_left <= 7.0) or is_below_threshold:
            running_out_soon.append(record)

    running_out_soon.sort(
        key=lambda r: (
            r["estimated_days_to_depletion"] if r["estimated_days_to_depletion"] is not None else 9999.0
        )
    )

    return {
        "window_days": window_days,
        "products": items,
        "running_out_soon": running_out_soon,
        "below_threshold": below_threshold,
        "unusual_consumption": unusual_consumption,
    }


# ---------------------------------------------------------------------------
# 4. Customer Payment Pattern Analysis
# ---------------------------------------------------------------------------

def get_customer_payment_patterns(shop_id, days=30, now=None):
    """
    Analyse outstanding udhaar balances, credit growth, overdue accounts,
    repayment times, and credit concentration without labelling risk on sparse data.
    """
    tz = _get_india_tz()
    ref_local = _utc_naive_to_local(now) if now else datetime.now(tz)
    ref_utc = ref_local.astimezone(timezone.utc).replace(tzinfo=None)
    today = ref_local.date()

    win_start = today - timedelta(days=days - 1)
    win_utc_start, win_utc_end = _local_range_to_utc_naive(win_start, today)

    customers = Customer.query.filter_by(shop_id=shop_id).all()
    udhaar_sales = (
        Sale.query
        .filter(
            Sale.shop_id == shop_id,
            Sale.payment_method == "udhaar",
            Sale.customer_id.isnot(None),
        )
        .order_by(Sale.created_at.asc())
        .all()
    )
    payments = (
        CustomerPayment.query
        .filter(CustomerPayment.shop_id == shop_id)
        .order_by(CustomerPayment.created_at.asc())
        .all()
    )

    sales_by_cust = defaultdict(list)
    for s in udhaar_sales:
        sales_by_cust[s.customer_id].append(s)

    pays_by_cust = defaultdict(list)
    for p in payments:
        pays_by_cust[p.customer_id].append(p)

    total_outstanding = sum(
        (_round_money(c.outstanding_balance or 0) for c in customers),
        Decimal("0.00"),
    )

    highest_outstanding = []
    increasing_balances = []
    overdue_customers = []
    all_repayment_lags = []

    for c in customers:
        bal = _round_money(c.outstanding_balance or 0)
        c_sales = sales_by_cust[c.id]
        c_pays = pays_by_cust[c.id]

        recent_udhaar = sum(
            (_round_money(s.total_amount) for s in c_sales if s.created_at >= win_utc_start),
            Decimal("0.00"),
        )
        recent_repaid = sum(
            (_round_money(p.amount) for p in c_pays if p.created_at >= win_utc_start),
            Decimal("0.00"),
        )
        net_credit_change = recent_udhaar - recent_repaid

        # Estimate repayment lag from first udhaar sale to subsequent repayments
        cust_lags = []
        if c_sales and c_pays:
            for p in c_pays:
                prior_sales = [s for s in c_sales if s.created_at <= p.created_at]
                if prior_sales:
                    lag_days = (p.created_at - prior_sales[-1].created_at).total_seconds() / 86400.0
                    if lag_days >= 0:
                        cust_lags.append(lag_days)
                        all_repayment_lags.append(lag_days)

        avg_lag = round(statistics.mean(cust_lags), 1) if cust_lags else None

        if bal > 0:
            share_pct = float(_round_money((bal / total_outstanding) * Decimal("100"))) if total_outstanding > 0 else 0.0
            entry = {
                "customer_id": c.id,
                "name": c.name,
                "outstanding_balance": float(bal),
                "share_pct": share_pct,
                "recent_udhaar": float(_round_money(recent_udhaar)),
                "recent_repaid": float(_round_money(recent_repaid)),
                "net_credit_change": float(_round_money(net_credit_change)),
                "avg_repayment_days": avg_lag,
                "insufficient_history": (len(c_sales) + len(c_pays)) < 2,
            }
            highest_outstanding.append(entry)

            if net_credit_change > 0 and recent_udhaar > 0:
                increasing_balances.append(entry)

            # Overdue: balance > 0, has an udhaar sale >= 14 days old, and no repayment after it
            last_sale_dt = c_sales[-1].created_at if c_sales else None
            last_pay_dt = c_pays[-1].created_at if c_pays else None
            if last_sale_dt and (ref_utc - last_sale_dt).days >= 14:
                if not last_pay_dt or last_pay_dt < last_sale_dt:
                    overdue_customers.append({
                        **entry,
                        "days_since_last_udhaar": (ref_utc - last_sale_dt).days,
                    })

    highest_outstanding.sort(key=lambda x: x["outstanding_balance"], reverse=True)
    increasing_balances.sort(key=lambda x: x["net_credit_change"], reverse=True)
    overdue_customers.sort(key=lambda x: x["days_since_last_udhaar"], reverse=True)

    top1_share = highest_outstanding[0]["share_pct"] if highest_outstanding else 0.0
    top3_share = round(sum(x["share_pct"] for x in highest_outstanding[:3]), 2)
    avg_repayment_days = round(statistics.mean(all_repayment_lags), 1) if all_repayment_lags else None

    total_recent_udhaar = sum(
        (_round_money(s.total_amount) for s in udhaar_sales if s.created_at >= win_utc_start),
        Decimal("0.00"),
    )
    total_recent_repaid = sum(
        (_round_money(p.amount) for p in payments if p.created_at >= win_utc_start),
        Decimal("0.00"),
    )

    return {
        "days": days,
        "total_outstanding": float(_round_money(total_outstanding)),
        "total_recent_udhaar": float(_round_money(total_recent_udhaar)),
        "total_recent_repaid": float(_round_money(total_recent_repaid)),
        "net_credit_change": float(_round_money(total_recent_udhaar - total_recent_repaid)),
        "avg_repayment_days": avg_repayment_days,
        "top_customer_concentration_pct": top1_share,
        "top3_concentration_pct": top3_share,
        "highest_outstanding": highest_outstanding[:5],
        "increasing_balances": increasing_balances,
        "overdue_customers": overdue_customers,
    }


# ---------------------------------------------------------------------------
# 5. Business Pattern & Anomaly Detection
# ---------------------------------------------------------------------------

def detect_business_anomalies(shop_id, now=None):
    """
    Explainable statistical anomaly detection across revenue, transaction amounts,
    product demand, inventory consumption, payment shifts, and near-duplicate entries.
    Never treats normal fluctuations as fraud.
    """
    tz = _get_india_tz()
    ref_local = _utc_naive_to_local(now) if now else datetime.now(tz)
    today = ref_local.date()

    lookback_start = today - timedelta(days=29)
    utc_start, utc_end = _local_range_to_utc_naive(lookback_start, today)

    sales = (
        Sale.query
        .options(joinedload(Sale.items))
        .filter(
            Sale.shop_id == shop_id,
            Sale.created_at >= utc_start,
            Sale.created_at <= utc_end,
        )
        .order_by(Sale.created_at.asc())
        .all()
    )

    anomalies = []

    # A. Daily revenue spike / drop vs prior days (requires >= 5 active baseline days)
    daily_rev = defaultdict(float)
    for s in sales:
        d = _utc_naive_to_local(s.created_at).date()
        daily_rev[d] += float(_round_money(s.total_amount))

    baseline_days = [val for d, val in daily_rev.items() if d < today]
    today_rev = daily_rev.get(today, 0.0)
    if len(baseline_days) >= 5:
        mean_rev = statistics.mean(baseline_days)
        std_rev = statistics.pstdev(baseline_days) if len(baseline_days) > 1 else 0.0
        if mean_rev > 0 and today in daily_rev:
            diff = today_rev - mean_rev
            margin = max(2.0 * std_rev, 0.45 * mean_rev)
            if abs(diff) > margin:
                direction = "higher" if diff > 0 else "lower"
                pct = round((diff / mean_rev) * 100.0, 1)
                anomalies.append({
                    "type": "unusual_daily_sales",
                    "what_changed": f"Today's sales (₹{today_rev:.2f}) are unusually {direction} than recent daily average.",
                    "baseline": f"₹{mean_rev:.2f}/day across {len(baseline_days)} prior days",
                    "measured_difference": f"{pct:+.1f}% (₹{diff:+.2f})",
                    "why_flagged": f"Exceeded expected normal variation band (±₹{margin:.2f}).",
                    "investigate_recommended": direction == "lower",
                    "severity": "medium",
                })

    # B. Unusual individual transaction amounts (median + 2.5 * MAD, min 5 sales)
    amounts = [float(_round_money(s.total_amount)) for s in sales]
    if len(amounts) >= 5:
        med = statistics.median(amounts)
        deviations = [abs(a - med) for a in amounts]
        mad = statistics.median(deviations)
        upper_bound = med + max(3.0 * mad, 1.5 * med) if med > 0 else 0.0
        outliers = [s for s in sales if float(_round_money(s.total_amount)) > upper_bound and upper_bound > 0]
        for s in outliers[-3:]:
            amt = float(_round_money(s.total_amount))
            ratio = round(amt / med, 1) if med > 0 else 0.0
            anomalies.append({
                "type": "unusual_transaction_amount",
                "what_changed": f"Sale #{s.id} of ₹{amt:.2f} ({s.payment_method}) is significantly above typical order size.",
                "baseline": f"Median sale amount ₹{med:.2f} over {len(amounts)} transactions",
                "measured_difference": f"{ratio}× median (+₹{amt - med:.2f})",
                "why_flagged": f"Exceeded upper statistical threshold ₹{upper_bound:.2f} (median + 3×MAD).",
                "investigate_recommended": True,
                "severity": "medium",
            })

    # C. Unusual product demand & inventory consumption
    inv_patterns = get_inventory_demand_patterns(shop_id, window_days=7, now=now)
    for uc in inv_patterns["unusual_consumption"]:
        anomalies.append({
            "type": "unusual_product_consumption",
            "what_changed": f"{uc['name']} consumption jumped sharply over the last 7 days.",
            "baseline": f"{uc['previous_qty']} {uc['unit']} in the previous 7 days",
            "measured_difference": f"{uc['current_qty']} {uc['unit']} ({uc['change_pct']:+.1f}%)",
            "why_flagged": "7-day quantity sold increased by >= 80% over prior 7-day baseline.",
            "investigate_recommended": True,
            "severity": "info",
        })

    # D. Sudden payment mix / udhaar share shift (last 7 days vs prior 23 days)
    recent_cut = today - timedelta(days=6)
    recent_sales = [s for s in sales if _utc_naive_to_local(s.created_at).date() >= recent_cut]
    older_sales = [s for s in sales if _utc_naive_to_local(s.created_at).date() < recent_cut]
    if len(recent_sales) >= 4 and len(older_sales) >= 4:
        r_total = sum(float(_round_money(s.total_amount)) for s in recent_sales)
        o_total = sum(float(_round_money(s.total_amount)) for s in older_sales)
        r_udhaar = sum(float(_round_money(s.total_amount)) for s in recent_sales if s.payment_method == "udhaar")
        o_udhaar = sum(float(_round_money(s.total_amount)) for s in older_sales if s.payment_method == "udhaar")
        if r_total > 0 and o_total > 0:
            r_share = (r_udhaar / r_total) * 100.0
            o_share = (o_udhaar / o_total) * 100.0
            if (r_share - o_share) >= 25.0:
                anomalies.append({
                    "type": "payment_pattern_shift",
                    "what_changed": "Share of udhaar (credit) sales rose sharply in the last 7 days.",
                    "baseline": f"{o_share:.1f}% udhaar in the prior period",
                    "measured_difference": f"{r_share:.1f}% udhaar ({r_share - o_share:+.1f} percentage points)",
                    "why_flagged": "Credit share shifted by more than 25 percentage points.",
                    "investigate_recommended": True,
                    "severity": "medium",
                })

    # E. Potential repeated / duplicate transactions within 5 minutes
    for idx in range(1, len(sales)):
        prev_s = sales[idx - 1]
        cur_s = sales[idx]
        gap_sec = (cur_s.created_at - prev_s.created_at).total_seconds()
        if (
            0 <= gap_sec <= 300
            and cur_s.customer_id == prev_s.customer_id
            and cur_s.payment_method == prev_s.payment_method
            and _round_money(cur_s.total_amount) == _round_money(prev_s.total_amount)
        ):
            sig_prev = sorted((i.product_id, str(i.quantity)) for i in prev_s.items)
            sig_cur = sorted((i.product_id, str(i.quantity)) for i in cur_s.items)
            if sig_prev == sig_cur:
                anomalies.append({
                    "type": "potential_duplicate_transaction",
                    "what_changed": f"Sale #{cur_s.id} closely matches Sale #{prev_s.id} (₹{_round_money(cur_s.total_amount)}).",
                    "baseline": f"Prior Sale #{prev_s.id} recorded {int(gap_sec)} seconds earlier",
                    "measured_difference": f"Identical items, amount, and {cur_s.payment_method} method within 5 min",
                    "why_flagged": "Repeated identical transaction parameters in a short window; may be legitimate repeat or accidental double entry.",
                    "investigate_recommended": True,
                    "severity": "warning",
                })

    return anomalies


# ---------------------------------------------------------------------------
# 6. Profit & Financial Analysis
# ---------------------------------------------------------------------------

def get_profit_and_financial_analysis(shop_id, days=30, now=None):
    """
    Calculate gross revenue, COGS, gross profit, product-wise margins, expense
    breakdown, and net profit ONLY when reliable purchase cost and expense data exist.
    Never derives profit from revenue alone.
    """
    tz = _get_india_tz()
    ref_local = _utc_naive_to_local(now) if now else datetime.now(tz)
    today = ref_local.date()

    start_date = today - timedelta(days=days - 1)
    utc_start, utc_end = _local_range_to_utc_naive(start_date, today)

    products = Product.query.filter_by(shop_id=shop_id).all()
    product_map = {p.id: p for p in products}

    sales = (
        Sale.query
        .options(joinedload(Sale.items))
        .filter(
            Sale.shop_id == shop_id,
            Sale.created_at >= utc_start,
            Sale.created_at <= utc_end,
        )
        .all()
    )
    expenses = (
        Expense.query
        .filter(
            Expense.shop_id == shop_id,
            Expense.created_at >= utc_start,
            Expense.created_at <= utc_end,
        )
        .all()
    )

    gross_revenue = sum((_round_money(s.total_amount) for s in sales), Decimal("0.00"))
    covered_revenue = Decimal("0.00")
    total_cogs = Decimal("0.00")
    items_with_cost = 0
    items_missing_cost = 0
    missing_cost_products = set()

    per_product = defaultdict(lambda: {"rev": Decimal("0.00"), "cogs": Decimal("0.00"), "qty": Decimal("0"), "has_cost": True})

    for s in sales:
        for it in s.items:
            prod = product_map.get(it.product_id)
            line_rev = _round_money(it.line_total)
            qty = _round_qty(it.quantity)
            per_product[it.product_id]["rev"] += line_rev
            per_product[it.product_id]["qty"] += qty

            if prod is not None and prod.cost_price is not None:
                item_cost = _round_money(Decimal(str(prod.cost_price)) * qty)
                total_cogs += item_cost
                covered_revenue += line_rev
                per_product[it.product_id]["cogs"] += item_cost
                items_with_cost += 1
            else:
                items_missing_cost += 1
                per_product[it.product_id]["has_cost"] = False
                missing_cost_products.add(it.product_name)

    total_items = items_with_cost + items_missing_cost
    cost_coverage_pct = round((items_with_cost / total_items) * 100.0, 1) if total_items > 0 else 0.0
    full_cogs_available = total_items > 0 and items_missing_cost == 0

    # Never report gross_profit unless purchase costs cover all sold items
    gross_profit = (
        float(_round_money(gross_revenue - total_cogs))
        if full_cogs_available else None
    )
    gross_margin_pct = (
        float(_round_money(((gross_revenue - total_cogs) / gross_revenue) * Decimal("100")))
        if full_cogs_available and gross_revenue > 0 else None
    )

    product_margins = []
    for pid, data in per_product.items():
        if not data["has_cost"] or data["rev"] <= 0:
            continue
        p = product_map.get(pid)
        gp = data["rev"] - data["cogs"]
        margin = float(_round_money((gp / data["rev"]) * Decimal("100")))
        product_margins.append({
            "product_id": pid,
            "name": p.name if p else f"Product #{pid}",
            "revenue": float(_round_money(data["rev"])),
            "cogs": float(_round_money(data["cogs"])),
            "gross_profit": float(_round_money(gp)),
            "gross_margin_pct": margin,
        })
    product_margins.sort(key=lambda x: x["gross_profit"], reverse=True)

    expense_breakdown = defaultdict(Decimal)
    for exp in expenses:
        expense_breakdown[exp.category] += _round_money(exp.amount)
    total_expenses = sum(expense_breakdown.values(), Decimal("0.00"))
    has_expense_records = len(expenses) > 0

    net_profit = (
        float(_round_money(Decimal(str(gross_profit)) - total_expenses))
        if (gross_profit is not None and has_expense_records) else None
    )

    return {
        "days": days,
        "gross_revenue": float(_round_money(gross_revenue)),
        "cogs": float(_round_money(total_cogs)) if items_with_cost > 0 else None,
        "full_cogs_available": full_cogs_available,
        "cost_coverage_pct": cost_coverage_pct,
        "missing_cost_products": sorted(missing_cost_products),
        "gross_profit": gross_profit,
        "gross_margin_pct": gross_margin_pct,
        "product_margins": product_margins,
        "has_expense_records": has_expense_records,
        "total_expenses": float(_round_money(total_expenses)) if has_expense_records else None,
        "expense_breakdown": {k: float(_round_money(v)) for k, v in expense_breakdown.items()},
        "net_profit": net_profit,
        "note": (
            None if (full_cogs_available and has_expense_records)
            else "Net profit requires complete purchase cost data and recorded shop expenses."
        ),
    }


# ---------------------------------------------------------------------------
# 8. Proactive Business Insights & Full Overview
# ---------------------------------------------------------------------------

def get_proactive_insights(shop_id, now=None):
    """
    Produce concise, deduplicated, strictly data-supported insights for the dashboard.
    Returns empty list when historical/inventory data is insufficient.
    """
    insights = []
    seen_keys = set()

    def _add(key, category, message, severity="info"):
        if key in seen_keys:
            return
        seen_keys.add(key)
        insights.append({"key": key, "category": category, "message": message, "severity": severity})

    weekly = get_sales_trends(shop_id, period="weekly", now=now)
    if weekly["sufficient_comparison"] and weekly["growth_pct"] is not None:
        g = weekly["growth_pct"]
        if g <= -10.0:
            _add(
                "sales_decline_weekly",
                "sales",
                f"Sales are {abs(g):.1f}% lower over the last 7 days (₹{weekly['current_revenue']:.2f}) compared to the previous 7 days (₹{weekly['previous_revenue']:.2f}).",
                "warning",
            )
        elif g >= 10.0:
            _add(
                "sales_growth_weekly",
                "sales",
                f"Sales grew {g:.1f}% over the last 7 days (₹{weekly['current_revenue']:.2f} vs ₹{weekly['previous_revenue']:.2f}).",
                "positive",
            )

    perf = get_product_performance(shop_id, days=14, now=now)
    for item in perf["increasing_demand"][:2]:
        _add(
            f"demand_up_{item['product_id']}",
            "demand",
            f"{item['name']} demand increased by {item['demand_change_pct']:.1f}% over the last {perf['days']} days.",
            "positive",
        )

    inv = get_inventory_demand_patterns(shop_id, window_days=14, now=now)
    if inv["below_threshold"]:
        count = len(inv["below_threshold"])
        names = ", ".join(x["name"] for x in inv["below_threshold"][:3])
        _add(
            "below_threshold_summary",
            "inventory",
            f"{count} product(s) are at or below restocking thresholds ({names}).",
            "warning",
        )

    for item in inv["running_out_soon"]:
        if item["prediction_reliable"] and item["estimated_days_to_depletion"] is not None:
            if item["estimated_days_to_depletion"] <= 5.0 and not item["is_below_threshold"]:
                _add(
                    f"depletion_{item['product_id']}",
                    "inventory",
                    f"{item['name']} stock ({item['actual_stock']} {item['unit']}) may run out in ~{item['estimated_days_to_depletion']} days at current demand.",
                    "warning",
                )

    cust = get_customer_payment_patterns(shop_id, days=30, now=now)
    if cust["net_credit_change"] > 0 and cust["total_recent_udhaar"] > 0:
        _add(
            "credit_growth_monthly",
            "customers",
            f"Outstanding customer credit increased by ₹{cust['net_credit_change']:.2f} over the last 30 days (total due: ₹{cust['total_outstanding']:.2f}).",
            "warning",
        )

    anomalies = detect_business_anomalies(shop_id, now=now)
    for anom in anomalies[:2]:
        _add(f"anomaly_{anom['type']}", "anomaly", anom["what_changed"], anom["severity"])

    return insights[:6]


def get_dashboard_analytics_overview(shop_id, now=None):
    """Shop-scoped analytical snapshot combining all Phase 15 modules."""
    return {
        "sales_weekly": get_sales_trends(shop_id, period="weekly", now=now),
        "sales_monthly": get_sales_trends(shop_id, period="monthly", now=now),
        "product_performance": get_product_performance(shop_id, days=30, now=now),
        "inventory_patterns": get_inventory_demand_patterns(shop_id, window_days=14, now=now),
        "customer_patterns": get_customer_payment_patterns(shop_id, days=30, now=now),
        "profit_analysis": get_profit_and_financial_analysis(shop_id, days=30, now=now),
        "anomalies": detect_business_anomalies(shop_id, now=now),
        "proactive_insights": get_proactive_insights(shop_id, now=now),
    }
