from services.analytics_service import (
    detect_business_anomalies,
    get_customer_payment_patterns,
    get_inventory_demand_patterns,
    get_proactive_insights,
    get_profit_and_financial_analysis,
    get_product_performance,
    get_sales_trends,
)

ANALYTICS_QUERY_TYPES = {
    "sales_trend",
    "product_performance",
    "inventory_demand",
    "customer_credit_trend",
    "anomaly_check",
    "profit_analysis",
}


def _normalize_analytics_period(period):
    if period in ("daily", "today", "yesterday"):
        return "daily"
    if period in ("weekly", "this_week", "last_week"):
        return "weekly"
    if period in ("monthly", "this_month", "last_month"):
        return "monthly"
    return None


def _period_to_days(period):
    norm = _normalize_analytics_period(period)
    if norm == "daily":
        return 1
    if norm == "weekly":
        return 7
    return 30


def handle_analytics_query(query_type, shop_id, period=None):
    """
    Execute deterministic Python analytics for a shop and format a concise
    spoken Hindi/Hinglish summary plus structured supporting details.
    """
    period = _normalize_analytics_period(period)

    if query_type == "sales_trend":
        selected_period = period or "weekly"
        data = get_sales_trends(shop_id, period=selected_period)
        period_hi = {"daily": "aaj", "weekly": "pichhle 7 din", "monthly": "pichhle 30 din"}[selected_period]
        prev_hi = {"daily": "kal", "weekly": "uske pichhle hafte", "monthly": "pichhle mahine"}[selected_period]

        if data["current_transactions"] == 0 and data["previous_transactions"] == 0:
            return {
                "status": "ANALYTICS_COMPLETED",
                "response": f"{period_hi.capitalize()} aur {prev_hi} mein abhi tak koi sales record nahi mili hai.",
                "details": data,
            }

        if not data["sufficient_comparison"] or data["growth_pct"] is None:
            return {
                "status": "ANALYTICS_COMPLETED",
                "response": (
                    f"{period_hi.capitalize()} mein kul ₹{data['current_revenue']:.2f} ki sales hui "
                    f"({data['current_transactions']} transactions, avg ₹{data['average_transaction_value']:.2f}). "
                    f"Comparison ke liye {prev_hi} ka paryapt data abhi nahi hai."
                ),
                "details": data,
            }

        g = data["growth_pct"]
        direction = "zyada" if g >= 0 else "kam"
        return {
            "status": "ANALYTICS_COMPLETED",
            "response": (
                f"{period_hi.capitalize()} ki sales ₹{data['current_revenue']:.2f} rahi, jo {prev_hi} "
                f"(₹{data['previous_revenue']:.2f}) ke muqable {abs(g):.1f}% {direction} hai. "
                f"Average bill ₹{data['average_transaction_value']:.2f} raha."
            ),
            "details": data,
        }

    if query_type == "product_performance":
        days = _period_to_days(period or "monthly")
        data = get_product_performance(shop_id, days=days)
        top_rev = data["best_by_revenue"]
        inc = data["increasing_demand"]
        dec = data["declining_demand"]

        if not top_rev:
            return {
                "status": "ANALYTICS_COMPLETED",
                "response": f"Pichhle {days} dinon mein abhi koi product sales record nahi hui hain.",
                "details": data,
            }

        parts = [
            f"Pichhle {days} dinon mein sabse zyada {top_rev[0]['name']} bika "
            f"(₹{top_rev[0]['revenue']:.2f}, {top_rev[0]['quantity_sold']} {top_rev[0]['unit']})."
        ]
        if inc:
            names = ", ".join(f"{x['name']} (+{x['demand_change_pct']:.0f}%)" for x in inc[:2])
            parts.append(f"Badhti demand: {names}.")
        if dec:
            names = ", ".join(f"{x['name']} ({x['demand_change_pct']:.0f}%)" for x in dec[:2])
            parts.append(f"Kam hoti demand: {names}.")

        return {
            "status": "ANALYTICS_COMPLETED",
            "response": " ".join(parts),
            "details": data,
        }

    if query_type == "inventory_demand":
        data = get_inventory_demand_patterns(shop_id, window_days=14)
        soon = data["running_out_soon"]
        if not soon:
            return {
                "status": "ANALYTICS_COMPLETED",
                "response": "Abhi koi product jaldi khatam hone ya low-stock threshold ke paas nahi dikh raha hai.",
                "details": data,
            }

        snippets = []
        for item in soon[:3]:
            if item["prediction_reliable"] and item["estimated_days_to_depletion"] is not None:
                snippets.append(
                    f"{item['name']} (stock {item['actual_stock']} {item['unit']}, lagbhag {item['estimated_days_to_depletion']} din)"
                )
            else:
                snippets.append(f"{item['name']} (stock {item['actual_stock']} {item['unit']}, low threshold)")

        return {
            "status": "ANALYTICS_COMPLETED",
            "response": f"Ye products jaldi khatam ho sakte hain: {', '.join(snippets)}.",
            "details": data,
        }

    if query_type == "customer_credit_trend":
        data = get_customer_payment_patterns(shop_id, days=30)
        if data["total_outstanding"] <= 0 and not data["increasing_balances"]:
            return {
                "status": "ANALYTICS_COMPLETED",
                "response": "Abhi kisi customer ka udhaar baaki ya badhta hua nahi hai.",
                "details": data,
            }

        parts = [f"Kul baaki udhaar ₹{data['total_outstanding']:.2f} hai."]
        if data["increasing_balances"]:
            top_inc = ", ".join(
                f"{c['name']} (+₹{c['net_credit_change']:.2f})"
                for c in data["increasing_balances"][:3]
            )
            parts.append(f"Jin customers ka udhaar badh raha hai: {top_inc}.")
        elif data["highest_outstanding"]:
            top_c = data["highest_outstanding"][0]
            parts.append(f"Sabse zyada baaki {top_c['name']} par ₹{top_c['outstanding_balance']:.2f} hai.")

        if data["overdue_customers"]:
            parts.append(f"{len(data['overdue_customers'])} customer(s) ka payment 14+ din se pending hai.")

        return {
            "status": "ANALYTICS_COMPLETED",
            "response": " ".join(parts),
            "details": data,
        }

    if query_type == "anomaly_check":
        anomalies = detect_business_anomalies(shop_id)
        if not anomalies:
            return {
                "status": "ANALYTICS_COMPLETED",
                "response": "Pichhle 30 dinon ke data mein koi unusual activity ya anomaly nahi mili hai.",
                "details": {"anomalies": []},
            }

        top_msgs = " ".join(a["what_changed"] for a in anomalies[:2])
        return {
            "status": "ANALYTICS_COMPLETED",
            "response": f"{len(anomalies)} unusual pattern mile hain: {top_msgs}",
            "details": {"anomalies": anomalies},
        }

    if query_type == "profit_analysis":
        days = _period_to_days(period or "weekly")
        data = get_profit_and_financial_analysis(shop_id, days=days)
        if data["gross_revenue"] <= 0:
            return {
                "status": "ANALYTICS_COMPLETED",
                "response": f"Pichhle {days} dinon mein koi sales na hone se profit analysis available nahi hai.",
                "details": data,
            }

        if data["gross_profit"] is None:
            missing = ", ".join(data["missing_cost_products"][:3])
            return {
                "status": "ANALYTICS_COMPLETED",
                "response": (
                    f"Pichhle {days} dinon ka gross revenue ₹{data['gross_revenue']:.2f} hai. "
                    f"Lekin sabhi products ({missing}) ki purchase cost na hone se sahi profit calculate nahi ho sakta."
                ),
                "details": data,
            }

        top_prod = data["product_margins"][0] if data["product_margins"] else None
        top_text = (
            f" Sabse zyada gross profit {top_prod['name']} se ₹{top_prod['gross_profit']:.2f} ({top_prod['gross_margin_pct']:.1f}% margin) hua."
            if top_prod else ""
        )

        if data["net_profit"] is not None:
            return {
                "status": "ANALYTICS_COMPLETED",
                "response": (
                    f"Pichhle {days} dinon mein gross revenue ₹{data['gross_revenue']:.2f}, "
                    f"gross profit ₹{data['gross_profit']:.2f}, aur expenses (₹{data['total_expenses']:.2f}) ghatane ke baad "
                    f"net profit ₹{data['net_profit']:.2f} raha.{top_text}"
                ),
                "details": data,
            }

        return {
            "status": "ANALYTICS_COMPLETED",
            "response": (
                f"Pichhle {days} dinon mein gross revenue ₹{data['gross_revenue']:.2f} aur "
                f"gross profit ₹{data['gross_profit']:.2f} ({data['gross_margin_pct']:.1f}% margin) raha.{top_text} "
                f"Shop expenses record na hone se net profit alag se nahi nikala gaya hai."
            ),
            "details": data,
        }

    # Fallback: proactive overview
    insights = get_proactive_insights(shop_id)
    if not insights:
        return {
            "status": "ANALYTICS_COMPLETED",
            "response": "Abhi trends batane ke liye paryapt historical data nahi hai.",
            "details": {"proactive_insights": []},
        }
    return {
        "status": "ANALYTICS_COMPLETED",
        "response": " ".join(i["message"] for i in insights[:3]),
        "details": {"proactive_insights": insights},
    }
