import re
from urllib.parse import quote


UNCONFIRMED_DISPATCH_DISCLAIMER = (
    "Note: Opening a share link or downloading this purchase order only prepares the message — "
    "it does not verify that the supplier received or accepted the order."
)


def normalize_whatsapp_phone(phone):
    """
    Validate and normalize a supplier phone number into digits suitable for wa.me links.
    Returns None when missing or invalid so malformed WhatsApp links are never emitted.
    """
    if not phone:
        return None
    digits = re.sub(r"\D", "", str(phone))
    if len(digits) == 10:
        return "91" + digits
    if len(digits) == 11 and digits.startswith("0"):
        return "91" + digits[1:]
    if 11 <= len(digits) <= 15:
        return digits
    return None


def format_purchase_order_text(purchase_order, shop_name):
    """Render a clean, human-readable purchase order summary."""
    supplier = purchase_order.supplier
    lines = [
        f"PURCHASE ORDER: {purchase_order.order_number}",
        f"Shop: {shop_name}",
        f"Status: {purchase_order.status}",
        f"Date: {purchase_order.created_at.strftime('%Y-%m-%d %H:%M')} UTC",
        "",
    ]
    if supplier:
        lines.append(f"Supplier: {supplier.supplier_name}")
        if supplier.contact_person:
            lines.append(f"Contact: {supplier.contact_person}")
        if supplier.phone:
            lines.append(f"Phone: {supplier.phone}")
    else:
        lines.append("Supplier: Not assigned yet")

    lines.append("")
    lines.append("Items:")
    for idx, item in enumerate(purchase_order.items, start=1):
        prod_name = item.product.name if item.product else f"Product #{item.product_id}"
        unit = item.product.unit if item.product else ""
        lines.append(
            f"{idx}. {prod_name} — Qty: {item.ordered_quantity} {unit} "
            f"@ ₹{item.purchase_price} = ₹{item.total_amount}"
        )

    lines.append("")
    lines.append(f"Estimated Total: ₹{purchase_order.total_amount}")
    if purchase_order.notes:
        lines.append(f"Notes: {purchase_order.notes}")
    return "\n".join(lines)


class SupplierIntegrationChannel:
    """Extensible interface for dispatching purchase orders to supplier systems."""

    channel_name = "base"

    def prepare_order_dispatch(self, purchase_order, shop_name):
        raise NotImplementedError


class ManualShareChannel(SupplierIntegrationChannel):
    """
    Reliable fallback communication channel: generates downloadable plain-text PO
    plus a validated WhatsApp deep link (no fake delivery confirmation).
    """

    channel_name = "manual_share"

    def prepare_order_dispatch(self, purchase_order, shop_name):
        message_text = format_purchase_order_text(purchase_order, shop_name)
        supplier = purchase_order.supplier
        wa_digits = normalize_whatsapp_phone(supplier.phone) if supplier else None
        wa_url = (
            f"https://wa.me/{wa_digits}?text={quote(message_text)}"
            if wa_digits else None
        )
        return {
            "channel": self.channel_name,
            "order_number": purchase_order.order_number,
            "message_text": message_text,
            "whatsapp_valid": bool(wa_url),
            "whatsapp_url": wa_url,
            "confirmed_by_supplier": False,
            "disclaimer": UNCONFIRMED_DISPATCH_DISCLAIMER,
        }


def get_default_supplier_channel():
    return ManualShareChannel()
