import os
import json
import math

from dotenv import load_dotenv
from groq import BadRequestError, Groq

from services.entity_extractor import extract_payment_method


load_dotenv()

MODEL = "openai/gpt-oss-20b"

ALLOWED_INTENTS = {
    "greeting",
    "record_sale",
    "record_payment",
    "query_records",
    "manage_purchase",
    "calculate",
    "out_of_scope",
    "unknown"
}

VALID_PAYMENT_METHODS = {"cash", "upi", "udhaar"}

ALLOWED_QUERY_TYPES = {
    "sales_summary",
    "customer_balance",
    "total_udhaar",
    "customers_with_udhaar",
    "product_stock",
    "low_stock",
    "out_of_stock",
    "product_price",
    "reorder_recommendation",
    "receiving_status",
    "create_draft",
    "add_to_draft",
    "send_order",
    "sales_trend",
    "product_performance",
    "inventory_demand",
    "customer_credit_trend",
    "anomaly_check",
    "profit_analysis",
    None,
}

ALLOWED_PERIODS = {
    "daily",
    "today",
    "yesterday",
    "weekly",
    "this_week",
    "last_week",
    "monthly",
    "this_month",
    "last_month",
    None,
}


_GROQ_CLIENTS = {}


def get_groq_client():
    """
    Create and reuse the Groq client per API key so HTTPS connections stay warm.
    Missing API keys will not prevent Flask from starting.
    """
    api_key = os.getenv("GROQ_API_KEY")

    if not api_key:
        raise RuntimeError("GROQ_API_KEY is missing.")

    client = _GROQ_CLIENTS.get(api_key)
    if client is None:
        client = Groq(
            api_key=api_key,
            timeout=15.0,
            max_retries=0
        )
        _GROQ_CLIENTS[api_key] = client

    return client


def build_shop_context(products=None, customers=None):
    """Build lightweight, non-sensitive shop catalogue and customer context for NLU."""
    product_list = []
    for p in (products or [])[:120]:
        aliases = [
            a.alias for a in getattr(p, "aliases", [])
            if getattr(a, "alias", None)
        ]
        packs = [
            {
                "pack_name": pk.pack_name,
                "quantity": str(pk.quantity),
                "price": str(pk.price),
            }
            for pk in getattr(p, "packs", [])
            if getattr(pk, "is_active", True)
        ]
        entry = {
            "name": p.name,
            "unit": p.unit,
        }
        if aliases:
            entry["aliases"] = aliases
        if packs:
            entry["packs"] = packs
        product_list.append(entry)

    customer_list = [
        c.name for c in (customers or [])[:120]
        if getattr(c, "name", None)
    ]

    return {
        "products": product_list,
        "customers": customer_list,
    }


def _parse_numeric_or_none(value, field_name):
    if value is None or isinstance(value, bool):
        if isinstance(value, bool):
            raise ValueError(f"Invalid {field_name}.")
        return None

    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} must be finite.")
        return value

    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            parsed = float(stripped)
        except ValueError:
            raise ValueError(f"{field_name} must be numeric.")
        if not math.isfinite(parsed):
            raise ValueError(f"{field_name} must be finite.")
        return stripped

    raise ValueError(f"Invalid {field_name}.")


def validate_result(result):
    if not isinstance(result, dict):
        raise ValueError("Groq response must be a JSON object.")

    if result.get("intent") not in ALLOWED_INTENTS:
        raise ValueError("Unsupported intent returned by Groq.")

    if result.get("confidence") not in {"high", "medium", "low"}:
        raise ValueError("Invalid confidence returned by Groq.")

    if not isinstance(result.get("entities"), dict):
        raise ValueError("Invalid entities returned by Groq.")

    if not isinstance(result.get("needs_clarification"), bool):
        result["needs_clarification"] = bool(result.get("needs_clarification", False))

    if not isinstance(result.get("response"), (str, type(None))):
        raise ValueError("Invalid response.")

    if not isinstance(result.get("clarification_reason"), (str, type(None))):
        result["clarification_reason"] = None

    language = result.get("language")
    if language not in {"hi", "hinglish", "en", "mixed"}:
        result["language"] = "hinglish"

    result["addressed_assistant"] = bool(result.get("addressed_assistant", False))

    missing_info = result.get("missing_info")
    if not isinstance(missing_info, list):
        result["missing_info"] = []
    else:
        result["missing_info"] = [str(x) for x in missing_info if x]

    entities = result["entities"]

    # Ensure the backend always receives the expected keys.
    entities.setdefault("customer", None)
    entities.setdefault("supplier", None)
    entities.setdefault("items", [])
    entities.setdefault("amount", None)
    entities.setdefault("payment_method", None)
    entities.setdefault("query_type", None)
    entities.setdefault("period", None)
    entities.setdefault("calculation", None)

    if entities["query_type"] not in ALLOWED_QUERY_TYPES:
        entities["query_type"] = None

    if entities["period"] not in ALLOWED_PERIODS:
        entities["period"] = None

    if not isinstance(entities["items"], list):
        raise ValueError("Entities.items must be a list.")

    normalized_items = []
    for item in entities["items"]:
        if not isinstance(item, dict):
            raise ValueError("Invalid product item.")

        product_val = item.get("product")
        if product_val is None and "product_name" in item:
            product_val = item.get("product_name")
        if not isinstance(product_val, (str, type(None))):
            raise ValueError("Invalid product name.")

        unit_val = item.get("unit")
        if not isinstance(unit_val, (str, type(None))):
            raise ValueError("Invalid product unit.")

        pack_val = item.get("pack_name")
        if not isinstance(pack_val, (str, type(None))):
            pack_val = None

        qty_val = _parse_numeric_or_none(item.get("quantity"), "Product quantity")

        if any(v is not None for v in (product_val, qty_val, unit_val, pack_val)):
            normalized_items.append({
                "product": product_val.strip() if isinstance(product_val, str) and product_val.strip() else None,
                "quantity": qty_val,
                "unit": unit_val.strip() if isinstance(unit_val, str) and unit_val.strip() else None,
                "pack_name": pack_val.strip() if isinstance(pack_val, str) and pack_val.strip() else None,
            })

    entities["items"] = normalized_items

    if not isinstance(entities["customer"], (str, type(None))):
        raise ValueError("Invalid customer.")
    if isinstance(entities["customer"], str):
        entities["customer"] = entities["customer"].strip() or None

    raw_pm = entities["payment_method"]
    if raw_pm is not None:
        if not isinstance(raw_pm, str):
            raise ValueError("Invalid payment_method.")
        normalized_pm = extract_payment_method(raw_pm) or raw_pm.lower().strip()
        if normalized_pm not in VALID_PAYMENT_METHODS:
            entities["payment_method"] = None
        else:
            entities["payment_method"] = normalized_pm

    entities["amount"] = _parse_numeric_or_none(entities["amount"], "Amount")

    return result


def _parse_json_content(content):
    if not content:
        raise RuntimeError("Groq returned an empty response.")
    stripped = content.strip()
    if stripped.startswith("```"):
        stripped = stripped.strip("`")
        if stripped.lower().startswith("json"):
            stripped = stripped[4:].strip()
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end != -1 and end >= start:
        stripped = stripped[start:end + 1]
    return json.loads(stripped)


def understand_message(text, context=None, shop_context=None):

    if not text or not text.strip():
        raise ValueError("Message cannot be empty.")

    shop_context_block = ""
    if shop_context:
        shop_context_block = f"\nSHOP CONTEXT (match spoken names to real records; never invent):\n{json.dumps(shop_context, ensure_ascii=False)}\n"

    system_prompt = f"""
You are Chotu (छोटू), NLU engine for DukaanSathi AI (Indian kirana voice assistant).
Understand Hindi (Devanagari), Roman Hindi, Hinglish, English, code-switched speech, spoken numbers/fractions ("do"=2, "aadha"=0.5, "dedh"=1.5, "dhai"=2.5, "paanch sau"=500).

Classify into one intent: greeting, record_sale, record_payment, query_records, manage_purchase, calculate, out_of_scope, unknown.

CHOTU IDENTITY RULE:
- "Chotu"/"Chhotu"/"छोटू" is YOUR name. When used as vocative addressing (start/middle/end, e.g. "Chotu, Ramesh ko 2 kg rice do", "Chotu, aaj ki sale?"), set "addressed_assistant": true and NEVER put Chotu in "entities.customer".
- Only put "Chotu" in "entities.customer" if Chotu is unmistakably the buyer/payer/debtor (e.g. "Chotu ko 2 kg rice udhaar do", "Chotu ka udhaar kitna hai?").

RULES:
- Understand meaning across any sentence order ("Ramesh ko 2 kilo chawal de do", "Do kilo rice Ramesh ko diya", "Ramesh ne 2 kilo chawal kharida" -> all record_sale).
- Credit sale ("Ramesh ko 500 ka samaan udhaar diya") -> record_sale, payment_method="udhaar".
- Repayment ("Ramesh ne 500 udhaar chukaya" / "Ramesh se 500 mile") -> record_payment.
- Payment methods: cash/nagad/नकद->"cash"; upi/online/gpay/phonepe/paytm->"upi"; udhaar/उधार/credit/khata->"udhaar"; else null.
- Never invent products, customers, prices, quantities, or claim DB updates happened.
- If multiple DB products match a generic spoken term (e.g. "chawal" -> Basmati Rice & Kolam Rice), keep the spoken term so Python clarifies. Put pack names (e.g. "5 kg bag") in item.pack_name.

INTENTS:
- record_sale: selling goods; extract items[], customer, amount, payment_method, missing_info[].
- record_payment: receiving repayment for prior udhaar; extract customer, amount, payment_method (cash/upi only if stated).
- query_records: set entities.query_type:
  "sales_summary" | "customer_balance" | "total_udhaar" | "customers_with_udhaar" | "product_stock" | "low_stock" | "out_of_stock" | "product_price" | "reorder_recommendation" ("chawal kitna order karna chahiye") | "receiving_status" ("kitna stock receive hua") | "sales_trend" | "product_performance" | "inventory_demand" (running out soon / restock / consumption) | "customer_credit_trend" (increasing udhaar / overdue) | "anomaly_check" (unusual activity / spikes / duplicates) | "profit_analysis" (profit / margin / COGS / expenses). Set entities.period ("today"|"yesterday"|"this_week"|"last_week"|"weekly"|"this_month"|"last_month"|"monthly"|null; use null for total current udhaar like "pura udhaar kitna hai"). Sales totals for a timeframe ("is hafte ki sale", "pichle hafte kitna udhar hua") use "sales_summary" or "total_udhaar" with period; period comparisons ("kaisi rahi", "comparison") use "sales_trend".
- manage_purchase: creating/editing/sending supplier purchase orders ("purchase list bana do" -> query_type="create_draft"; "is order mein 10 kilo sugar add karo" -> query_type="add_to_draft", items[]; "supplier ko order bhejne ke liye taiyar karo" -> query_type="send_order", supplier). Never claim PO created/sent.
- calculate: product price/quantity calc (put items[]/amount) OR arithmetic math (put expression like "250 + 175" in entities.calculation). Never compute totals yourself.
- greeting: greetings, well-being ("kaise ho?", "kya haal hai?", "namaste", "shukriya"). Give warm 1-2 sentence Hindi/Hinglish response.
- out_of_scope: non-shop requests (weather, jokes, news, cricket, tickets, etc.). Politely state it's outside capability and mention shop help.
- unknown: garbled/unclear speech (needs_clarification=true).
{shop_context_block}
Return ONLY valid JSON:
{{"intent":"unknown","confidence":"low","language":"hinglish","addressed_assistant":false,"entities":{{"customer":null,"supplier":null,"items":[],"amount":null,"payment_method":null,"query_type":null,"period":null,"calculation":null}},"missing_info":[],"needs_clarification":false,"clarification_reason":null,"response":null}}
Note: each item in items has keys product, quantity, unit, pack_name. Set response=null for record_sale, record_payment, query_records, manage_purchase, calculate. No Markdown.
"""

    messages = [
        {"role": "system", "content": system_prompt}
    ]

    if context:
        messages.append({
            "role": "system",
            "content": f"""Ongoing state: {json.dumps(context, ensure_ascii=False, default=str)}
If user greets ("kaise ho"), asks out_of_scope (weather/joke), or cancels, return greeting/out_of_scope/unknown honestly. Extract only new reply fields."""
        })

    messages.append({
        "role": "user",
        "content": text
    })

    client = get_groq_client()

    try:
        completion = client.chat.completions.create(
            model=MODEL,
            messages=messages,
            response_format={"type": "json_object"},
            reasoning_effort="low",
            temperature=0.1,
            max_completion_tokens=600
        )
    except BadRequestError:
        completion = client.chat.completions.create(
            model=MODEL,
            messages=messages,
            reasoning_effort="low",
            temperature=0.1,
            max_completion_tokens=600
        )

    content = completion.choices[0].message.content
    result = _parse_json_content(content)

    return validate_result(result)
