import ast
import operator
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from services.entity_extractor import convert_quantity_to_product_unit
from services.entity_resolver import resolve_product_item, parse_positive_decimal

MONEY_PLACES = Decimal("0.01")
QUANTITY_PLACES = Decimal("0.001")

_BINARY_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def to_decimal(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("Please provide a valid number.")

    if not number.is_finite():
        raise ValueError("Invalid number.")

    return number


def round_money(value):
    return value.quantize(
        MONEY_PLACES,
        rounding=ROUND_HALF_UP
    )


def round_quantity(value):
    return value.quantize(
        QUANTITY_PLACES,
        rounding=ROUND_HALF_UP
    )


def safe_eval_arithmetic(expression):
    """Safely evaluate basic arithmetic expressions (+, -, *, /) using Decimal."""
    if not isinstance(expression, str) or not expression.strip():
        raise ValueError("Calculation expression is empty.")

    cleaned = expression.strip().replace("×", "*").replace("÷", "/")
    tree = ast.parse(cleaned, mode="eval")

    def _eval(node):
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return to_decimal(node.value)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return _UNARY_OPS[type(node.op)](_eval(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in _BINARY_OPS:
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, ast.Div) and right == 0:
                raise ValueError("Zero se divide nahi kar sakte.")
            return _BINARY_OPS[type(node.op)](left, right)
        raise ValueError("Unsupported arithmetic expression.")

    result = _eval(tree)
    return round_money(result) if result != result.to_integral_value() else result


def calculate_product_line(
    product,
    quantity=None,
    amount=None,
    pack=None,
    pack_count=1
):

    selected_modes = sum([
        quantity is not None,
        amount is not None,
        pack is not None
    ])

    if selected_modes != 1:
        raise ValueError(
            "Provide either quantity, amount, or a pack."
        )

    product_price = to_decimal(product.price)

    # Quantity-based calculation
    if quantity is not None:
        quantity = to_decimal(quantity)

        if quantity <= 0:
            raise ValueError("Quantity must be greater than zero.")

        total = round_money(quantity * product_price)

        return {
            "product": product.name,
            "quantity": quantity,
            "unit": product.unit,
            "unit_price": product_price,
            "total": total,
            "description": f"{quantity} {product.unit}"
        }

    # Amount-based calculation
    if amount is not None:
        amount = to_decimal(amount)

        if amount <= 0:
            raise ValueError("Amount must be greater than zero.")

        if product_price <= 0:
            raise ValueError(
                "This product does not have a usable selling price."
            )

        quantity = round_quantity(amount / product_price)

        return {
            "product": product.name,
            "quantity": quantity,
            "unit": product.unit,
            "unit_price": product_price,
            "total": round_money(amount),
            "description": f"₹{amount} worth"
        }

    # Pack-based calculation
    pack_count = to_decimal(pack_count)

    if pack_count <= 0:
        raise ValueError("Pack count must be greater than zero.")

    pack_quantity = to_decimal(pack.quantity)
    pack_price = to_decimal(pack.price)

    if pack_quantity <= 0 or pack_price < 0:
        raise ValueError("Invalid pack details.")

    actual_quantity = round_quantity(pack_quantity * pack_count)
    total = round_money(pack_price * pack_count)

    return {
        "product": product.name,
        "quantity": actual_quantity,
        "unit": product.unit,
        "unit_price": round_money(pack_price / pack_quantity),
        "total": total,
        "pack_name": pack.pack_name,
        "pack_count": pack_count,
        "description": f"{pack_count} x {pack.pack_name}"
    }


def calculate_total(lines):
    if not lines:
        raise ValueError("No products to calculate.")

    total = sum(
        (to_decimal(line["total"]) for line in lines),
        Decimal("0.00")
    )

    return round_money(total)


def handle_calculation_request(nlu_result, products):
    """
    Deterministically compute product price totals or pure arithmetic
    calculations without letting the LLM invent prices or math.
    """
    entities = nlu_result.get("entities") or {}
    raw_items = entities.get("items") or []
    amount = parse_positive_decimal(entities.get("amount"))
    expression = entities.get("calculation")

    # 1. Product-based calculation using real DB prices
    if raw_items:
        lines = []
        descriptions = []

        for raw in raw_items:
            resolved = resolve_product_item(raw, products)
            status = resolved["product_status"]

            if status == "AMBIGUOUS":
                names = ", ".join(p.name for p in resolved["product_candidates"])
                return {
                    "status": "NEEDS_CLARIFICATION",
                    "response": f"Kaunsa product? {names} mein se bataiye."
                }

            if status in ("NOT_FOUND", "NOT_PROVIDED") or resolved["product"] is None:
                missing_name = resolved.get("product_name") or "Product"
                return {
                    "status": "NOT_FOUND",
                    "response": f"{missing_name} inventory mein nahi mila, isliye uska daam calculate nahi ho sakta."
                }

            product = resolved["product"]

            if resolved.get("unit_incompatible"):
                return {
                    "status": "NEEDS_CLARIFICATION",
                    "response": f"{product.name} {product.unit} mein bikta hai. Kripya {product.unit} mein quantity bataiye."
                }

            if resolved.get("pack_id"):
                pack = next(
                    (pk for pk in getattr(product, "packs", []) if pk.id == resolved["pack_id"]),
                    None
                )
                line = calculate_product_line(
                    product,
                    pack=pack,
                    pack_count=resolved.get("quantity") or Decimal("1")
                )
                lines.append(line)
                descriptions.append(
                    f"{line['description']} {product.name} = ₹{line['total']}"
                )

            elif resolved.get("quantity") is not None:
                qty, ok = convert_quantity_to_product_unit(
                    resolved["quantity"], resolved.get("unit"), product.unit
                )
                if not ok:
                    return {
                        "status": "NEEDS_CLARIFICATION",
                        "response": f"{product.name} {product.unit} mein bikta hai."
                    }
                line = calculate_product_line(product, quantity=qty)
                lines.append(line)
                descriptions.append(
                    f"{qty} {product.unit} {product.name} = ₹{line['total']}"
                )

            elif amount is not None and len(raw_items) == 1:
                line = calculate_product_line(product, amount=amount)
                return {
                    "status": "CALCULATION_COMPLETED",
                    "response": (
                        f"₹{line['total']} mein {line['quantity']} {product.unit} "
                        f"{product.name} milega (rate ₹{product.price} per {product.unit})."
                    )
                }

            else:
                return {
                    "status": "CALCULATION_COMPLETED",
                    "response": f"{product.name} ka daam ₹{product.price} per {product.unit} hai."
                }

        grand_total = calculate_total(lines)
        if len(descriptions) == 1:
            return {
                "status": "CALCULATION_COMPLETED",
                "response": f"{descriptions[0]}."
            }
        return {
            "status": "CALCULATION_COMPLETED",
            "response": f"{' + '.join(descriptions)}. Kul ₹{grand_total}."
        }

    # 2. Pure arithmetic calculation
    if expression:
        try:
            value = safe_eval_arithmetic(str(expression))
            return {
                "status": "CALCULATION_COMPLETED",
                "response": f"Hisab ke mutabik kul {value} hota hai."
            }
        except ValueError as err:
            return {
                "status": "ERROR",
                "response": str(err)
            }

    return {
        "status": "NEEDS_CLARIFICATION",
        "response": "Kya calculate karna hai? Kripya product aur quantity ya sankhya bataiye."
    }
