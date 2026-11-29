import re
from decimal import Decimal, InvalidOperation

from services.entity_extractor import (
    UNIT_ALIASES,
    normalize,
    normalize_unit,
    parse_spoken_number,
)
from services.slot_extractor import extract_conversation_slots


def parse_number(text):
    """Extract one positive or non-negative decimal number (digits or spoken words)."""
    if text is None:
        return None

    norm = normalize(text)
    match = re.search(r"(?:^|\s)(\d+(?:\.\d+)?)(?=\s|$)", norm)

    if match:
        try:
            number = Decimal(match.group(1))
            if number.is_finite():
                return number
        except InvalidOperation:
            pass

    spoken = parse_spoken_number(norm)
    if spoken is not None and spoken.is_finite():
        return spoken

    return None


def parse_price(text, allow_zero=False):
    """Extract a valid price from a reply."""
    number = parse_number(text)

    if number is None:
        return None

    if number < 0 or (number == 0 and not allow_zero):
        return None

    return number.quantize(Decimal("0.01"))


def parse_unit(text):
    """Resolve a unit mentioned in the reply."""
    if not text:
        return None
    cleaned = normalize(text)

    for alias in sorted(UNIT_ALIASES, key=len, reverse=True):
        if re.search(
            rf"(?:^|\s){re.escape(alias)}(?=\s|$)",
            cleaned,
            flags=re.UNICODE
        ):
            return UNIT_ALIASES[alias]

    direct = normalize_unit(cleaned)
    return direct if direct in set(UNIT_ALIASES.values()) else None


def parse_stock(text):
    """Extract a non-negative opening stock quantity."""
    number = parse_number(text)

    if number is None or number < 0:
        return None

    return number.quantize(Decimal("0.001"))


def start_product_conversation(
    product_name,
    unit=None,
    original_sale=None
):
    """
    Start product registration.

    original_sale preserves the transaction that triggered
    the missing-product workflow.
    """

    if not product_name or not str(product_name).strip():
        raise ValueError("Product name is required.")

    normalized_unit = parse_unit(unit) if unit else None

    pending = {
        "action": "add_product",
        "workflow": "product_creation",
        "awaiting": None,

        "new_product": {
            "name": str(product_name).strip(),
            "unit": normalized_unit,
            "cost_price": None,
            "selling_price": None,
            "stock_quantity": None,
        },

        "original_sale": original_sale,
    }

    if not normalized_unit:
        pending["awaiting"] = "unit"
        response = (
            f"{product_name} kis unit mein rakhte hain? "
            "Jaise kg, litre, packet ya piece."
        )
    else:
        pending["awaiting"] = "cost_price"
        response = (
            f"Aapne {product_name} kitne rupaye mein "
            f"ek {normalized_unit} kharida?"
        )

    return pending, response


def process_product_reply(reply, pending):
    """
    Extract all details from the latest reply, update the pending
    product, and ask only for information that is still missing.
    """

    if not pending or pending.get("workflow") != "product_creation":
        return {
            "status": "NO_PENDING",
            "pending": None,
            "response": "Abhi product registration pending nahi hai."
        }

    answer = str(reply).strip()

    if not answer:
        return {
            "status": "CONTINUE",
            "pending": pending,
            "response": "Kripya dobara bataiye."
        }

    product = pending["new_product"]
    awaiting = pending.get("awaiting")
    updates = {}

    # Fast deterministic path for short single-field replies (avoids ~1s Groq round-trip).
    if len(answer.split()) <= 3:
        if awaiting == "unit":
            u = parse_unit(answer)
            if u:
                updates["unit"] = u
        elif awaiting == "cost_price":
            p = parse_price(answer, allow_zero=True)
            if p is not None:
                updates["cost_price"] = str(p)
        elif awaiting == "selling_price":
            p = parse_price(answer, allow_zero=False)
            if p is not None:
                updates["selling_price"] = str(p)
        elif awaiting == "stock_quantity":
            s = parse_stock(answer)
            if s is not None:
                updates["stock_quantity"] = str(s)

    if not updates:
        try:
            updates = extract_conversation_slots(
                workflow="product_creation",
                reply=answer,
                current_state={
                    "new_product": product,
                    "awaiting": awaiting
                }
            )
        except Exception:
            updates = {}

    if not updates:
        if awaiting == "unit":
            u = parse_unit(answer)
            if u:
                updates["unit"] = u
        elif awaiting == "cost_price":
            p = parse_price(answer, allow_zero=True)
            if p is not None:
                updates["cost_price"] = str(p)
        elif awaiting == "selling_price":
            p = parse_price(answer, allow_zero=False)
            if p is not None:
                updates["selling_price"] = str(p)
        elif awaiting == "stock_quantity":
            s = parse_stock(answer)
            if s is not None:
                updates["stock_quantity"] = str(s)

    if "unit" in updates:
        unit = parse_unit(updates["unit"])

        if unit is None:
            return {
                "status": "CONTINUE",
                "pending": pending,
                "response": (
                    "Unit samajh nahi aayi. "
                    "Kg, litre, packet ya piece mein bataiye."
                )
            }

        product["unit"] = unit

    if "cost_price" in updates:
        product["cost_price"] = updates["cost_price"]

    if "selling_price" in updates:
        selling_price = Decimal(updates["selling_price"])

        if selling_price <= 0:
            return {
                "status": "CONTINUE",
                "pending": pending,
                "response": "Bechne ka daam zero se zyada hona chahiye."
            }

        product["selling_price"] = updates["selling_price"]

    if "stock_quantity" in updates:
        product["stock_quantity"] = updates["stock_quantity"]

    # Determine the next missing field.
    if not product.get("unit"):
        pending["awaiting"] = "unit"
        response = (
            f"{product['name']} kis unit mein rakhte hain? "
            "Jaise kg, litre, packet ya piece."
        )

    elif product.get("cost_price") is None:
        pending["awaiting"] = "cost_price"
        response = (
            f"Aapne {product['name']} kitne rupaye mein "
            f"ek {product['unit']} kharida?"
        )

    elif product.get("selling_price") is None:
        pending["awaiting"] = "selling_price"
        response = (
            f"Aur ek {product['unit']} kitne rupaye mein bechoge?"
        )

    elif product.get("stock_quantity") is None:
        pending["awaiting"] = "stock_quantity"
        response = (
            f"Abhi kitna {product['name']} stock mein rakha hai? "
            f"{product['unit']} mein bataiye."
        )

    else:
        pending["awaiting"] = "ready_to_create"

        return {
            "status": "READY_TO_CREATE",
            "pending": pending,
            "response": (
                f"{product['name']}: kharidne ka daam "
                f"₹{product['cost_price']} per {product['unit']}, "
                f"bechne ka daam ₹{product['selling_price']} per "
                f"{product['unit']}, aur stock "
                f"{product['stock_quantity']} {product['unit']}. "
                "Saari details mil gayi hain."
            )
        }

    return {
        "status": "CONTINUE",
        "pending": pending,
        "response": response
    }
