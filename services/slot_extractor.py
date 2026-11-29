import json
from decimal import Decimal, InvalidOperation
from services.llm_service import get_groq_client, MODEL
from services.entity_extractor import extract_payment_method, parse_spoken_number

WORKFLOW_FIELDS = {
    "product_creation": {
        "product_name": "Product name, if explicitly mentioned",
        "unit": "Product unit",
        "cost_price": "Buying price",
        "selling_price": "Selling price",
        "stock_quantity": "Current opening stock",
    },
    "record_sale": {
        "customer": "Customer name",
        "payment_method": "cash, upi or udhaar",
        "amount": "Sale amount, if explicitly mentioned",
        "items": (
            "List of product items. Each item can contain "
            "product, quantity, unit and pack_name."
        ),
    },
    "record_payment": {
        "customer": "Customer name",
        "amount": "Amount of repayment",
    },
}


def build_slot_schema(workflow):
    fields = WORKFLOW_FIELDS[workflow]

    properties = {}

    for field in fields:
        if field == "items":
            properties[field] = {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "product": {"type": ["string", "null"]},
                        "quantity": {"type": ["string", "null"]},
                        "unit": {"type": ["string", "null"]},
                        "pack_name": {"type": ["string", "null"]},
                    },
                    "required": ["product", "quantity", "unit", "pack_name"],
                    "additionalProperties": False
                }
            }

        elif field == "payment_method":
            properties[field] = {
                "type": ["string", "null"],
                "enum": ["cash", "upi", "udhaar", None]
            }

        else:
            properties[field] = {
                "type": ["string", "null"]
            }

    return {
        "type": "object",
        "properties": {
            "updates": {
                "type": "object",
                "properties": properties,
                "required": list(fields.keys()),
                "additionalProperties": False
            }
        },
        "required": ["updates"],
        "additionalProperties": False
    }


def _validate_number(value, field_name):
    """Validate extracted numeric values without guessing."""
    if isinstance(value, bool):
        raise ValueError(f"Invalid numeric value for {field_name}.")

    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        spoken = parse_spoken_number(str(value))
        if spoken is not None:
            number = spoken
        else:
            raise ValueError(f"Invalid numeric value for {field_name}.")

    if not number.is_finite() or number < 0:
        raise ValueError(f"Invalid numeric value for {field_name}.")

    return str(number)


def extract_conversation_slots(
        workflow,
        reply,
        current_state=None
):
    """
    Extract every explicitly mentioned field from one reply.

    Does not modify conversation state or database records.
    Missing fields are omitted, never returned as updates with null.
    """

    if workflow not in WORKFLOW_FIELDS:
        raise ValueError(f"Unsupported workflow: {workflow}")

    if not isinstance(reply, str) or not reply.strip():
        raise ValueError("Reply cannot be empty.")

    allowed_fields = WORKFLOW_FIELDS[workflow]

    system_prompt = f"""
You are Chotu's conversation information extractor.

Understand Hindi, Devanagari Hindi, Hinglish and English.

Active workflow: {workflow}

Allowed fields:
{json.dumps(allowed_fields, ensure_ascii=False)}

Existing conversation state:
{json.dumps(current_state or {{}}, ensure_ascii=False, default=str)}

Latest shopkeeper reply:
The latest reply is the ONLY source for new updates.
Existing state is context, not new information.

RULES:
1. Extract ALL fields explicitly mentioned in the latest reply.
2. Do not extract only the field Chotu last asked about.
3. Do not invent or assume missing values.
4. Do not return an update for a field not mentioned (use null).
5. "Chotu" / "छोटू" is YOUR assistant name. If the shopkeeper says "Chotu, ..." to address you, do NOT extract "Chotu" as customer. Only extract "Chotu" as customer if clearly referring to a customer (e.g. "Chotu ko").
6. For product_creation, extract buying price, selling price, stock quantity, unit and product name independently.
7. For record_sale, extract every product separately.
8. For record_sale items, each item may contain product, quantity, unit and pack_name. Convert spoken Hindi/English number words/fractions to numbers (e.g. "do" -> "2", "aadha" -> "0.5", "dedh" -> "1.5").
9. Payment method must be cash, upi or udhaar.
10. If a value is unclear, use null.
11. Do not calculate or infer financial values.

Return ONLY valid JSON.

For record_sale, use exactly this structure:
{{
    "updates": {{
        "customer": null,
        "payment_method": null,
        "amount": null,
        "items": []
    }}
}}

For product_creation, use exactly this structure:
{{
    "updates": {{
        "product_name": null,
        "unit": null,
        "cost_price": null,
        "selling_price": null,
        "stock_quantity": null
    }}
}}

For record_payment, use exactly this structure:
{{
    "updates": {{
        "customer": null,
        "amount": null
    }}
}}

Never invent a value.
"""
    client = get_groq_client()
    completion = client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": reply},
        ],
        response_format={"type": "json_object"},
        reasoning_effort="low",
        temperature=0.1,
        max_completion_tokens=2048
    )

    content = completion.choices[0].message.content

    if not content:
        raise RuntimeError("Groq returned an empty slot extraction.")

    result = json.loads(content)
    updates = result.get("updates")

    if not isinstance(updates, dict):
        raise ValueError("Invalid slot extraction response.")

    validated = {}

    for field in allowed_fields:
        value = updates.get(field)

        if value is None:
            continue

        if field in {
            "cost_price",
            "selling_price",
            "stock_quantity",
            "amount",
        }:
            try:
                validated[field] = _validate_number(value, field)
            except ValueError:
                continue

        elif field == "payment_method":
            method = extract_payment_method(str(value)) or str(value).strip().lower()
            if method in {"cash", "upi", "udhaar"}:
                validated[field] = method

        elif field == "items":
            if not isinstance(value, list):
                continue

            validated_items = []
            for item in value:
                if not isinstance(item, dict):
                    continue

                clean_item = {}
                product_val = item.get("product") or item.get("product_name")
                if isinstance(product_val, str) and product_val.strip():
                    clean_item["product"] = product_val.strip()

                qty_val = item.get("quantity")
                if qty_val is not None and not isinstance(qty_val, bool):
                    try:
                        clean_item["quantity"] = _validate_number(qty_val, "quantity")
                    except ValueError:
                        pass

                unit_val = item.get("unit")
                if isinstance(unit_val, str) and unit_val.strip():
                    clean_item["unit"] = unit_val.strip()

                pack_val = item.get("pack_name")
                if isinstance(pack_val, str) and pack_val.strip():
                    clean_item["pack_name"] = pack_val.strip()

                if clean_item:
                    validated_items.append(clean_item)

            if validated_items:
                validated[field] = validated_items

        else:
            if isinstance(value, str) and value.strip():
                validated[field] = value.strip()

    return validated
