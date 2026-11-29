import json

from services.llm_service import get_groq_client, MODEL


def resolve_product_with_llm(spoken_name, products, return_details=False):
    """
    Match a spoken product name against the shop's catalogue.

    Returns a database product (or detailed match dict when return_details=True)
    only when Groq selects valid product ID(s) from the supplied catalogue.
    """

    empty_result = {"status": "NOT_FOUND", "product": None, "candidates": []}

    if not spoken_name or not products:
        return empty_result if return_details else None

    catalogue = []

    for product in products:
        aliases = [
            alias.alias
            for alias in getattr(product, "aliases", [])
        ]

        catalogue.append({
            "id": product.id,
            "name": product.name,
            "unit": getattr(product, "unit", None),
            "aliases": aliases
        })

    system_prompt = """
You are a product-matching assistant for an Indian shop.

Match the spoken product name against the supplied catalogue.

Understand Hindi, Devanagari Hindi, Hinglish and English.

Rules:
1. Select only product IDs that exist in the catalogue.
2. Consider translations, transliterations and common spoken variations.
3. Prefer the most specific matching product.
4. Do not match a generic product to a specific variant without
   sufficient evidence; if multiple variants are plausible, return "ambiguous"
   with their candidate_ids.
5. Never invent a product or product ID.
6. Do not use quantity, price or stock to guess the product.

Return JSON only:

For a confident single match:
{
    "status": "matched",
    "product_id": 1,
    "candidate_ids": [1],
    "confidence": "high"
}

For multiple plausible matches:
{
    "status": "ambiguous",
    "product_id": null,
    "candidate_ids": [1, 2],
    "confidence": "medium"
}

For no match:
{
    "status": "unmatched",
    "product_id": null,
    "candidate_ids": [],
    "confidence": "low"
}
"""

    user_prompt = f"""
SHOP CATALOGUE:
{json.dumps(catalogue, ensure_ascii=False)}

SPOKEN PRODUCT:
{spoken_name}
"""

    try:
        client = get_groq_client()
        completion = client.chat.completions.create(
            model=MODEL,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            response_format={"type": "json_object"},
            reasoning_effort="low",
            temperature=0.1,
            max_completion_tokens=1024
        )

        content = completion.choices[0].message.content

        if not content:
            return empty_result if return_details else None

        result = json.loads(content)
        product_map = {p.id: p for p in products}

        if result.get("status") == "ambiguous":
            candidate_ids = result.get("candidate_ids") or []
            candidates = [
                product_map[cid]
                for cid in candidate_ids
                if not isinstance(cid, bool) and isinstance(cid, int) and cid in product_map
            ]
            if len(candidates) > 1:
                if return_details:
                    return {
                        "status": "AMBIGUOUS",
                        "product": None,
                        "candidates": candidates
                    }
                return None

        if (
            result.get("status") != "matched"
            or result.get("confidence") != "high"
        ):
            return empty_result if return_details else None

        product_id = result.get("product_id")

        if isinstance(product_id, bool) or not isinstance(product_id, int):
            return empty_result if return_details else None

        matched = product_map.get(product_id)
        if not matched:
            return empty_result if return_details else None

        if return_details:
            return {
                "status": "FOUND",
                "product": matched,
                "candidates": [matched]
            }
        return matched

    except Exception:
        return empty_result if return_details else None
