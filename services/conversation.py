from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from services.entity_extractor import (
    normalize,
    normalize_product_phrase,
    extract_quantity,
    extract_payment_method,
    extract_amount,
    find_product_match,
    convert_quantity_to_product_unit,
    normalize_unit,
)
from services.entity_resolver import (
    resolve_customer_entity,
    resolve_product_item,
)
from services.slot_extractor import extract_conversation_slots
from services.conversation_interpreter import interpret_conversation_reply


_INTERRUPTION_GREETING_RESPONSES = {
    "kaise ho": "Main bilkul theek hoon! Aap kaise hain? Jab ready ho, original sale poori kar sakte hain.",
    "aap kaise ho": "Main bilkul theek hoon! Aap kaise hain? Bataiye, pichhli sale aage badhayein?",
    "kya haal hai": "Sab badhiya hai! Aap batayein, kya aap pichhli sale continue karna chahenge?",
    "how are you": "Main bilkul theek hoon! Aap kaise hain? Aap apni sale continue kar sakte hain.",
}


def check_conversational_interruption(reply, pending):
    """
    Detect conversational interruptions (greetings or out-of-scope chat)
    without discarding pending transaction state.
    """
    stripped_raw = normalize(reply)
    for prefix in ("chotu ji ", "chhotu ji ", "chotu ", "chhotu ", "छोटू जी ", "छोटू "):
        if stripped_raw.startswith(prefix):
            stripped_raw = stripped_raw[len(prefix):].strip()
            break
    for suffix in (" chotu ji", " chhotu ji", " chotu", " chhotu", " छोटू जी", " छोटू"):
        if stripped_raw.endswith(suffix):
            stripped_raw = stripped_raw[:-len(suffix)].strip()
            break

    if stripped_raw in _INTERRUPTION_GREETING_RESPONSES:
        return {
            "status": "CONVERSATIONAL_INTERRUPTION",
            "pending": pending,
            "response": _INTERRUPTION_GREETING_RESPONSES[stripped_raw],
        }

    from services.intent_parser import detect_intent
    from services.nlu_service import understand_user_message

    rule = detect_intent(reply)
    if rule.get("intent") == "greeting" and rule.get("confidence") == "high":
        return {
            "status": "CONVERSATIONAL_INTERRUPTION",
            "pending": pending,
            "response": "Namaste! Main theek hoon. Jab aap taiyaar hon, pichhli sale aage badha sakte hain.",
        }

    nlu = understand_user_message(reply, context=pending)
    if nlu.get("intent") in ("greeting", "out_of_scope") and nlu.get("response"):
        return {
            "status": "CONVERSATIONAL_INTERRUPTION",
            "pending": pending,
            "response": nlu["response"],
        }
    return None


YES_PHRASES = {
    "yes", "y", "ok", "okay", "confirm", "confirmed", "theek hai", "thik hai",
    "haan", "ha", "han", "ji", "bilkul", "kar do", "add kar do",
    "haan kar do", "haan add kar do", "confirm kar do", "haan confirm",
    "हाँ", "हां", "जी", "बिल्कुल", "ठीक है", "कन्फर्म",
    "हाँ कर दो", "हां कर दो", "हाँ जोड़ दो", "हां जोड़ दो",
    "जी कर दो", "जी कर दीजिए",
}

NO_PHRASES = {
    "nahi", "nahin", "na", "no", "n",
    "mat karo", "nahi chahiye",
    "नहीं", "नही", "ना",
    "नहीं करो", "मत करो",
}

CANCEL_PHRASES = {
    "cancel", "cancel it", "cancel this", "ok cancel", "okay cancel",
    "ok cancel it", "okay cancel it", "cancel the sale", "cancel the transaction",
    "stop",
    "cancel karo", "cancel kar do", "chhod do", "chod do", "rehne do",
    "radd karo", "radd kar do", "band karo",
    "कैंसल", "कैंसल कर दो", "रद्द करो", "रद्द कर दो",
    "छोड़ दो", "छोड़ दो", "रहने दो", "बंद करो",
    "कैंसिल", "कैंसिल करो", "कैंसिल कर दो", "कैंसिल कर दे",
    "ऑर्डर कैंसिल", "ऑर्डर कैंसिल करो", "ऑर्डर कैंसिल कर दो",
    "ऑर्डर कैंसिल कर दे", "ऑर्डर को कैंसिल कर दो",
}


def _make_item(
    product=None,
    quantity=None,
    unit=None,
    candidates=None,
    product_id=None,
    product_name=None,
    product_status=None,
    pack_id=None,
    pack_name=None,
    pack_quantity=None,
    pack_price=None,
    amount=None,
    unit_converted=False,
    unit_incompatible=False,
):
    return {
        "product_id": product_id or (product.id if product else None),
        "product_name": product_name or (product.name if product else None),
        "product_status": product_status or ("FOUND" if product else "NOT_PROVIDED"),
        "quantity": str(quantity) if quantity is not None else None,
        "unit": unit or (product.unit if product else None),
        "candidate_product_ids": [p.id for p in (candidates or [])],
        "pack_id": pack_id,
        "pack_name": pack_name,
        "pack_quantity": str(pack_quantity) if pack_quantity is not None else None,
        "pack_price": str(pack_price) if pack_price is not None else None,
        "amount": str(amount) if amount is not None else None,
        "unit_converted": bool(unit_converted),
        "unit_incompatible": bool(unit_incompatible),
    }


def _get_items(pending):
    """Support both new multi-item and older single-item conversations."""
    if "items" in pending:
        return pending["items"]

    item = {
        "product_id": pending.get("product_id"),
        "quantity": pending.get("quantity"),
        "unit": pending.get("unit"),
        "candidate_product_ids": pending.get("candidate_product_ids", []),
        "pack_id": pending.get("pack_id"),
        "pack_name": pending.get("pack_name"),
    }

    pending["items"] = [item]
    pending["current_item_index"] = 0
    return pending["items"]


def start_sale_conversation(entities):
    """
    Start a sale using already resolved entities.
    Supports both multi-item and legacy single-item formats.
    """
    pending_items = []
    raw_items = entities.get("items")

    if raw_items:
        for raw in raw_items:
            pending_items.append(
                _make_item(
                    product=raw.get("product"),
                    product_id=raw.get("product_id"),
                    quantity=raw.get("quantity"),
                    unit=raw.get("unit"),
                    candidates=raw.get("product_candidates"),
                    product_name=raw.get("product_name"),
                    product_status=raw.get("product_status"),
                    pack_id=raw.get("pack_id"),
                    pack_name=raw.get("pack_name"),
                    pack_quantity=raw.get("pack_quantity"),
                    pack_price=raw.get("pack_price"),
                    unit_converted=raw.get("unit_converted", False),
                    unit_incompatible=raw.get("unit_incompatible", False),
                )
            )
    else:
        pending_items.append(
            _make_item(
                product=entities.get("product"),
                quantity=entities.get("quantity"),
                unit=entities.get("unit"),
                candidates=entities.get("product_candidates"),
            )
        )

    customer = entities.get("customer")
    customer_candidates = entities.get("customer_candidates") or []

    pending = {
        "action": "record_sale",
        "awaiting": None,
        "items": pending_items,
        "current_item_index": 0,
        "customer_id": customer.id if customer else None,
        "customer_name": (
            entities.get("customer_name")
            or (customer if isinstance(customer, str) else None)
        ),
        "customer_status": entities.get("customer_status") or (
            "FOUND" if customer else "NOT_PROVIDED"
        ),
        "customer_candidate_ids": [c.id for c in customer_candidates],
        "payment_method": entities.get("payment_method"),
        "amount": (
            str(entities["amount"])
            if entities.get("amount") is not None else None
        ),
        "needs_confirmation": bool(entities.get("needs_confirmation", False)),
    }

    return pending


def start_product_clarification(entities):
    """Start a sale conversation when product matching is ambiguous."""
    pending = start_sale_conversation(entities)
    pending["awaiting"] = "product"

    items = _get_items(pending)
    ambiguous_idx = 0
    for idx, item in enumerate(items):
        if item.get("product_status") == "AMBIGUOUS" or item.get("candidate_product_ids"):
            ambiguous_idx = idx
            break

    pending["current_item_index"] = ambiguous_idx

    raw_items = entities.get("items") or []
    candidates = []
    if ambiguous_idx < len(raw_items):
        candidates = raw_items[ambiguous_idx].get("product_candidates", [])
    if not candidates:
        candidates = entities.get("product_candidates", [])

    names = [product.name for product in candidates]
    response = (
        f"Kaunsa product? {', '.join(names)} mein se bataiye."
        if names else "Kaunsa product chahiye?"
    )

    pending["last_question"] = response
    return pending, response


def resolve_product_clarification(reply, pending, products):
    """Resolve a pending product selection."""
    if not pending or pending.get("awaiting") != "product":
        return {
            "status": "NO_PENDING_QUESTION",
            "pending": pending,
            "response": "Abhi koi product selection pending nahi hai."
        }

    items = _get_items(pending)
    index = pending.get("current_item_index", 0)

    if index >= len(items):
        return {
            "status": "ERROR",
            "pending": pending,
            "response": "Product selection state invalid hai."
        }

    item = items[index]
    candidate_ids = set(item.get("candidate_product_ids", []))
    candidates = [p for p in products if p.id in candidate_ids]

    answer = normalize_product_phrase(reply)
    selected = None

    # Allow selection by candidate number.
    if answer.isdigit():
        number = int(answer)
        if 1 <= number <= len(candidates):
            selected = candidates[number - 1]

    # Allow selection using unified product matcher (exact, phonetic, alias, fuzzy, LLM).
    if selected is None:
        search_products = candidates if candidates else products
        resolved = resolve_product_item(
            {"product": reply, "quantity": item.get("quantity"), "unit": item.get("unit")},
            search_products
        )
        if resolved["product_status"] == "FOUND" and resolved["product"] is not None:
            selected = resolved["product"]
        elif resolved["product_status"] == "AMBIGUOUS" and resolved["product_candidates"]:
            item["candidate_product_ids"] = [p.id for p in resolved["product_candidates"]]
            names = ", ".join(p.name for p in resolved["product_candidates"])
            return {
                "status": "NOT_RESOLVED",
                "pending": pending,
                "response": f"{names} mein se clearly bataiye."
            }

    if selected is None:
        names = ", ".join(p.name for p in candidates)
        response = (
            f"{names} mein se clearly bataiye."
            if names else
            f"{item.get('product_name') or 'Product'} inventory mein nahi mila."
        )
        return {
            "status": "NOT_RESOLVED",
            "pending": pending,
            "response": response
        }

    item["product_id"] = selected.id
    item["product_name"] = selected.name
    item["product_status"] = "FOUND"
    item["candidate_product_ids"] = []

    # Reconcile any existing quantity/unit against the selected product's unit.
    if item.get("quantity") and item.get("unit"):
        converted, ok = convert_quantity_to_product_unit(
            Decimal(str(item["quantity"])), item["unit"], selected.unit
        )
        if ok:
            item["quantity"] = str(converted)
            item["unit"] = selected.unit
            item["unit_incompatible"] = False
        else:
            item["unit_incompatible"] = True
    else:
        item["unit"] = selected.unit

    return {
        "status": "RESOLVED",
        "product": selected,
        "pending": pending,
        "response": f"Theek hai, {selected.name}."
    }


def build_sale_summary(pending, products, customers):
    """Validate all sale items and calculate the total without saving."""
    items = _get_items(pending)

    validated_items = []
    required_stock = {}
    total = Decimal("0.00")

    product_lookup = {product.id: product for product in products}
    top_level_amount = pending.get("amount")

    for item in items:
        product = product_lookup.get(item.get("product_id"))

        if product is None:
            return None, "Product ab inventory mein nahi mil raha."

        pack = None
        if item.get("pack_id"):
            pack = next(
                (
                    pk for pk in getattr(product, "packs", [])
                    if pk.id == item.get("pack_id") and getattr(pk, "is_active", True)
                ),
                None
            )
            if pack is None:
                return None, f"{product.name} ka selected pack available nahi hai."

        item_amount = item.get("amount")
        if item_amount is None and len(items) == 1 and item.get("quantity") is None:
            item_amount = top_level_amount

        try:
            unit_price = Decimal(str(product.price))

            if pack is not None:
                pack_count = Decimal(str(item.get("quantity") or "1"))
                if not pack_count.is_finite() or pack_count <= 0:
                    return None, f"{product.name} ki pack quantity valid nahi hai."
                actual_quantity = (Decimal(str(pack.quantity)) * pack_count).quantize(
                    Decimal("0.001"), rounding=ROUND_HALF_UP
                )
                line_total = (Decimal(str(pack.price)) * pack_count).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                label = f"{product.name} ({pack_count} x {pack.pack_name})"

            elif item.get("quantity") is not None:
                raw_qty = Decimal(str(item["quantity"]))
                if not raw_qty.is_finite() or raw_qty <= 0:
                    return None, f"{product.name} ki quantity valid nahi hai."

                requested_unit = item.get("unit") or product.unit
                actual_quantity, compatible = convert_quantity_to_product_unit(
                    raw_qty, requested_unit, product.unit
                )
                if not compatible or actual_quantity is None or actual_quantity <= 0:
                    return None, (
                        f"{product.name} ka stock {product.unit} mein hai. "
                        f"Quantity bhi {product.unit} mein bataiye."
                    )

                line_total = (actual_quantity * unit_price).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                item["quantity"] = str(actual_quantity)
                item["unit"] = product.unit
                label = f"{product.name}, {actual_quantity} {product.unit}"

            elif item_amount is not None:
                amount_dec = Decimal(str(item_amount))
                if not amount_dec.is_finite() or amount_dec <= 0 or unit_price <= 0:
                    return None, f"{product.name} ki rakam valid nahi hai."
                actual_quantity = (amount_dec / unit_price).quantize(
                    Decimal("0.001"), rounding=ROUND_HALF_UP
                )
                if actual_quantity <= 0:
                    return None, f"{product.name} ki quantity valid nahi hai."
                line_total = amount_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                item["amount"] = str(line_total)
                item["unit"] = product.unit
                label = f"{product.name}, {actual_quantity} {product.unit}"

            else:
                return None, f"{product.name} ki quantity valid nahi hai."

        except (InvalidOperation, KeyError, TypeError):
            return None, f"{product.name} ki quantity valid nahi hai."

        required_stock[product.id] = (
            required_stock.get(product.id, Decimal("0")) + actual_quantity
        )

        item["unit_price"] = str(unit_price)
        item["line_total"] = str(line_total)

        validated_items.append({
            "product": product,
            "quantity": actual_quantity,
            "line_total": line_total,
            "label": label,
        })

        total += line_total

    # Validate combined stock across items.
    for product_id, quantity in required_stock.items():
        product = product_lookup[product_id]
        stock = Decimal(str(product.stock_quantity))
        if quantity > stock:
            return None, (
                f"Abhi {product.name} ka stock sirf "
                f"{stock} {product.unit} hai."
            )

    total = total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    customer = next(
        (c for c in customers if c.id == pending.get("customer_id")),
        None
    )

    pending["total_amount"] = str(total)

    payment_labels = {
        "cash": "Cash",
        "upi": "UPI",
        "udhaar": "Udhaar"
    }
    payment_label = payment_labels.get(
        pending.get("payment_method"),
        pending.get("payment_method")
    )

    summaries = [f"{it['label']} = ₹{it['line_total']}" for it in validated_items]
    summary = " | ".join(summaries)

    if customer:
        summary = f"{customer.name} ko: {summary}"

    summary += f". Kul ₹{total}. Payment: {payment_label}."

    if pending.get("payment_method") == "udhaar":
        summary += " Ye rakam customer ke udhaar mein jode jayegi."

    return summary, None


def ask_next_question(pending, products, customers):
    """Ask only for missing or uncertain information."""
    items = _get_items(pending)
    product_lookup = {p.id: p for p in products}

    for index, item in enumerate(items):
        pending["current_item_index"] = index

        if not item.get("product_id"):
            if (
                item.get("product_status") == "NOT_FOUND"
                and item.get("product_name")
            ):
                pending["awaiting"] = "add_product_consent"
                q = (
                    f"{item['product_name']} inventory mein nahi hai. "
                    "Kya main ise add kar doon?"
                )
                pending["last_question"] = q
                return pending, q

            pending["awaiting"] = "product"
            candidates = [
                product_lookup[pid]
                for pid in item.get("candidate_product_ids", [])
                if pid in product_lookup
            ]
            names = [p.name for p in candidates]
            if names:
                q = f"Kaunsa product? {', '.join(names)} mein se bataiye."
                pending["last_question"] = q
                return pending, q

            pending["last_question"] = "Kaunsa product chahiye?"
            return pending, "Kaunsa product chahiye?"

        product = product_lookup.get(item["product_id"])
        name = product.name if product else "Is product"

        if item.get("unit_incompatible"):
            item["quantity"] = None
            item["unit"] = None
            item["unit_incompatible"] = False
            pending["awaiting"] = "quantity"
            q = (
                f"{name} {product.unit if product else ''} mein bikta hai. "
                f"Kripya {product.unit if product else 'sahi unit'} mein quantity bataiye."
            )
            pending["last_question"] = q
            return pending, q

        has_amount_only = (
            len(items) == 1
            and (item.get("amount") is not None or pending.get("amount") is not None)
            and not item.get("pack_id")
        )

        if not item.get("quantity") and not has_amount_only:
            pending["awaiting"] = "quantity"
            q = f"{name} kitni quantity diya?"
            pending["last_question"] = q
            return pending, q

    # Payment method is required.
    if not pending.get("payment_method"):
        pending["awaiting"] = "payment_method"
        q = "Payment cash, UPI ya udhaar mein hua?"
        pending["last_question"] = q
        return pending, q

    # Disambiguate Chotu if unclear whether assistant or customer.
    if (
        pending.get("customer_status") == "CHOTU_AMBIGUOUS"
        and not pending.get("customer_id")
    ):
        pending["awaiting"] = "chotu_customer_clarification"
        q = "Kya Chotu kisi customer ka naam hai, ya ye walk-in sale hai?"
        pending["last_question"] = q
        return pending, q

    # Ambiguous customer match -> ask user to clarify.
    if (
        pending.get("customer_status") == "AMBIGUOUS"
        and not pending.get("customer_id")
    ):
        pending["awaiting"] = "customer"
        cand_ids = set(pending.get("customer_candidate_ids") or [])
        cands = [c.name for c in customers if c.id in cand_ids]
        if cands:
            q = f"Kaunse customer? {', '.join(cands)} mein se bataiye."
        else:
            q = "Customer ka poora naam bataiye."
        pending["last_question"] = q
        return pending, q

    # Unknown customer explicitly mentioned -> ask before creating.
    if (
        pending.get("customer_name")
        and not pending.get("customer_id")
    ):
        pending["awaiting"] = "customer_creation"
        q = (
            f"{pending['customer_name']} naam ka customer nahi mila. "
            "Kya main naya customer add kar doon?"
        )
        pending["last_question"] = q
        return pending, q

    # Udhaar always requires an identified customer.
    if (
        pending.get("payment_method") == "udhaar"
        and not pending.get("customer_id")
    ):
        pending["awaiting"] = "customer"
        q = "Kis customer ko udhaar diya?"
        pending["last_question"] = q
        return pending, q

    # Validate and build summary.
    summary, error = build_sale_summary(pending, products, customers)

    if error:
        pending["awaiting"] = "quantity"
        pending["last_question"] = error
        return pending, error

    pending["sale_summary"] = summary

    if pending.get("needs_confirmation"):
        pending["awaiting"] = "confirm_sale"
        q = f"{summary} Confirm kar doon?"
        pending["last_question"] = q
        return pending, q

    pending["awaiting"] = "ready_to_record"
    return pending, summary


def _merge_sale_updates(reply, pending, products, customers):
    """
    Extract all information in the latest reply and merge it
    into the existing sale conversation.
    """
    try:
        updates = extract_conversation_slots(
            workflow="record_sale",
            reply=reply,
            current_state=pending
        )
    except Exception:
        updates = {}

    changed = False

    # Customer resolution (Chotu-aware & ambiguity-safe)
    if updates.get("customer"):
        cust_res = resolve_customer_entity(
            updates["customer"],
            customers,
            transcript=reply,
            addressed_assistant=False,
        )
        if cust_res["customer"]:
            pending["customer_id"] = cust_res["customer"].id
            pending.pop("customer_name", None)
            pending["customer_status"] = "FOUND"
            pending["customer_candidate_ids"] = []
            if cust_res["customer_match_type"] in ("fuzzy", "partial"):
                pending["needs_confirmation"] = True
            changed = True
        elif cust_res["customer_status"] in ("AMBIGUOUS", "CHOTU_AMBIGUOUS"):
            pending["customer_status"] = cust_res["customer_status"]
            pending["customer_name"] = cust_res.get("customer_name")
            pending["customer_candidate_ids"] = [
                c.id for c in cust_res.get("customer_candidates", [])
            ]
            changed = True
        elif cust_res["customer_status"] == "NOT_FOUND":
            pending["customer_status"] = "NOT_FOUND"
            pending["customer_name"] = cust_res["customer_name"]
            pending["customer_candidate_ids"] = []
            changed = True

    # Payment method
    if updates.get("payment_method"):
        pending["payment_method"] = updates["payment_method"]
        changed = True

    # Preserve explicitly extracted amount.
    if updates.get("amount") is not None:
        pending["amount"] = updates["amount"]
        changed = True

    items = _get_items(pending)
    current_index = pending.get("current_item_index", 0)

    # Product items
    for raw in updates.get("items", []):
        product_name = raw.get("product")

        # Handle quantity/unit-only item update when awaiting quantity
        if not product_name:
            if (
                pending.get("awaiting") == "quantity"
                and current_index < len(items)
                and raw.get("quantity") is not None
            ):
                target = items[current_index]
                product = next((p for p in products if p.id == target.get("product_id")), None)
                qty_val = Decimal(str(raw["quantity"]))
                unit_val = normalize_unit(raw.get("unit")) or target.get("unit")
                if product and unit_val:
                    converted, ok = convert_quantity_to_product_unit(qty_val, unit_val, product.unit)
                    if ok:
                        target["quantity"] = str(converted)
                        target["unit"] = product.unit
                        target["unit_incompatible"] = False
                    else:
                        target["unit_incompatible"] = True
                else:
                    target["quantity"] = str(qty_val)
                    if unit_val:
                        target["unit"] = unit_val
                changed = True
            continue

        resolved = resolve_product_item(raw, products)
        product = resolved.get("product")
        candidates = resolved.get("product_candidates", [])

        target = None
        if product:
            target = next(
                (item for item in items if item.get("product_id") == product.id),
                None
            )

        if target is None:
            normalized_name = normalize_product_phrase(product_name)
            target = next(
                (
                    item for item in items
                    if item.get("product_name")
                    and normalize_product_phrase(item["product_name"]) == normalized_name
                ),
                None
            )

        if target is None:
            if pending.get("awaiting") == "product" and current_index < len(items):
                current_item = items[current_index]
                if not current_item.get("product_id"):
                    target = current_item

            if target is None:
                target = _make_item(
                    product_name=str(product_name),
                    product_status=resolved["product_status"]
                )
                items.append(target)

        if product:
            target["product_id"] = product.id
            target["product_name"] = product.name
            target["product_status"] = "FOUND"
            target["unit"] = resolved.get("unit") or product.unit
            target["candidate_product_ids"] = []
            if resolved.get("pack_id"):
                target["pack_id"] = resolved["pack_id"]
                target["pack_name"] = resolved["pack_name"]
                target["pack_quantity"] = str(resolved["pack_quantity"])
                target["pack_price"] = str(resolved["pack_price"])
            if resolved.get("unit_incompatible"):
                target["unit_incompatible"] = True
            if resolved.get("product_match_type") in ("fuzzy", "llm") or resolved.get("unit_converted"):
                pending["needs_confirmation"] = True

        elif resolved["product_status"] == "AMBIGUOUS":
            target["product_status"] = "AMBIGUOUS"
            target["candidate_product_ids"] = [c.id for c in candidates]

        else:
            target["product_status"] = resolved["product_status"]
            target["product_name"] = str(product_name)

        if resolved.get("quantity") is not None:
            target["quantity"] = str(resolved["quantity"])
        elif raw.get("quantity") is not None:
            target["quantity"] = raw["quantity"]

        if resolved.get("unit"):
            target["unit"] = resolved["unit"]
        elif raw.get("unit"):
            target["unit"] = normalize_unit(raw["unit"])

        changed = True

    return pending, changed


def process_clarification(reply, pending, products, customers):
    if not pending:
        return {
            "status": "NO_PENDING",
            "pending": None,
            "response": "Abhi koi transaction pending nahi hai."
        }

    awaiting = pending.get("awaiting")
    answer = normalize(reply)

    if answer in CANCEL_PHRASES:
        return {
            "status": "CANCELLED",
            "pending": None,
            "response": "Theek hai, transaction cancel kar diya."
        }

    # 1. Confirm uncertain sale before committing.
    if awaiting == "confirm_sale":
        if answer in YES_PHRASES:
            pending["needs_confirmation"] = False
            pending["awaiting"] = "ready_to_record"
            return {
                "status": "READY_TO_RECORD",
                "pending": pending,
                "response": "Theek hai, sale record kar raha hoon."
            }

        if answer in NO_PHRASES:
            return {
                "status": "CANCELLED",
                "pending": None,
                "response": "Theek hai, transaction cancel kar diya."
            }

        interpreted = interpret_conversation_reply(reply, pending)
        if interpreted["confidence"] in {"high", "medium"}:
            if interpreted["action"] == "approve":
                pending["needs_confirmation"] = False
                pending["awaiting"] = "ready_to_record"
                return {
                    "status": "READY_TO_RECORD",
                    "pending": pending,
                    "response": "Theek hai, sale record kar raha hoon."
                }
            if interpreted["action"] in {"reject", "cancel"}:
                return {
                    "status": "CANCELLED",
                    "pending": None,
                    "response": "Theek hai, transaction cancel kar diya."
                }

        # Otherwise allow user to update quantity/product/customer in reply below.

    # 2. Chotu customer vs assistant clarification.
    if awaiting == "chotu_customer_clarification":
        is_walkin = any(w in answer for w in ["walk in", "walkin", "customer nahi", "mujhse", "aap", "nahi", "no", "नहीं"])
        is_customer = any(w in answer for w in ["customer", "naam hai", "haan", "yes", "हाँ", "हां", "ग्राहक"])

        if is_walkin and not is_customer:
            pending["customer_status"] = "NOT_PROVIDED"
            pending.pop("customer_name", None)
            pending["customer_id"] = None
            pending, response = ask_next_question(pending, products, customers)
            return {
                "status": "READY_TO_RECORD" if pending.get("awaiting") == "ready_to_record" else "CONTINUE",
                "pending": pending,
                "response": response
            }
        if is_customer and not is_walkin:
            pending["customer_status"] = "NOT_FOUND"
            return {
                "status": "CUSTOMER_CREATION_APPROVED",
                "pending": pending,
                "response": "Theek hai, Chotu ko customer add kar raha hoon."
            }

    # 3. Customer creation consent step.
    if awaiting == "customer_creation":
        if answer in YES_PHRASES:
            return {
                "status": "CUSTOMER_CREATION_APPROVED",
                "pending": pending,
                "response": "Theek hai, customer add kar raha hoon."
            }

        if answer in NO_PHRASES:
            pending.pop("customer_name", None)
            pending["customer_status"] = "NOT_PROVIDED"

            if pending.get("payment_method") == "udhaar" and not pending.get("customer_id"):
                pending["awaiting"] = "customer"
                return {
                    "status": "CONTINUE",
                    "pending": pending,
                    "response": "Theek hai. Udhaar ke liye customer ka naam bataiye."
                }

            pending, response = ask_next_question(pending, products, customers)
            return {
                "status": "READY_TO_RECORD" if pending.get("awaiting") == "ready_to_record" else "CONTINUE",
                "pending": pending,
                "response": response
            }

        interpreted = interpret_conversation_reply(reply, pending)
        if interpreted["confidence"] in {"high", "medium"}:
            if interpreted["action"] == "approve":
                return {
                    "status": "CUSTOMER_CREATION_APPROVED",
                    "pending": pending,
                    "response": "Theek hai, customer add kar raha hoon."
                }
            if interpreted["action"] == "reject":
                pending.pop("customer_name", None)
                pending["customer_status"] = "NOT_PROVIDED"

                if pending.get("payment_method") == "udhaar" and not pending.get("customer_id"):
                    pending["awaiting"] = "customer"
                    return {
                        "status": "CONTINUE",
                        "pending": pending,
                        "response": "Theek hai. Udhaar ke liye customer ka naam bataiye."
                    }

                pending, response = ask_next_question(pending, products, customers)
                return {
                    "status": "READY_TO_RECORD" if pending.get("awaiting") == "ready_to_record" else "CONTINUE",
                    "pending": pending,
                    "response": response
                }

        interruption = check_conversational_interruption(reply, pending)
        if interruption is not None:
            return interruption

        return {
            "status": "NEEDS_CLARIFICATION",
            "pending": pending,
            "response": "Customer add kar doon? Haan ya nahi bataiye."
        }

    # 4. Fast deterministic resolution for short single-slot answers before calling Groq.
    word_count = len(answer.split())
    quick_handled = False

    if awaiting == "payment_method" and word_count <= 4:
        method = extract_payment_method(reply)
        if method is not None:
            pending["payment_method"] = method
            quick_handled = True

    elif awaiting == "quantity" and word_count <= 4:
        items = _get_items(pending)
        index = pending.get("current_item_index", 0)
        if index < len(items):
            quantity, unit = extract_quantity(reply)
            if quantity is not None:
                item = items[index]
                product = next((p for p in products if p.id == item.get("product_id")), None)
                if product and unit:
                    converted, ok = convert_quantity_to_product_unit(quantity, unit, product.unit)
                    if ok:
                        if converted != quantity or unit != normalize_unit(product.unit):
                            pending["needs_confirmation"] = True
                        item["quantity"] = str(converted)
                        item["unit"] = product.unit
                        item["unit_incompatible"] = False
                        quick_handled = True
                else:
                    item["quantity"] = str(quantity)
                    if unit:
                        item["unit"] = unit
                    quick_handled = True

    elif awaiting == "product" and word_count <= 4:
        prod_res = resolve_product_clarification(reply, pending, products)
        if prod_res["status"] == "RESOLVED":
            quick_handled = True

    elif awaiting == "customer" and word_count <= 3:
        cand_ids = pending.get("customer_candidate_ids") or []
        cands = [c for c in customers if c.id in set(cand_ids)]
        if answer.isdigit() and cands:
            num = int(answer)
            if 1 <= num <= len(cands):
                selected = cands[num - 1]
                pending["customer_id"] = selected.id
                pending["customer_status"] = "FOUND"
                pending.pop("customer_name", None)
                pending["customer_candidate_ids"] = []
                quick_handled = True
        if not quick_handled:
            cust_res = resolve_customer_entity(
                reply, cands if cands else customers, transcript=reply, addressed_assistant=False
            )
            if cust_res["customer"] is not None:
                pending["customer_id"] = cust_res["customer"].id
                pending["customer_status"] = "FOUND"
                pending.pop("customer_name", None)
                pending["customer_candidate_ids"] = []
                quick_handled = True

    if not quick_handled:
        pending, changed = _merge_sale_updates(reply, pending, products, customers)

        if not changed:
            interpreted = interpret_conversation_reply(reply, pending)
            if (
                interpreted["action"] == "cancel"
                and interpreted["confidence"] in {"high", "medium"}
            ):
                return {
                    "status": "CANCELLED",
                    "pending": None,
                    "response": "Theek hai, transaction cancel kar diya."
                }
            interruption = check_conversational_interruption(reply, pending)
            if interruption is not None:
                return interruption
    else:
        changed = True

    items = _get_items(pending)
    index = pending.get("current_item_index", 0)

    # 5. Deterministic / targeted fallbacks for awaiting fields.
    if awaiting == "product" and index < len(items):
        item = items[index]
        if not item.get("product_id"):
            result = resolve_product_clarification(reply, pending, products)
            if result["status"] == "RESOLVED":
                changed = True
            elif not changed:
                return result

    elif awaiting == "quantity" and index < len(items):
        item = items[index]
        if not item.get("quantity"):
            quantity, unit = extract_quantity(reply)
            if quantity is None:
                return {
                    "status": "NEEDS_CLARIFICATION",
                    "pending": pending,
                    "response": "Quantity dobara bataiye, jaise 2 kilo."
                }

            product = next((p for p in products if p.id == item.get("product_id")), None)
            if product and unit:
                converted, ok = convert_quantity_to_product_unit(quantity, unit, product.unit)
                if ok:
                    if converted != quantity or unit != normalize_unit(product.unit):
                        pending["needs_confirmation"] = True
                    item["quantity"] = str(converted)
                    item["unit"] = product.unit
                    item["unit_incompatible"] = False
                else:
                    return {
                        "status": "NEEDS_CLARIFICATION",
                        "pending": pending,
                        "response": f"{product.name} {product.unit} mein bikta hai. {product.unit} mein quantity bataiye."
                    }
            else:
                item["quantity"] = str(quantity)
                if unit:
                    item["unit"] = unit

            changed = True

    elif awaiting == "payment_method":
        if not pending.get("payment_method"):
            method = extract_payment_method(reply)
            if method is None:
                return {
                    "status": "NEEDS_CLARIFICATION",
                    "pending": pending,
                    "response": "Cash, UPI ya udhaar mein se bataiye."
                }
            pending["payment_method"] = method
            changed = True

    elif awaiting == "customer":
        if not pending.get("customer_id"):
            cand_ids = pending.get("customer_candidate_ids") or []
            cands = [c for c in customers if c.id in set(cand_ids)]

            selected_cust = None
            if answer.isdigit() and cands:
                num = int(answer)
                if 1 <= num <= len(cands):
                    selected_cust = cands[num - 1]

            if selected_cust is not None:
                pending["customer_id"] = selected_cust.id
                pending["customer_status"] = "FOUND"
                pending.pop("customer_name", None)
                pending["customer_candidate_ids"] = []
                changed = True
            else:
                search_list = cands if cands else customers
                cust_res = resolve_customer_entity(
                    reply,
                    search_list,
                    transcript=reply,
                    addressed_assistant=False,
                )
                if cust_res["customer"] is not None:
                    pending["customer_id"] = cust_res["customer"].id
                    pending["customer_status"] = "FOUND"
                    pending.pop("customer_name", None)
                    pending["customer_candidate_ids"] = []
                    changed = True
                elif cust_res["customer_status"] == "AMBIGUOUS":
                    pending["customer_candidate_ids"] = [c.id for c in cust_res["customer_candidates"]]
                    names = ", ".join(c.name for c in cust_res["customer_candidates"])
                    return {
                        "status": "NEEDS_CLARIFICATION",
                        "pending": pending,
                        "response": f"{names} mein se clearly bataiye."
                    }
                else:
                    return {
                        "status": "NEEDS_CLARIFICATION",
                        "pending": pending,
                        "response": (
                            "Customer nahi mila. Naam dobara bataiye "
                            "ya pehle customer add kijiye."
                        )
                    }

    elif awaiting == "ready_to_record":
        return {
            "status": "READY_TO_RECORD",
            "pending": pending,
            "response": "Transaction details are ready."
        }

    # Ask only for remaining missing information.
    pending, response = ask_next_question(pending, products, customers)

    if pending.get("awaiting") == "ready_to_record":
        return {
            "status": "READY_TO_RECORD",
            "pending": pending,
            "response": response
        }

    return {
        "status": "CONTINUE",
        "pending": pending,
        "response": response
    }
