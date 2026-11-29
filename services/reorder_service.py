from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy.orm import joinedload

from database.models import Product
from services.analytics_service import QTY_PLACES, MONEY_PLACES, get_inventory_demand_patterns

DEFAULT_LEAD_TIME_DAYS = 2
DEFAULT_COVERAGE_DAYS = 7
DEFAULT_LOOKBACK_DAYS = 14


def _dec_qty(val):
    return Decimal(str(val or 0)).quantize(QTY_PLACES, rounding=ROUND_HALF_UP)


def _dec_money(val):
    return Decimal(str(val or 0)).quantize(MONEY_PLACES, rounding=ROUND_HALF_UP)


def compute_product_reorder_plan(
    product,
    demand_row,
    coverage_days=DEFAULT_COVERAGE_DAYS,
):
    """
    Deterministic Decimal reorder calculation for a single Product using
    measured inventory levels and historical sales demand.

    Formula (when historical sales data is sufficient):
      Reorder Point = Average Daily Demand * Lead Time + Safety Stock
      Target Stock  = Average Daily Demand * (Lead Time + Coverage Days) + Safety Stock
      Suggested Qty = max(0, Target Stock - Actual Stock)
    """
    actual_stock = _dec_qty(product.stock_quantity)
    low_threshold = _dec_qty(product.low_stock_threshold) if product.low_stock_threshold is not None else None

    lead_time = int(product.lead_time_days) if product.lead_time_days is not None else DEFAULT_LEAD_TIME_DAYS
    lead_time = max(1, lead_time)

    demand_reliable = bool(demand_row and demand_row.get("prediction_reliable"))
    raw_daily = demand_row.get("predicted_daily_consumption") if demand_row else None
    estimated_daily_demand = _dec_qty(raw_daily) if (demand_reliable and raw_daily is not None) else None

    if product.safety_stock is not None:
        safety_stock = max(Decimal("0.000"), _dec_qty(product.safety_stock))
    elif low_threshold is not None:
        safety_stock = max(Decimal("0.000"), low_threshold)
    elif estimated_daily_demand is not None and estimated_daily_demand > 0:
        safety_stock = (estimated_daily_demand * Decimal("2")).quantize(QTY_PLACES, rounding=ROUND_HALF_UP)
    else:
        safety_stock = Decimal("0.000")

    days_to_depletion = (
        demand_row.get("estimated_days_to_depletion")
        if (demand_reliable and demand_row and demand_row.get("estimated_days_to_depletion") is not None)
        else None
    )

    if estimated_daily_demand is not None and estimated_daily_demand > 0:
        reorder_point = (estimated_daily_demand * Decimal(lead_time) + safety_stock).quantize(
            QTY_PLACES, rounding=ROUND_HALF_UP
        )
        target_stock = (
            estimated_daily_demand * Decimal(lead_time + max(1, int(coverage_days))) + safety_stock
        ).quantize(QTY_PLACES, rounding=ROUND_HALF_UP)
        reorder_basis = "demand_formula"
    elif low_threshold is not None and low_threshold > 0:
        reorder_point = max(low_threshold, safety_stock)
        target_stock = (reorder_point * Decimal("2")).quantize(QTY_PLACES, rounding=ROUND_HALF_UP)
        reorder_basis = "threshold_fallback"
    elif safety_stock > 0:
        reorder_point = safety_stock
        target_stock = (safety_stock * Decimal("2")).quantize(QTY_PLACES, rounding=ROUND_HALF_UP)
        reorder_basis = "safety_stock_fallback"
    else:
        reorder_point = None
        target_stock = None
        reorder_basis = "insufficient_history"

    if target_stock is not None:
        suggested_qty = max(
            Decimal("0.000"),
            (target_stock - actual_stock).quantize(QTY_PLACES, rounding=ROUND_HALF_UP),
        )
    else:
        suggested_qty = Decimal("0.000")

    is_below_threshold = low_threshold is not None and actual_stock <= low_threshold
    is_below_reorder_point = reorder_point is not None and actual_stock <= reorder_point
    needs_reorder = (actual_stock <= 0) or is_below_threshold or is_below_reorder_point

    unit_cost = _dec_money(product.cost_price) if product.cost_price is not None else None
    estimated_order_cost = (
        _dec_money(suggested_qty * unit_cost)
        if (unit_cost is not None and suggested_qty > 0)
        else None
    )

    supplier = product.preferred_supplier

    return {
        "product_id": product.id,
        "name": product.name,
        "unit": product.unit,
        "actual_stock": actual_stock,
        "low_stock_threshold": low_threshold,
        "lead_time_days": lead_time,
        "safety_stock": safety_stock,
        "demand_reliable": demand_reliable,
        "estimated_daily_demand": estimated_daily_demand,
        "days_to_depletion": days_to_depletion,
        "reorder_point": reorder_point,
        "target_stock": target_stock,
        "suggested_quantity": suggested_qty,
        "reorder_basis": reorder_basis,
        "is_low_stock": needs_reorder,
        "is_out_of_stock": actual_stock <= 0,
        "unit_cost": unit_cost,
        "estimated_order_cost": estimated_order_cost,
        "preferred_supplier_id": supplier.id if supplier else None,
        "preferred_supplier_name": supplier.supplier_name if supplier else None,
    }


def get_shop_reorder_recommendations(
    shop_id,
    window_days=DEFAULT_LOOKBACK_DAYS,
    coverage_days=DEFAULT_COVERAGE_DAYS,
    now=None,
):
    """
    Return smart reorder calculations for all products belonging to shop_id,
    alongside filtered low_stock/needs_reorder items sorted by urgency.
    """
    products = (
        Product.query
        .options(joinedload(Product.preferred_supplier))
        .filter_by(shop_id=shop_id)
        .order_by(Product.name.asc())
        .all()
    )
    if not products:
        return {"all_products": [], "low_stock_items": [], "window_days": window_days}

    inv_patterns = get_inventory_demand_patterns(shop_id, window_days=window_days, now=now)
    demand_by_pid = {row["product_id"]: row for row in inv_patterns.get("products", [])}

    all_rows = [
        compute_product_reorder_plan(
            product=p,
            demand_row=demand_by_pid.get(p.id),
            coverage_days=coverage_days,
        )
        for p in products
    ]

    low_stock_items = [r for r in all_rows if r["is_low_stock"]]
    low_stock_items.sort(
        key=lambda r: (
            0 if r["is_out_of_stock"] else 1,
            r["days_to_depletion"] if r["days_to_depletion"] is not None else 9999.0,
            float(r["actual_stock"]),
        )
    )

    return {
        "window_days": window_days,
        "coverage_days": coverage_days,
        "all_products": all_rows,
        "low_stock_items": low_stock_items,
    }
