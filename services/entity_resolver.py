import re
from decimal import Decimal, InvalidOperation

from services.llm_product_resolver import resolve_product_with_llm
from services.entity_extractor import (
    find_product_match,
    find_customer_match,
    extract_payment_method,
    normalize_unit,
    normalize,
    phonetic_key,
    convert_quantity_to_product_unit,
)

CHOTU_NAMES = {"chotu", "chhotu", "छोटू", "छोटु"}


def parse_positive_decimal(value):
    """Safely convert an LLM-provided number into a positive Decimal."""
    if value is None or isinstance(value, bool):
        return None

    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None

    if not number.is_finite() or number <= 0:
        return None

    return number


def _match_product_pack(product, pack_name, quantity=None, unit=None):
    """Match an active ProductPack if the shopkeeper requested a pack."""
    packs = [
        pk for pk in getattr(product, "packs", [])
        if getattr(pk, "is_active", True)
    ]
    if not packs:
        return None

    if pack_name:
        norm_pack = normalize(pack_name)
        phon_pack = phonetic_key(pack_name)
        exact = [
            pk for pk in packs
            if normalize(pk.pack_name) == norm_pack
            or (phon_pack and phonetic_key(pk.pack_name) == phon_pack)
        ]
        if len(exact) == 1:
            return exact[0]

        partial = [
            pk for pk in packs
            if norm_pack in normalize(pk.pack_name)
            or normalize(pk.pack_name) in norm_pack
        ]
        if len(partial) == 1:
            return partial[0]

    # Match pack when spoken unit is a container (packet/bag/box/bottle) and quantity matches pack size or pack count
    norm_unit = normalize_unit(unit)
    if norm_unit and norm_unit != normalize_unit(product.unit):
        unit_packs = [
            pk for pk in packs
            if norm_unit in normalize(pk.pack_name).split()
        ]
        if len(unit_packs) == 1:
            return unit_packs[0]

    return None


def _is_chotu_transaction_target(transcript):
    """
    Check if Chotu is explicitly the target of a transaction postposition
    (e.g. 'Chotu ko', 'Chotu ne', 'Chotu se', 'Chotu ka') vs vocative addressing.
    """
    if not transcript:
        return False
    norm = normalize(transcript)
    return bool(re.search(
        r"(?:^|\s)(?:chotu|chhotu|छोटू|छोटु)\s+(?:ko|ne|se|ka|ki|ke|को|ने|से|का|की|के)(?=\s|$)",
        norm,
        flags=re.UNICODE
    ))


def resolve_customer_entity(
    spoken_customer,
    customers,
    transcript="",
    addressed_assistant=False
):
    """
    Resolve a spoken customer name against this shop's customer records,
    distinguishing assistant vocative 'Chotu' from a real customer named Chotu.
    """
    if not spoken_customer or not str(spoken_customer).strip():
        return {
            "customer": None,
            "customer_status": "NOT_PROVIDED",
            "customer_name": None,
            "customer_candidates": [],
            "customer_match_type": None,
        }

    cleaned_name = str(spoken_customer).strip()
    norm_name = normalize(cleaned_name)

    if norm_name in CHU_ALIASES():
        has_chotu_customer = any(
            normalize(c.name) in CHU_ALIASES()
            for c in customers
        )
        is_target = _is_chotu_transaction_target(transcript)

        if not has_chotu_customer:
            # If Chotu wasn't followed by ko/ne/se/ka, it was a vocative addressing bug.
            if addressed_assistant and not is_target:
                return {
                    "customer": None,
                    "customer_status": "NOT_PROVIDED",
                    "customer_name": None,
                    "customer_candidates": [],
                    "customer_match_type": None,
                }
            # Even if followed by ko/ne/se/ka, ask clarification instead of silently
            # assuming Chotu is a new customer vs assistant addressing error.
            if not is_target:
                return {
                    "customer": None,
                    "customer_status": "NOT_PROVIDED",
                    "customer_name": None,
                    "customer_candidates": [],
                    "customer_match_type": None,
                }
            return {
                "customer": None,
                "customer_status": "CHOTU_AMBIGUOUS",
                "customer_name": cleaned_name,
                "customer_candidates": [],
                "customer_match_type": None,
            }

        # Shop genuinely has a customer named Chotu:
        if not is_target and addressed_assistant:
            return {
                "customer": None,
                "customer_status": "NOT_PROVIDED",
                "customer_name": None,
                "customer_candidates": [],
                "customer_match_type": None,
            }

    match = find_customer_match(
        cleaned_name,
        customers,
        strip_vocative=(len(cleaned_name.split()) > 1 and addressed_assistant),
    )
    status = match["status"]
    customer = match["customer"]
    candidates = match["candidates"]

    return {
        "customer": customer,
        "customer_status": status,
        "customer_name": cleaned_name if status in ("NOT_FOUND", "AMBIGUOUS") else None,
        "customer_candidates": candidates,
        "customer_match_type": match["match_type"],
    }


def CHU_ALIASES():
    return CHOTU_NAMES


def resolve_product_item(raw_item, products):
    """
    Resolve one extracted product against the shop's actual catalogue.
    Does not create products or modify the database.
    """
    if not isinstance(raw_item, dict):
        raw_item = {}

    product_name = raw_item.get("product")
    pack_name_input = raw_item.get("pack_name")

    if product_name:
        product_match = find_product_match(str(product_name), products)
        product_status = product_match["status"]
        product = product_match.get("product")
        product_candidates = product_match.get("candidates", [])
        product_match_type = product_match.get("match_type")

        if product_status == "NOT_FOUND":
            llm_match = resolve_product_with_llm(
                str(product_name),
                products,
                return_details=True
            )

            if llm_match["status"] == "FOUND":
                product = llm_match["product"]
                product_status = "FOUND"
                product_candidates = [product]
                product_match_type = "llm"
            elif llm_match["status"] == "AMBIGUOUS":
                product = None
                product_status = "AMBIGUOUS"
                product_candidates = llm_match["candidates"]
                product_match_type = "llm"
    else:
        product_status = "NOT_PROVIDED"
        product = None
        product_candidates = []
        product_match_type = None

    quantity = parse_positive_decimal(raw_item.get("quantity"))
    unit = normalize_unit(raw_item.get("unit"))

    pack = None
    unit_converted = False
    unit_incompatible = False

    if product is not None:
        pack = _match_product_pack(
            product,
            pack_name=pack_name_input,
            quantity=quantity,
            unit=unit,
        )

        if pack is not None:
            # For pack sales, quantity represents number of packs (default 1 if omitted only when pack_name explicitly requested).
            if quantity is None and pack_name_input:
                quantity = Decimal("1")
        elif quantity is not None and unit is not None:
            converted_qty, compatible = convert_quantity_to_product_unit(
                quantity, unit, product.unit
            )
            if compatible:
                if converted_qty != quantity or unit != normalize_unit(product.unit):
                    unit_converted = True
                quantity = converted_qty
                unit = product.unit
            else:
                unit_incompatible = True

    return {
        "product_name": str(product_name).strip() if product_name else None,
        "product": product,
        "product_status": product_status,
        "product_candidates": product_candidates,
        "product_match_type": product_match_type,
        "quantity": quantity,
        "unit": unit,
        "pack_id": pack.id if pack else None,
        "pack_name": pack.pack_name if pack else (str(pack_name_input).strip() if pack_name_input else None),
        "pack_quantity": pack.quantity if pack else None,
        "pack_price": pack.price if pack else None,
        "unit_converted": unit_converted,
        "unit_incompatible": unit_incompatible,
    }


def resolve_llm_entities(nlu_result, products, customers, transcript=""):
    """
    Resolve Groq-extracted entities against the current shop's database.

    products and customers MUST already be filtered by shop_id.
    This function never creates or modifies database records.
    """

    raw_entities = nlu_result.get("entities") or {}
    addressed_assistant = bool(nlu_result.get("addressed_assistant", False))

    # 1. Resolve every product item.
    raw_items = raw_entities.get("items")

    if raw_items is None:
        if raw_entities.get("product"):
            raw_items = [{
                "product": raw_entities.get("product"),
                "quantity": raw_entities.get("quantity"),
                "unit": raw_entities.get("unit"),
                "pack_name": raw_entities.get("pack_name"),
            }]
        else:
            raw_items = []

    if not isinstance(raw_items, list):
        raw_items = []

    items = [
        resolve_product_item(raw_item, products)
        for raw_item in raw_items
    ]

    # 2. Determine overall product resolution status.
    if not items:
        product_status = "NOT_PROVIDED"
    elif any(item["product_status"] == "AMBIGUOUS" for item in items):
        product_status = "AMBIGUOUS"
    elif any(item["product_status"] == "NOT_FOUND" for item in items):
        product_status = "NOT_FOUND"
    elif any(item["product_status"] == "NOT_PROVIDED" for item in items):
        product_status = "NOT_PROVIDED"
    elif all(item["product_status"] == "FOUND" for item in items):
        product_status = "FOUND"
    else:
        product_status = "NOT_PROVIDED"

    # 3. Resolve customer against this shop's customers with Chotu guard.
    customer_resolution = resolve_customer_entity(
        raw_entities.get("customer"),
        customers,
        transcript=transcript,
        addressed_assistant=addressed_assistant,
    )

    # 4. Validate amount.
    amount = parse_positive_decimal(raw_entities.get("amount"))

    # 5. Normalize payment method.
    raw_payment = raw_entities.get("payment_method")
    payment_method = (
        extract_payment_method(str(raw_payment))
        if raw_payment else None
    )

    # 6. Identify uncertainty for confirmation safety.
    uncertain_reasons = []
    if nlu_result.get("confidence") == "low":
        uncertain_reasons.append("low_nlu_confidence")
    if customer_resolution["customer_match_type"] in ("fuzzy", "partial"):
        uncertain_reasons.append("fuzzy_customer_match")
    for item in items:
        if item["product_match_type"] in ("fuzzy", "llm"):
            uncertain_reasons.append("fuzzy_or_llm_product_match")
        if item.get("unit_converted"):
            uncertain_reasons.append("unit_converted")

    first_item = items[0] if items else {}

    return {
        "items": items,
        "product_status": product_status,
        "product": first_item.get("product"),
        "product_candidates": first_item.get("product_candidates", []),
        "product_match_type": first_item.get("product_match_type"),
        "quantity": first_item.get("quantity"),
        "unit": first_item.get("unit"),
        "customer": customer_resolution["customer"],
        "customer_status": customer_resolution["customer_status"],
        "customer_name": customer_resolution["customer_name"],
        "customer_candidates": customer_resolution["customer_candidates"],
        "customer_match_type": customer_resolution["customer_match_type"],
        "amount": amount,
        "payment_method": payment_method,
        "uncertain_reasons": uncertain_reasons,
        "needs_confirmation": bool(uncertain_reasons),
    }
