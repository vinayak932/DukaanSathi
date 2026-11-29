from decimal import Decimal

from sqlalchemy.orm import joinedload

from database.models import PurchaseOrder, Shop, Supplier
from services.conversation import (
    CANCEL_PHRASES,
    NO_PHRASES,
    YES_PHRASES,
    check_conversational_interruption,
)
from services.conversation_interpreter import interpret_conversation_reply
from services.conversation_store import (
    finish_conversation,
    get_active_conversation,
    save_conversation,
)
from services.entity_extractor import normalize, strip_assistant_vocative
from services.entity_resolver import resolve_product_item
from services.purchase_service import (
    create_purchase_order,
    mark_purchase_order_ordered,
    update_draft_purchase_order,
)
from services.reorder_service import get_shop_reorder_recommendations
from services.supplier_comm import get_default_supplier_channel


def _match_supplier(spoken_name, suppliers):
    if not spoken_name or not suppliers:
        return None
    target = normalize(spoken_name)
    for sup in suppliers:
        if normalize(sup.supplier_name) == target:
            return sup
    for sup in suppliers:
        sn = normalize(sup.supplier_name)
        if target in sn or sn in target:
            return sup
    return None


def handle_reorder_recommendation_query(shop_id, products, nlu_result, transcript):
    entities = nlu_result.get("entities") or {}
    items = entities.get("items") or []
    spoken_product = items[0].get("product") if items else None

    plan = get_shop_reorder_recommendations(shop_id)
    by_pid = {row["product_id"]: row for row in plan["all_products"]}

    if spoken_product or transcript:
        resolved = resolve_product_item(
            {"product": spoken_product or strip_assistant_vocative(transcript)},
            products,
        )
        if resolved["product_status"] == "FOUND" and resolved["product"] is not None:
            row = by_pid.get(resolved["product"].id)
            if not row:
                return {"status": "QUERY_COMPLETED", "response": "Product reorder details nahi mil paayi."}
            if row["suggested_quantity"] > 0:
                demand_note = (
                    f"estimated rozana bikri {row['estimated_daily_demand']} {row['unit']}"
                    if row["demand_reliable"] and row["estimated_daily_demand"] is not None
                    else "sales history kam hai (threshold ke hisab se)"
                )
                return {
                    "status": "QUERY_COMPLETED",
                    "response": (
                        f"{row['name']} ka actual stock {row['actual_stock']} {row['unit']} hai "
                        f"({demand_note}). Lagbhag {row['suggested_quantity']} {row['unit']} order karna sahi rahega."
                    ),
                    "details": {
                        "actual_stock": str(row["actual_stock"]),
                        "suggested_quantity": str(row["suggested_quantity"]),
                        "reorder_point": str(row["reorder_point"]) if row["reorder_point"] is not None else None,
                    },
                }
            return {
                "status": "QUERY_COMPLETED",
                "response": f"{row['name']} ka actual stock {row['actual_stock']} {row['unit']} hai, abhi naya order zaroori nahi hai.",
            }
        if resolved["product_status"] == "AMBIGUOUS":
            names = ", ".join(p.name for p in resolved["product_candidates"])
            return {"status": "NEEDS_CLARIFICATION", "response": f"Kaunse product ke liye order dekhna hai: {names}?"}
        if spoken_product:
            return {"status": "NOT_FOUND", "response": f"{spoken_product} inventory mein nahi mila."}

    low = plan["low_stock_items"]
    if not low:
        return {"status": "QUERY_COMPLETED", "response": "Abhi koi product low-stock ya reorder level ke neeche nahi hai."}

    snippets = ", ".join(
        f"{r['name']} (stock {r['actual_stock']} {r['unit']}, suggest {r['suggested_quantity']} {r['unit']})"
        for r in low[:4]
    )
    return {
        "status": "QUERY_COMPLETED",
        "response": f"{len(low)} products order karne layak hain: {snippets}.",
    }


def handle_receiving_status_query(shop_id):
    orders = (
        PurchaseOrder.query
        .options(joinedload(PurchaseOrder.items), joinedload(PurchaseOrder.supplier))
        .filter(PurchaseOrder.shop_id == shop_id, PurchaseOrder.status != "Cancelled")
        .order_by(PurchaseOrder.created_at.desc())
        .limit(3)
        .all()
    )
    if not orders:
        return {"status": "QUERY_COMPLETED", "response": "Abhi koi purchase order record nahi hai."}

    latest = orders[0]
    parts = []
    for it in latest.items[:4]:
        name = it.product.name if it.product else f"Product #{it.product_id}"
        unit = it.product.unit if it.product else ""
        parts.append(f"{name}: {it.received_quantity}/{it.ordered_quantity} {unit} received")
    return {
        "status": "QUERY_COMPLETED",
        "response": f"Latest order {latest.order_number} ({latest.status}) mein {', '.join(parts)}.",
    }


def begin_purchase_conversation(user_id, shop_id, user_role, nlu_result, transcript, products):
    if user_role != "owner":
        return {
            "status": "PERMISSION_DENIED",
            "response": "Purchase order sirf shop owner hi bana ya bhej sakta hai.",
        }

    entities = nlu_result.get("entities") or {}
    op = entities.get("query_type")
    if op not in ("create_draft", "add_to_draft", "send_order"):
        lowered = normalize(strip_assistant_vocative(transcript))
        if "add" in lowered or "jod" in lowered or "aur" in lowered:
            op = "add_to_draft"
        elif "bhej" in lowered or "send" in lowered or "taiyar" in lowered:
            op = "send_order"
        else:
            op = "create_draft"

    suppliers = Supplier.query.filter_by(shop_id=shop_id).order_by(Supplier.supplier_name.asc()).all()
    spoken_supplier = entities.get("supplier")
    matched_sup = _match_supplier(spoken_supplier, suppliers) if spoken_supplier else None

    if op == "create_draft":
        draft_items = []
        raw_items = entities.get("items") or []
        if raw_items:
            for raw in raw_items:
                res = resolve_product_item(raw, products)
                if res["product_status"] == "AMBIGUOUS":
                    names = ", ".join(p.name for p in res["product_candidates"])
                    return {"status": "NEEDS_CLARIFICATION", "response": f"Kaunsa product order list mein daalna hai: {names}?"}
                if res["product"] is not None:
                    qty = res.get("quantity") or Decimal("1.000")
                    draft_items.append({
                        "product_id": res["product"].id,
                        "product_name": res["product"].name,
                        "unit": res["product"].unit,
                        "ordered_quantity": str(qty),
                    })
        else:
            plan = get_shop_reorder_recommendations(shop_id)
            for row in plan["low_stock_items"]:
                qty = row["suggested_quantity"] if row["suggested_quantity"] > 0 else Decimal("1.000")
                draft_items.append({
                    "product_id": row["product_id"],
                    "product_name": row["name"],
                    "unit": row["unit"],
                    "ordered_quantity": str(qty),
                })

        if not draft_items:
            return {
                "status": "QUERY_COMPLETED",
                "response": "Abhi koi low-stock product nahi hai. Kisi product ka naam aur quantity bolkar purchase order banwa sakte hain.",
            }

        pending = {
            "type": "purchase_order",
            "op": "create_draft",
            "items": draft_items,
            "supplier_id": matched_sup.id if matched_sup else None,
            "supplier_name": matched_sup.supplier_name if matched_sup else None,
            "awaiting": "confirm_purchase",
        }
        save_conversation(user_id, shop_id, pending)
        summary = ", ".join(f"{it['product_name']} ({it['ordered_quantity']} {it['unit']})" for it in draft_items[:4])
        return {
            "status": "CONTINUE",
            "pending": pending,
            "response": f"Purchase list taiyar hai: {summary}. Kya main Draft Purchase Order create kar doon? Haan ya nahi bataiye.",
        }

    if op == "add_to_draft":
        raw_items = entities.get("items") or []
        if not raw_items:
            return {"status": "NEEDS_CLARIFICATION", "response": "Order mein kaunsa product aur kitni quantity add karni hai?"}

        resolved_list = []
        for raw in raw_items:
            res = resolve_product_item(raw, products)
            if res["product_status"] == "AMBIGUOUS":
                names = ", ".join(p.name for p in res["product_candidates"])
                return {"status": "NEEDS_CLARIFICATION", "response": f"Kaunsa product add karna hai: {names}?"}
            if res["product"] is None:
                return {"status": "NOT_FOUND", "response": "Ye product inventory mein nahi mila."}
            qty = res.get("quantity")
            if qty is None or Decimal(str(qty)) <= 0:
                return {"status": "NEEDS_CLARIFICATION", "response": f"{res['product'].name} ki kitni quantity add karni hai?"}
            resolved_list.append({
                "product_id": res["product"].id,
                "product_name": res["product"].name,
                "unit": res["product"].unit,
                "ordered_quantity": str(qty),
            })

        draft_po = (
            PurchaseOrder.query
            .filter_by(shop_id=shop_id, status="Draft")
            .order_by(PurchaseOrder.created_at.desc())
            .first()
        )
        pending = {
            "type": "purchase_order",
            "op": "add_to_draft" if draft_po else "create_draft",
            "po_id": draft_po.id if draft_po else None,
            "order_number": draft_po.order_number if draft_po else None,
            "items": resolved_list,
            "supplier_id": draft_po.supplier_id if draft_po else (matched_sup.id if matched_sup else None),
            "awaiting": "confirm_purchase",
        }
        save_conversation(user_id, shop_id, pending)
        summary = ", ".join(f"{it['product_name']} {it['ordered_quantity']} {it['unit']}" for it in resolved_list)
        target_label = f"Draft order {draft_po.order_number}" if draft_po else "naye Draft order"
        return {
            "status": "CONTINUE",
            "pending": pending,
            "response": f"{target_label} mein {summary} add kar doon? Haan ya nahi bataiye.",
        }

    # send_order
    draft_po = (
        PurchaseOrder.query
        .options(joinedload(PurchaseOrder.supplier), joinedload(PurchaseOrder.items))
        .filter_by(shop_id=shop_id, status="Draft")
        .order_by(PurchaseOrder.created_at.desc())
        .first()
    )
    if draft_po is None:
        return {"status": "QUERY_COMPLETED", "response": "Abhi bhejne ke liye koi Draft purchase order nahi hai. Pehle purchase list banayein."}

    supplier_id = matched_sup.id if matched_sup else draft_po.supplier_id
    supplier_name = matched_sup.supplier_name if matched_sup else (draft_po.supplier.supplier_name if draft_po.supplier else None)
    if supplier_id is None:
        if not suppliers:
            return {"status": "QUERY_COMPLETED", "response": "Abhi koi supplier registered nahi hai. Pehle Suppliers page se supplier add kijiye."}
        names = ", ".join(s.supplier_name for s in suppliers[:5])
        pending = {
            "type": "purchase_order",
            "op": "send_order",
            "po_id": draft_po.id,
            "order_number": draft_po.order_number,
            "supplier_id": None,
            "awaiting": "supplier_selection",
        }
        save_conversation(user_id, shop_id, pending)
        return {
            "status": "CONTINUE",
            "pending": pending,
            "response": f"Order {draft_po.order_number} kis supplier ko bhejna hai? ({names})",
        }

    pending = {
        "type": "purchase_order",
        "op": "send_order",
        "po_id": draft_po.id,
        "order_number": draft_po.order_number,
        "supplier_id": supplier_id,
        "supplier_name": supplier_name,
        "awaiting": "confirm_purchase",
    }
    save_conversation(user_id, shop_id, pending)
    return {
        "status": "CONTINUE",
        "pending": pending,
        "response": (
            f"Order {draft_po.order_number} ko supplier {supplier_name} ke liye Ordered mark kar doon? "
            "Haan ya nahi bataiye."
        ),
    }


def handle_purchase_reply(user_id, shop_id, user_role, reply):
    pending = get_active_conversation(user_id, shop_id)
    if pending is None or pending.get("type") != "purchase_order":
        return {"status": "NO_PENDING", "response": "Koi purchase order confirmation pending nahi hai."}

    answer = normalize(reply)
    if answer in CANCEL_PHRASES or answer in NO_PHRASES:
        finish_conversation(user_id, shop_id, status="cancelled")
        return {"status": "CANCELLED", "response": "Theek hai, purchase order action cancel kar diya."}

    if pending.get("awaiting") == "supplier_selection":
        suppliers = Supplier.query.filter_by(shop_id=shop_id).all()
        sup = _match_supplier(strip_assistant_vocative(reply), suppliers)
        if sup is None:
            interruption = check_conversational_interruption(reply, pending)
            if interruption is not None:
                return interruption
            return {"status": "NEEDS_CLARIFICATION", "response": "Supplier ka naam samajh nahi aaya. Kripya dobara bataiye."}
        pending["supplier_id"] = sup.id
        pending["supplier_name"] = sup.supplier_name
        pending["awaiting"] = "confirm_purchase"
        save_conversation(user_id, shop_id, pending)
        return {
            "status": "CONTINUE",
            "pending": pending,
            "response": f"Order {pending['order_number']} supplier {sup.supplier_name} ke liye Ordered mark kar doon? Haan ya nahi bataiye.",
        }

    approved = answer in YES_PHRASES
    if not approved:
        interp = interpret_conversation_reply(reply, pending)
        if interp["confidence"] in {"high", "medium"}:
            if interp["action"] == "approve":
                approved = True
            elif interp["action"] in ("reject", "cancel"):
                finish_conversation(user_id, shop_id, status="cancelled")
                return {"status": "CANCELLED", "response": "Theek hai, purchase order action cancel kar diya."}

    if not approved:
        interruption = check_conversational_interruption(reply, pending)
        if interruption is not None:
            return interruption
        return {"status": "NEEDS_CLARIFICATION", "response": "Kripya haan ya nahi mein confirm kijiye."}

    if user_role != "owner":
        finish_conversation(user_id, shop_id, status="cancelled")
        return {"status": "PERMISSION_DENIED", "response": "Sirf shop owner hi purchase order confirm kar sakta hai."}

    op = pending.get("op")
    try:
        if op == "create_draft":
            po = create_purchase_order(
                shop_id=shop_id,
                items_spec=[
                    {"product_id": it["product_id"], "ordered_quantity": it["ordered_quantity"]}
                    for it in pending.get("items", [])
                ],
                supplier_id=pending.get("supplier_id"),
                status="Draft",
            )
            finish_conversation(user_id, shop_id, status="completed")
            return {
                "status": "COMPLETED",
                "response": f"Draft purchase order {po.order_number} ban gaya hai (₹{po.total_amount}). Purchases page se review ya bhej sakte hain.",
                "details": {"po_id": po.id, "order_number": po.order_number, "status": po.status},
            }

        if op == "add_to_draft":
            po = update_draft_purchase_order(
                shop_id=shop_id,
                po_id=pending["po_id"],
                add_items=[
                    {"product_id": it["product_id"], "ordered_quantity": it["ordered_quantity"], "mode": "add"}
                    for it in pending.get("items", [])
                ],
            )
            finish_conversation(user_id, shop_id, status="completed")
            return {
                "status": "COMPLETED",
                "response": f"Order {po.order_number} update ho gaya hai. Naya estimated total ₹{po.total_amount} hai.",
                "details": {"po_id": po.id, "order_number": po.order_number, "status": po.status},
            }

        if op == "send_order":
            po = mark_purchase_order_ordered(
                shop_id=shop_id,
                po_id=pending["po_id"],
                supplier_id=pending.get("supplier_id"),
            )
            shop = Shop.query.filter_by(id=shop_id).first()
            dispatch = get_default_supplier_channel().prepare_order_dispatch(
                po, shop.shop_name if shop else "DukaanSathi Shop"
            )
            finish_conversation(user_id, shop_id, status="completed")
            return {
                "status": "COMPLETED",
                "response": (
                    f"Order {po.order_number} Ordered mark ho gaya hai. "
                    "Purchases page par WhatsApp ya download link taiyar hai (stock tab badhega jab maal receive hoga)."
                ),
                "details": {
                    "po_id": po.id,
                    "order_number": po.order_number,
                    "status": po.status,
                    "whatsapp_valid": dispatch["whatsapp_valid"],
                },
            }
    except ValueError as err:
        finish_conversation(user_id, shop_id, status="cancelled")
        return {"status": "ERROR", "response": str(err)}

    finish_conversation(user_id, shop_id, status="cancelled")
    return {"status": "ERROR", "response": "Purchase order action poora nahi ho paaya."}
