from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from sqlalchemy import func
from sqlalchemy.orm import selectinload

from database.db import db
from database.models import (
    Product,
    PurchaseOrder,
    PurchaseOrderItem,
    PurchaseReceipt,
    Supplier,
)

MONEY_PLACES = Decimal("0.01")
QTY_PLACES = Decimal("0.001")
DUPLICATE_RECEIPT_WINDOW_SECONDS = 15

VALID_PO_STATUSES = {
    "Draft",
    "Ordered",
    "Partially Received",
    "Received",
    "Cancelled",
}


class DuplicateReceiptError(ValueError):
    """Raised when an identical goods receipt is submitted twice."""


def _to_decimal(value, field_name):
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError(f"Invalid {field_name}.")
    if not dec.is_finite():
        raise ValueError(f"{field_name} must be a finite number.")
    return dec


def _round_money(val):
    return Decimal(str(val or 0)).quantize(MONEY_PLACES, rounding=ROUND_HALF_UP)


def _round_qty(val):
    return Decimal(str(val or 0)).quantize(QTY_PLACES, rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------------------
# Phase 3: Supplier Management
# ---------------------------------------------------------------------------

def create_or_update_supplier(
    shop_id,
    supplier_name,
    contact_person=None,
    phone=None,
    address=None,
    notes=None,
    supplier_id=None,
):
    if not shop_id:
        raise ValueError("User account is not linked to a shop.")

    name = (supplier_name or "").strip()
    if not name:
        raise ValueError("Supplier name is required.")
    if len(name) > 120:
        raise ValueError("Supplier name must be under 120 characters.")

    dup_q = Supplier.query.filter(
        Supplier.shop_id == shop_id,
        func.lower(Supplier.supplier_name) == name.lower(),
    )
    if supplier_id is not None:
        dup_q = dup_q.filter(Supplier.id != int(supplier_id))
    if dup_q.first():
        raise ValueError("A supplier with this name already exists.")

    try:
        if supplier_id is not None:
            supplier = Supplier.query.filter_by(id=int(supplier_id), shop_id=shop_id).first()
            if supplier is None:
                raise ValueError("Supplier not found.")
        else:
            supplier = Supplier(shop_id=shop_id, supplier_name=name)
            db.session.add(supplier)

        supplier.supplier_name = name
        supplier.contact_person = (contact_person or "").strip() or None
        supplier.phone = (phone or "").strip() or None
        supplier.address = (address or "").strip() or None
        supplier.notes = (notes or "").strip() or None

        db.session.commit()
        return supplier
    except Exception:
        db.session.rollback()
        raise


def assign_product_supplier_and_reorder(
    shop_id,
    product_id,
    supplier_id=None,
    lead_time_days=None,
    safety_stock=None,
):
    try:
        product = Product.query.filter_by(id=int(product_id), shop_id=shop_id).first()
        if product is None:
            raise ValueError("Product not found.")

        if supplier_id is not None and str(supplier_id).strip() != "":
            supplier = Supplier.query.filter_by(id=int(supplier_id), shop_id=shop_id).first()
            if supplier is None:
                raise ValueError("Selected supplier not found for this shop.")
            product.preferred_supplier_id = supplier.id
        else:
            product.preferred_supplier_id = None

        if lead_time_days is not None and str(lead_time_days).strip() != "":
            lt = int(lead_time_days)
            if lt < 1 or lt > 365:
                raise ValueError("Lead time days must be between 1 and 365.")
            product.lead_time_days = lt

        if safety_stock is not None and str(safety_stock).strip() != "":
            ss = _to_decimal(safety_stock, "safety stock").quantize(QTY_PLACES, rounding=ROUND_HALF_UP)
            if ss < 0:
                raise ValueError("Safety stock cannot be negative.")
            product.safety_stock = ss
        elif safety_stock == "":
            product.safety_stock = None

        db.session.commit()
        return product
    except Exception:
        db.session.rollback()
        raise


# ---------------------------------------------------------------------------
# Phase 4: Purchase Order Management
# ---------------------------------------------------------------------------

def _generate_order_number(shop_id):
    today_tag = datetime.utcnow().strftime("%Y%m%d")
    count = PurchaseOrder.query.filter_by(shop_id=shop_id).count()
    candidate = f"PO-{shop_id}-{today_tag}-{count + 1:03d}"
    while PurchaseOrder.query.filter_by(shop_id=shop_id, order_number=candidate).first() is not None:
        count += 1
        candidate = f"PO-{shop_id}-{today_tag}-{count + 1:03d}"
    return candidate


def _recompute_order_total(po):
    total = sum((_round_money(it.total_amount) for it in po.items), Decimal("0.00"))
    po.total_amount = _round_money(total)


def create_purchase_order(
    shop_id,
    items_spec,
    supplier_id=None,
    notes=None,
    status="Draft",
):
    if status not in ("Draft", "Ordered"):
        raise ValueError("New purchase order status must be Draft or Ordered.")
    if not isinstance(items_spec, list) or not items_spec:
        raise ValueError("Purchase order must contain at least one product.")

    try:
        supplier = None
        if supplier_id is not None and str(supplier_id).strip() != "":
            supplier = Supplier.query.filter_by(id=int(supplier_id), shop_id=shop_id).first()
            if supplier is None:
                raise ValueError("Supplier not found for this shop.")

        if status == "Ordered" and supplier is None:
            raise ValueError("Select a supplier before marking the order as Ordered.")

        # Aggregate duplicate product entries cleanly
        merged_items = {}
        ordered_pids = []
        for entry in items_spec:
            pid = int(entry["product_id"])
            qty = _to_decimal(entry["ordered_quantity"], "ordered quantity").quantize(QTY_PLACES, rounding=ROUND_HALF_UP)
            if qty <= 0:
                raise ValueError("Ordered quantity must be positive.")

            raw_price = entry.get("purchase_price")
            price = None
            if raw_price is not None and str(raw_price).strip() != "":
                price = _to_decimal(raw_price, "purchase price").quantize(MONEY_PLACES, rounding=ROUND_HALF_UP)
                if price < 0:
                    raise ValueError("Purchase price cannot be negative.")

            if pid in merged_items:
                merged_items[pid]["qty"] += qty
                if price is not None:
                    merged_items[pid]["price"] = price
            else:
                merged_items[pid] = {"qty": qty, "price": price}
                ordered_pids.append(pid)

        po = PurchaseOrder(
            shop_id=shop_id,
            supplier_id=supplier.id if supplier else None,
            order_number=_generate_order_number(shop_id),
            status=status,
            ordered_at=datetime.utcnow() if status == "Ordered" else None,
            notes=(notes or "").strip() or None,
            total_amount=Decimal("0.00"),
        )
        db.session.add(po)
        db.session.flush()

        grand_total = Decimal("0.00")
        for pid in ordered_pids:
            product = Product.query.filter_by(id=pid, shop_id=shop_id).first()
            if product is None:
                raise ValueError(f"Product #{pid} not found for this shop.")

            spec = merged_items[pid]
            unit_price = (
                spec["price"]
                if spec["price"] is not None
                else (_round_money(product.cost_price) if product.cost_price is not None else Decimal("0.00"))
            )
            line_total = _round_money(spec["qty"] * unit_price)
            grand_total += line_total

            db.session.add(
                PurchaseOrderItem(
                    purchase_order_id=po.id,
                    product_id=product.id,
                    ordered_quantity=spec["qty"],
                    received_quantity=Decimal("0.000"),
                    purchase_price=unit_price,
                    total_amount=line_total,
                )
            )

        po.total_amount = _round_money(grand_total)
        db.session.commit()
        return po
    except Exception:
        db.session.rollback()
        raise


def update_draft_purchase_order(
    shop_id,
    po_id,
    items_updates=None,
    add_items=None,
    supplier_id=None,
    notes=None,
):
    """Edit quantities, prices, supplier, or add products on a Draft purchase order."""
    try:
        po = (
            PurchaseOrder.query
            .options(selectinload(PurchaseOrder.items))
            .filter_by(id=int(po_id), shop_id=shop_id)
            .with_for_update()
            .first()
        )
        if po is None:
            raise ValueError("Purchase order not found.")
        if po.status != "Draft":
            raise ValueError("Only Draft purchase orders can be edited.")

        if supplier_id is not None:
            if str(supplier_id).strip() == "":
                po.supplier_id = None
            else:
                supplier = Supplier.query.filter_by(id=int(supplier_id), shop_id=shop_id).first()
                if supplier is None:
                    raise ValueError("Supplier not found for this shop.")
                po.supplier_id = supplier.id

        if notes is not None:
            po.notes = notes.strip() or None

        existing_by_id = {it.id: it for it in po.items}
        existing_by_pid = {it.product_id: it for it in po.items}

        for upd in (items_updates or []):
            item = existing_by_id.get(int(upd["item_id"])) if upd.get("item_id") else existing_by_pid.get(int(upd["product_id"]))
            if item is None:
                raise ValueError("Order item not found.")
            if upd.get("remove"):
                db.session.delete(item)
                po.items.remove(item)
                continue

            if upd.get("ordered_quantity") is not None:
                qty = _to_decimal(upd["ordered_quantity"], "ordered quantity").quantize(QTY_PLACES, rounding=ROUND_HALF_UP)
                if qty <= 0:
                    raise ValueError("Ordered quantity must be positive.")
                item.ordered_quantity = qty

            if upd.get("purchase_price") is not None and str(upd["purchase_price"]).strip() != "":
                price = _to_decimal(upd["purchase_price"], "purchase price").quantize(MONEY_PLACES, rounding=ROUND_HALF_UP)
                if price < 0:
                    raise ValueError("Purchase price cannot be negative.")
                item.purchase_price = price

            item.total_amount = _round_money(Decimal(str(item.ordered_quantity)) * Decimal(str(item.purchase_price)))

        for add_spec in (add_items or []):
            pid = int(add_spec["product_id"])
            product = Product.query.filter_by(id=pid, shop_id=shop_id).first()
            if product is None:
                raise ValueError("Product not found for this shop.")
            qty = _to_decimal(add_spec["ordered_quantity"], "ordered quantity").quantize(QTY_PLACES, rounding=ROUND_HALF_UP)
            if qty <= 0:
                raise ValueError("Ordered quantity must be positive.")

            raw_price = add_spec.get("purchase_price")
            if raw_price is not None and str(raw_price).strip() != "":
                price = _to_decimal(raw_price, "purchase price").quantize(MONEY_PLACES, rounding=ROUND_HALF_UP)
                if price < 0:
                    raise ValueError("Purchase price cannot be negative.")
            else:
                price = _round_money(product.cost_price) if product.cost_price is not None else Decimal("0.00")

            existing = existing_by_pid.get(pid)
            if existing is not None:
                mode = add_spec.get("mode", "add")
                existing.ordered_quantity = _round_qty(
                    Decimal(str(existing.ordered_quantity)) + qty if mode == "add" else qty
                )
                if raw_price is not None and str(raw_price).strip() != "":
                    existing.purchase_price = price
                existing.total_amount = _round_money(Decimal(str(existing.ordered_quantity)) * Decimal(str(existing.purchase_price)))
            else:
                new_item = PurchaseOrderItem(
                    purchase_order_id=po.id,
                    product_id=product.id,
                    ordered_quantity=qty,
                    received_quantity=Decimal("0.000"),
                    purchase_price=price,
                    total_amount=_round_money(qty * price),
                )
                db.session.add(new_item)
                po.items.append(new_item)
                existing_by_pid[pid] = new_item

        if not po.items:
            raise ValueError("Purchase order cannot be empty.")

        _recompute_order_total(po)
        db.session.commit()
        return po
    except Exception:
        db.session.rollback()
        raise


def mark_purchase_order_ordered(shop_id, po_id, supplier_id=None):
    """Transition Draft PO -> Ordered. Never updates inventory stock."""
    try:
        po = (
            PurchaseOrder.query
            .options(selectinload(PurchaseOrder.items))
            .filter_by(id=int(po_id), shop_id=shop_id)
            .with_for_update()
            .first()
        )
        if po is None:
            raise ValueError("Purchase order not found.")
        if po.status != "Draft":
            raise ValueError(f"Cannot mark order as Ordered from status '{po.status}'.")
        if not po.items:
            raise ValueError("Cannot send an empty purchase order.")

        if supplier_id is not None and str(supplier_id).strip() != "":
            supplier = Supplier.query.filter_by(id=int(supplier_id), shop_id=shop_id).first()
            if supplier is None:
                raise ValueError("Supplier not found for this shop.")
            po.supplier_id = supplier.id

        if po.supplier_id is None:
            raise ValueError("Assign a supplier before marking this order as Ordered.")

        po.status = "Ordered"
        po.ordered_at = datetime.utcnow()
        db.session.commit()
        return po
    except Exception:
        db.session.rollback()
        raise


def cancel_purchase_order(shop_id, po_id):
    """Cancel a Draft or Ordered PO. Disallowed once stock has been received."""
    try:
        po = PurchaseOrder.query.filter_by(id=int(po_id), shop_id=shop_id).with_for_update().first()
        if po is None:
            raise ValueError("Purchase order not found.")
        if po.status not in ("Draft", "Ordered"):
            raise ValueError(f"Cannot cancel a purchase order with status '{po.status}'.")

        po.status = "Cancelled"
        db.session.commit()
        return po
    except Exception:
        db.session.rollback()
        raise


# ---------------------------------------------------------------------------
# Phase 5: Receiving Goods
# ---------------------------------------------------------------------------

def receive_purchase_order_goods(
    shop_id,
    po_id,
    receipts_spec,
    user_id=None,
    idempotency_key=None,
    notes=None,
):
    """
    Record confirmed received quantities (supporting partial deliveries) cleanly
    inside a single database transaction:
    - Rejects Draft / Received / Cancelled orders.
    - Prevents duplicate submissions via idempotency_key & 15s signature check.
    - Rejects negative, non-finite, zero-total, or excessive (> remaining) quantities.
    - Updates Product.stock_quantity ONLY here, and updates Product.cost_price
      ONLY when a verified positive unit purchase price is known.
    """
    if not isinstance(receipts_spec, list) or not receipts_spec:
        raise ValueError("Provide at least one received quantity.")

    clean_key = (idempotency_key or "").strip()[:64] or None

    try:
        po = (
            PurchaseOrder.query
            .options(selectinload(PurchaseOrder.items))
            .filter_by(id=int(po_id), shop_id=shop_id)
            .with_for_update()
            .first()
        )
        if po is None:
            raise ValueError("Purchase order not found.")
        if po.status in ("Draft", "Cancelled"):
            raise ValueError(f"Cannot receive goods for a '{po.status}' purchase order.")
        if po.status == "Received":
            raise DuplicateReceiptError("All items on this purchase order have already been received.")

        if clean_key:
            prior_key = PurchaseReceipt.query.filter_by(
                purchase_order_id=po.id,
                shop_id=shop_id,
                idempotency_key=clean_key,
            ).first()
            if prior_key is not None:
                raise DuplicateReceiptError("This goods receipt has already been recorded.")

        items_by_id = {it.id: it for it in po.items}
        items_by_pid = {it.product_id: it for it in po.items}

        parsed_receipts = []
        seen_item_ids = set()

        for entry in receipts_spec:
            item = None
            if entry.get("item_id") is not None:
                item = items_by_id.get(int(entry["item_id"]))
            elif entry.get("product_id") is not None:
                item = items_by_pid.get(int(entry["product_id"]))

            if item is None:
                raise ValueError("Order item not found on this purchase order.")
            if item.id in seen_item_ids:
                raise ValueError("Duplicate item entry in receiving request.")
            seen_item_ids.add(item.id)

            recv_qty = _to_decimal(entry["received_quantity"], "received quantity").quantize(
                QTY_PLACES, rounding=ROUND_HALF_UP
            )
            if recv_qty < 0:
                raise ValueError("Received quantity cannot be negative.")
            if recv_qty == 0:
                continue

            ordered = _round_qty(item.ordered_quantity)
            already = _round_qty(item.received_quantity)
            remaining = ordered - already
            if recv_qty > remaining:
                product_name = item.product.name if item.product else f"Product #{item.product_id}"
                raise ValueError(
                    f"Cannot receive {recv_qty} for {product_name}: only {remaining} remaining."
                )

            raw_cost = entry.get("purchase_price")
            confirmed_cost = None
            if raw_cost is not None and str(raw_cost).strip() != "":
                confirmed_cost = _to_decimal(raw_cost, "purchase price").quantize(
                    MONEY_PLACES, rounding=ROUND_HALF_UP
                )
                if confirmed_cost <= 0:
                    raise ValueError("Confirmed purchase price must be greater than zero.")

            parsed_receipts.append({
                "item": item,
                "recv_qty": recv_qty,
                "confirmed_cost": confirmed_cost,
            })

        if not parsed_receipts:
            raise ValueError("Enter a positive received quantity for at least one product.")

        signature = sorted(
            [it_info["item"].product_id, str(it_info["recv_qty"]), str(it_info["confirmed_cost"] or "")]
            for it_info in parsed_receipts
        )
        cutoff = datetime.utcnow() - timedelta(seconds=DUPLICATE_RECEIPT_WINDOW_SECONDS)
        recent_receipts = PurchaseReceipt.query.filter(
            PurchaseReceipt.purchase_order_id == po.id,
            PurchaseReceipt.shop_id == shop_id,
            PurchaseReceipt.created_at >= cutoff,
        ).all()
        for rr in recent_receipts:
            if rr.items_summary == signature:
                raise DuplicateReceiptError(
                    "Identical goods receipt was just recorded. Duplicate receipt prevented."
                )

        # Apply inventory & purchase cost updates atomically
        for info in parsed_receipts:
            item = info["item"]
            recv_qty = info["recv_qty"]
            confirmed_cost = info["confirmed_cost"]

            product = Product.query.filter_by(id=item.product_id, shop_id=shop_id).with_for_update().first()
            if product is None:
                raise ValueError("Linked product not found.")

            item.received_quantity = _round_qty(Decimal(str(item.received_quantity)) + recv_qty)
            if confirmed_cost is not None:
                item.purchase_price = confirmed_cost
                item.total_amount = _round_money(Decimal(str(item.ordered_quantity)) * confirmed_cost)

            product.stock_quantity = _round_qty(Decimal(str(product.stock_quantity or 0)) + recv_qty)

            # Update Product.cost_price ONLY from verified positive received price
            verified_unit_cost = confirmed_cost or (
                _round_money(item.purchase_price) if Decimal(str(item.purchase_price or 0)) > 0 else None
            )
            if verified_unit_cost is not None and verified_unit_cost > 0:
                product.cost_price = verified_unit_cost

        _recompute_order_total(po)
        all_received = all(
            _round_qty(it.received_quantity) >= _round_qty(it.ordered_quantity)
            for it in po.items
        )
        po.status = "Received" if all_received else "Partially Received"

        receipt = PurchaseReceipt(
            purchase_order_id=po.id,
            shop_id=shop_id,
            received_by_user_id=user_id,
            idempotency_key=clean_key,
            notes=(notes or "").strip() or None,
            items_summary=signature,
        )
        db.session.add(receipt)
        db.session.commit()
        return po, receipt
    except Exception:
        db.session.rollback()
        raise
