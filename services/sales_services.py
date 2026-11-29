import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from sqlalchemy import func

from database.db import db
from database.models import Product, ProductPack, Customer, Sale, SaleItem, CustomerPayment
from services.entity_extractor import convert_quantity_to_product_unit, transliterate_to_roman

MONEY_PLACES = Decimal("0.01")
QUANTITY_PLACES = Decimal("0.001")
DUPLICATE_WINDOW_SECONDS = 15


class DuplicateTransactionError(ValueError):
    """Raised when an identical transaction is submitted within the deduplication window."""


def _round_money(value):
    return value.quantize(MONEY_PLACES, rounding=ROUND_HALF_UP)


def _round_quantity(value):
    return value.quantize(QUANTITY_PLACES, rounding=ROUND_HALF_UP)


def _check_duplicate_sale(shop_id, customer_id, payment_method, total_amount, validated_items):
    cutoff = datetime.utcnow() - timedelta(seconds=DUPLICATE_WINDOW_SECONDS)
    recent_sales = (
        Sale.query
        .filter(
            Sale.shop_id == shop_id,
            Sale.customer_id == customer_id,
            Sale.payment_method == payment_method,
            Sale.total_amount == total_amount,
            Sale.created_at >= cutoff,
        )
        .order_by(Sale.created_at.desc())
        .all()
    )

    expected_signature = sorted(
        (
            item["product"].id,
            _round_quantity(item["quantity"]),
            item.get("pack_name") or "",
        )
        for item in validated_items
    )

    for recent in recent_sales:
        actual_signature = sorted(
            (
                si.product_id,
                _round_quantity(Decimal(str(si.quantity))),
                si.pack_name or "",
            )
            for si in recent.items
        )
        if actual_signature == expected_signature:
            raise DuplicateTransactionError(
                "Ye sale abhi-abhi record ho chuki hai. Duplicate entry rok di gayi hai."
            )


def _check_duplicate_payment(shop_id, customer_id, amount, payment_method):
    cutoff = datetime.utcnow() - timedelta(seconds=DUPLICATE_WINDOW_SECONDS)
    existing = CustomerPayment.query.filter(
        CustomerPayment.shop_id == shop_id,
        CustomerPayment.customer_id == customer_id,
        CustomerPayment.amount == amount,
        CustomerPayment.payment_method == payment_method,
        CustomerPayment.created_at >= cutoff,
    ).first()

    if existing is not None:
        raise DuplicateTransactionError(
            "Ye payment abhi-abhi record ho chuki hai. Duplicate entry rok di gayi hai."
        )


def record_confirmed_sale(user_id, shop_id, pending, allow_duplicate=False):
    """
    Record a completed sale containing one or multiple products.

    Supports loose quantity sales, amount-based loose sales, compatible unit
    conversion, and ProductPack sales. All items are validated before any
    database changes are committed.
    """

    if not isinstance(pending, dict):
        raise ValueError("Invalid transaction details.")

    raw_items = pending.get("items")

    # Backward compatibility with the previous single-product structure.
    if not raw_items and pending.get("product_id"):
        raw_items = [{
            "product_id": pending["product_id"],
            "quantity": pending.get("quantity"),
            "unit": pending.get("unit"),
            "pack_id": pending.get("pack_id"),
            "pack_name": pending.get("pack_name"),
        }]

    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError("Sale mein koi product nahi hai.")

    payment_method = str(
        pending.get("payment_method") or ""
    ).strip().lower()

    if payment_method not in ["cash", "upi", "udhaar"]:
        raise ValueError("Payment method valid nahi hai.")

    try:
        # Resolve and validate customer.
        customer = None
        customer_id = pending.get("customer_id")

        if customer_id is not None:
            customer = Customer.query.filter_by(
                id=int(customer_id),
                shop_id=shop_id
            ).first()

            if customer is None:
                raise ValueError("Customer not found.")

        if payment_method == "udhaar" and customer is None:
            raise ValueError(
                "Udhaar record karne ke liye customer zaroori hai."
            )

        # Validate all items before changing stock.
        validated_items = []
        required_stock = {}
        total_amount = Decimal("0.00")

        top_level_amount = pending.get("amount")

        for index, item in enumerate(raw_items):
            product_id = int(item["product_id"])

            product = Product.query.filter_by(
                id=product_id,
                shop_id=shop_id
            ).with_for_update().first()

            if product is None:
                raise ValueError("Product not found.")

            pack_id = item.get("pack_id")
            pack = None
            if pack_id is not None:
                pack = ProductPack.query.filter_by(
                    id=int(pack_id),
                    product_id=product.id,
                    is_active=True
                ).first()
                if pack is None:
                    raise ValueError(f"{product.name} ka selected pack available nahi hai.")

            item_amount = item.get("amount")
            if item_amount is None and len(raw_items) == 1 and item.get("quantity") is None:
                item_amount = top_level_amount

            if pack is not None:
                pack_count = Decimal(str(item.get("quantity") or "1"))
                if not pack_count.is_finite() or pack_count <= 0:
                    raise ValueError("Invalid pack quantity.")

                actual_quantity = _round_quantity(Decimal(str(pack.quantity)) * pack_count)
                line_total = _round_money(Decimal(str(pack.price)) * pack_count)
                unit_price = _round_money(line_total / actual_quantity)
                pack_name = pack.pack_name

            elif item.get("quantity") is not None:
                raw_qty = Decimal(str(item["quantity"]))
                if not raw_qty.is_finite() or raw_qty <= 0:
                    raise ValueError("Invalid sale quantity.")

                spoken_unit = str(item.get("unit") or product.unit).strip().lower()
                actual_quantity, compatible = convert_quantity_to_product_unit(
                    raw_qty, spoken_unit, product.unit
                )
                if not compatible or actual_quantity is None or actual_quantity <= 0:
                    raise ValueError(
                        f"{product.name} ka unit {product.unit} hona chahiye."
                    )

                unit_price = Decimal(str(product.price))
                line_total = _round_money(actual_quantity * unit_price)
                pack_name = None

            elif item_amount is not None:
                amount_dec = Decimal(str(item_amount))
                product_price = Decimal(str(product.price))
                if not amount_dec.is_finite() or amount_dec <= 0 or product_price <= 0:
                    raise ValueError("Invalid sale amount.")

                actual_quantity = _round_quantity(amount_dec / product_price)
                if actual_quantity <= 0:
                    raise ValueError("Calculated quantity valid nahi hai.")

                line_total = _round_money(amount_dec)
                unit_price = _round_money(line_total / actual_quantity)
                pack_name = None

            else:
                raise ValueError(f"{product.name} ki quantity valid nahi hai.")

            validated_items.append({
                "product": product,
                "quantity": actual_quantity,
                "unit_price": unit_price,
                "line_total": line_total,
                "pack_name": pack_name,
            })

            required_stock[product.id] = (
                required_stock.get(product.id, Decimal("0"))
                + actual_quantity
            )

            total_amount += line_total

        # Check combined quantities to prevent overselling
        for product_id, quantity in required_stock.items():
            product = next(
                item["product"]
                for item in validated_items
                if item["product"].id == product_id
            )

            if quantity > Decimal(str(product.stock_quantity)):
                raise ValueError(
                    f"{product.name} ka stock sirf "
                    f"{product.stock_quantity} {product.unit} hai."
                )

        total_amount = _round_money(total_amount)

        if not allow_duplicate:
            _check_duplicate_sale(
                shop_id=shop_id,
                customer_id=customer.id if customer else None,
                payment_method=payment_method,
                total_amount=total_amount,
                validated_items=validated_items,
            )

        paid_amount = (
            total_amount
            if payment_method in ["cash", "upi"]
            else Decimal("0.00")
        )

        # Create one sale header.
        sale = Sale(
            shop_id=shop_id,
            customer_id=customer.id if customer else None,
            total_amount=total_amount,
            paid_amount=paid_amount,
            payment_method=payment_method
        )

        db.session.add(sale)
        db.session.flush()

        for item in validated_items:
            product = item["product"]
            sale_item = SaleItem(
                sale_id=sale.id,
                product_id=product.id,
                product_name=product.name,
                quantity=item["quantity"],
                unit=product.unit,
                unit_price=item["unit_price"],
                line_total=item["line_total"],
                pack_name=item["pack_name"]
            )
            db.session.add(sale_item)

        # Deduct stock once per product.
        for product_id, quantity in required_stock.items():
            product = next(
                item["product"]
                for item in validated_items
                if item["product"].id == product_id
            )
            product.stock_quantity = Decimal(str(product.stock_quantity)) - quantity

        # Update customer balance for credit sales.
        if payment_method == "udhaar":
            balance = Decimal(str(customer.outstanding_balance or "0"))
            customer.outstanding_balance = _round_money(balance + total_amount)

        db.session.commit()

        return sale

    except (ValueError, InvalidOperation, TypeError, KeyError):
        db.session.rollback()
        raise

    except Exception:
        db.session.rollback()
        raise


def record_customer_payment(shop_id, customer_id, amount, payment_method="cash", allow_duplicate=False):
    try:
        amount = _round_money(Decimal(str(amount)))

        payment_method = str(payment_method).strip().lower()

        if not amount.is_finite() or amount <= 0:
            raise ValueError("Valid repayment amount batayein.")

        if payment_method not in ["cash", "upi"]:
            raise ValueError(
                "Repayment method cash ya UPI hona chahiye."
            )

        customer = Customer.query.filter_by(
            id=customer_id,
            shop_id=shop_id
        ).with_for_update().first()

        if not customer:
            raise ValueError("Customer nahi mila.")

        balance = Decimal(str(customer.outstanding_balance or "0"))

        if balance <= 0:
            raise ValueError(
                "Is customer ka koi outstanding udhaar nahi hai."
            )

        if amount > balance:
            raise ValueError(
                f"Customer ka total udhaar ₹{balance} hai."
            )

        if not allow_duplicate:
            _check_duplicate_payment(
                shop_id=shop_id,
                customer_id=customer.id,
                amount=amount,
                payment_method=payment_method,
            )

        customer.outstanding_balance = _round_money(balance - amount)

        payment = CustomerPayment(
            customer_id=customer.id,
            shop_id=shop_id,
            amount=amount,
            payment_method=payment_method
        )

        db.session.add(payment)
        db.session.commit()

        return customer

    except (ValueError, InvalidOperation, TypeError):
        db.session.rollback()
        raise

    except Exception:
        db.session.rollback()
        raise


def _get_india_tz():
    try:
        return ZoneInfo("Asia/Kolkata")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=5, minutes=30))


def _local_range_to_utc_naive(start_date, end_date, tz=None):
    tz = tz or _get_india_tz()
    start_local = datetime.combine(start_date, time.min, tzinfo=tz)
    end_local = datetime.combine(end_date, time.max, tzinfo=tz)
    return (
        start_local.astimezone(timezone.utc).replace(tzinfo=None),
        end_local.astimezone(timezone.utc).replace(tzinfo=None),
    )


def resolve_query_period(period=None, transcript=None, now=None):
    """
    Resolve natural-language or NLU timeframe phrases into IST date boundaries.

    Returns a dict with period_key, label_hi, start_date, end_date,
    start_utc, end_utc — or None if neither transcript nor period indicates
    a specific time window (all-time queries such as total pending udhaar).
    """
    india_tz = _get_india_tz()
    if now is not None:
        ref = now.replace(tzinfo=timezone.utc).astimezone(india_tz) if now.tzinfo is None else now.astimezone(india_tz)
    else:
        ref = datetime.now(india_tz)
    today = ref.date()

    raw_lower = (transcript or "").lower()
    roman_lower = transliterate_to_roman(transcript or "").lower() if transcript else ""
    combined = f"{raw_lower} {roman_lower}".strip()

    period_key = None
    days_n = None

    if combined:
        days_match = re.search(
            r"\b(?:last|past|pichle|pichhle|pichhale|beete)\s+(\d+)\s*(?:days?|din|dinon)\b",
            combined,
        )
        if days_match:
            days_n = max(1, min(int(days_match.group(1)), 3650))
            period_key = "last_n_days"
        elif any(
            p in combined
            for p in (
                "last week", "previous week", "past week",
                "pichle hafte", "pichhle hafte", "pichhale haphte", "pichle haphte",
                "beete hafte", "pichle saptah", "pichhle saptah", "pichhale saptah",
                "पिछले हफ्ते", "पिछले सप्ताह", "बीते हफ्ते",
            )
        ):
            period_key = "last_week"
        elif any(
            p in combined
            for p in (
                "this week", "current week",
                "is hafte", "iss hafte", "is haphte", "iss haphte",
                "ye hafte", "yeh hafte", "is saptah", "iss saptah",
                "इस हफ्ते", "इस सप्ताह",
            )
        ):
            period_key = "this_week"
        elif any(
            p in combined
            for p in (
                "last month", "previous month", "past month",
                "pichle mahine", "pichhle mahine", "pichhale mahine", "beete mahine",
                "पिछले महीने", "पिछले माह",
            )
        ):
            period_key = "last_month"
        elif any(
            p in combined
            for p in (
                "this month", "current month",
                "is mahine", "iss mahine", "ye mahine", "yeh mahine",
                "इस महीने", "इस माह",
            )
        ):
            period_key = "this_month"
        elif re.search(r"\b(?:yesterday|beete kal)\b", combined) or (
            "aaj kal" not in combined and re.search(r"\bkal\b|कल", combined)
        ):
            period_key = "yesterday"
        elif re.search(r"\b(?:today|aaj)\b|आज", combined):
            period_key = "today"

    if period_key is None and period:
        period_map = {
            "daily": "today",
            "today": "today",
            "yesterday": "yesterday",
            "this_week": "this_week",
            "last_week": "last_week",
            "weekly": "last_7_days",
            "this_month": "this_month",
            "last_month": "last_month",
            "monthly": "last_30_days",
        }
        period_key = period_map.get(period)

    if period_key is None:
        return None

    if period_key == "today":
        start_date = end_date = today
        label_hi = "आज"
    elif period_key == "yesterday":
        start_date = end_date = today - timedelta(days=1)
        label_hi = "कल"
    elif period_key == "this_week":
        start_date = today - timedelta(days=today.weekday())
        end_date = today
        label_hi = "इस हफ्ते"
    elif period_key == "last_week":
        this_mon = today - timedelta(days=today.weekday())
        start_date = this_mon - timedelta(days=7)
        end_date = this_mon - timedelta(days=1)
        label_hi = "पिछले हफ्ते"
    elif period_key == "last_7_days":
        start_date = today - timedelta(days=6)
        end_date = today
        label_hi = "पिछले 7 दिनों"
    elif period_key == "this_month":
        start_date = today.replace(day=1)
        end_date = today
        label_hi = "इस महीने"
    elif period_key == "last_month":
        first_this = today.replace(day=1)
        end_date = first_this - timedelta(days=1)
        start_date = end_date.replace(day=1)
        label_hi = "पिछले महीने"
    elif period_key == "last_30_days":
        start_date = today - timedelta(days=29)
        end_date = today
        label_hi = "पिछले 30 दिनों"
    else:  # last_n_days
        n = days_n or 7
        start_date = today - timedelta(days=n - 1)
        end_date = today
        label_hi = f"पिछले {n} दिनों"

    start_utc, end_utc = _local_range_to_utc_naive(start_date, end_date, tz=india_tz)
    return {
        "period_key": period_key,
        "label_hi": label_hi,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "start_utc": start_utc,
        "end_utc": end_utc,
    }


def get_sales_summary_for_period(shop_id, period=None, transcript=None, payment_method=None, now=None):
    period_info = resolve_query_period(period=period, transcript=transcript, now=now)
    if period_info is None:
        period_info = resolve_query_period(period="today", now=now)

    query = db.session.query(
        func.coalesce(func.sum(Sale.total_amount), 0),
        func.count(Sale.id),
    ).filter(
        Sale.shop_id == shop_id,
        Sale.created_at >= period_info["start_utc"],
        Sale.created_at <= period_info["end_utc"],
    )

    if payment_method in ["cash", "upi", "udhaar"]:
        query = query.filter(Sale.payment_method == payment_method)

    total_raw, tx_count = query.one()
    total_dec = _round_money(Decimal(str(total_raw or "0")))

    return {
        "period_key": period_info["period_key"],
        "label_hi": period_info["label_hi"],
        "start_date": period_info["start_date"],
        "end_date": period_info["end_date"],
        "payment_method": payment_method or "total",
        "total_sales": float(total_dec),
        "transaction_count": int(tx_count or 0),
    }


def get_udhaar_summary_for_period(shop_id, period_info, customer_id=None):
    sale_q = db.session.query(
        func.coalesce(func.sum(Sale.total_amount), 0),
        func.count(Sale.id),
    ).filter(
        Sale.shop_id == shop_id,
        Sale.payment_method == "udhaar",
        Sale.created_at >= period_info["start_utc"],
        Sale.created_at <= period_info["end_utc"],
    )
    pay_q = db.session.query(
        func.coalesce(func.sum(CustomerPayment.amount), 0),
        func.count(CustomerPayment.id),
    ).filter(
        CustomerPayment.shop_id == shop_id,
        CustomerPayment.created_at >= period_info["start_utc"],
        CustomerPayment.created_at <= period_info["end_utc"],
    )

    if customer_id is not None:
        sale_q = sale_q.filter(Sale.customer_id == customer_id)
        pay_q = pay_q.filter(CustomerPayment.customer_id == customer_id)

    udhaar_raw, udhaar_cnt = sale_q.one()
    repaid_raw, repaid_cnt = pay_q.one()

    return {
        "period_key": period_info["period_key"],
        "label_hi": period_info["label_hi"],
        "start_date": period_info["start_date"],
        "end_date": period_info["end_date"],
        "udhaar_total": _round_money(Decimal(str(udhaar_raw or "0"))),
        "udhaar_count": int(udhaar_cnt or 0),
        "repaid_total": _round_money(Decimal(str(repaid_raw or "0"))),
        "repaid_count": int(repaid_cnt or 0),
    }


def get_today_sales_summary(shop_id, payment_method=None):
    summary = get_sales_summary_for_period(shop_id, period="today", payment_method=payment_method)
    return {
        "date": summary["start_date"],
        "payment_method": summary["payment_method"],
        "total_sales": summary["total_sales"],
    }
