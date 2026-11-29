import uuid
from decimal import Decimal

from flask import (
    Blueprint,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy.orm import joinedload

from database.models import Product, PurchaseOrder, Shop, Supplier
from services.permissions import owner_required
from services.purchase_service import (
    DuplicateReceiptError,
    assign_product_supplier_and_reorder,
    cancel_purchase_order,
    create_or_update_supplier,
    create_purchase_order,
    mark_purchase_order_ordered,
    receive_purchase_order_goods,
    update_draft_purchase_order,
)
from services.reorder_service import get_shop_reorder_recommendations
from services.supplier_comm import get_default_supplier_channel

purchases = Blueprint("purchases", __name__)


def _require_shop_id():
    if not current_user.shop_id:
        abort(403)
    return current_user.shop_id


def _is_owner():
    return getattr(current_user, "role", None) == "owner"


# ---------------------------------------------------------------------------
# Suppliers
# ---------------------------------------------------------------------------

@purchases.route("/suppliers", methods=["GET", "POST"])
@login_required
def supplier_list():
    shop_id = _require_shop_id()

    if request.method == "POST":
        if not _is_owner():
            abort(403)
        try:
            sup = create_or_update_supplier(
                shop_id=shop_id,
                supplier_name=request.form.get("supplier_name"),
                contact_person=request.form.get("contact_person"),
                phone=request.form.get("phone"),
                address=request.form.get("address"),
                notes=request.form.get("notes"),
            )
            flash(f"Supplier {sup.supplier_name} saved.")
        except ValueError as err:
            flash(str(err))
        return redirect(url_for("purchases.supplier_list"))

    suppliers = Supplier.query.filter_by(shop_id=shop_id).order_by(Supplier.supplier_name.asc()).all()
    products = (
        Product.query
        .options(joinedload(Product.preferred_supplier))
        .filter_by(shop_id=shop_id)
        .order_by(Product.name.asc())
        .all()
    )
    return render_template(
        "suppliers.html",
        suppliers=suppliers,
        products=products,
        can_manage=_is_owner(),
    )


@purchases.route("/suppliers/<int:supplier_id>/edit", methods=["POST"])
@owner_required
def edit_supplier(supplier_id):
    shop_id = _require_shop_id()
    Supplier.query.filter_by(id=supplier_id, shop_id=shop_id).first_or_404()
    try:
        sup = create_or_update_supplier(
            shop_id=shop_id,
            supplier_name=request.form.get("supplier_name"),
            contact_person=request.form.get("contact_person"),
            phone=request.form.get("phone"),
            address=request.form.get("address"),
            notes=request.form.get("notes"),
            supplier_id=supplier_id,
        )
        flash(f"Supplier {sup.supplier_name} updated.")
    except ValueError as err:
        flash(str(err))
    return redirect(url_for("purchases.supplier_list"))


@purchases.route("/suppliers/assign-product", methods=["POST"])
@owner_required
def assign_product_supplier():
    shop_id = _require_shop_id()
    product_id = request.form.get("product_id")
    Product.query.filter_by(id=product_id, shop_id=shop_id).first_or_404()

    try:
        prod = assign_product_supplier_and_reorder(
            shop_id=shop_id,
            product_id=product_id,
            supplier_id=request.form.get("supplier_id") or None,
            lead_time_days=request.form.get("lead_time_days"),
            safety_stock=request.form.get("safety_stock"),
        )
        flash(f"Reorder settings updated for {prod.name}.")
    except ValueError as err:
        flash(str(err))
    return redirect(url_for("purchases.supplier_list"))


# ---------------------------------------------------------------------------
# Smart Reorder & Purchase Orders
# ---------------------------------------------------------------------------

@purchases.route("/purchases", methods=["GET"])
@login_required
def purchase_orders():
    shop_id = _require_shop_id()
    reorder_plan = get_shop_reorder_recommendations(shop_id)
    suppliers = Supplier.query.filter_by(shop_id=shop_id).order_by(Supplier.supplier_name.asc()).all()
    products = Product.query.filter_by(shop_id=shop_id).order_by(Product.name.asc()).all()
    orders = (
        PurchaseOrder.query
        .options(joinedload(PurchaseOrder.supplier), joinedload(PurchaseOrder.items))
        .filter_by(shop_id=shop_id)
        .order_by(PurchaseOrder.created_at.desc())
        .all()
    )
    return render_template(
        "purchases.html",
        reorder_plan=reorder_plan,
        suppliers=suppliers,
        products=products,
        orders=orders,
        can_manage=_is_owner(),
    )


@purchases.route("/purchases/create", methods=["POST"])
@owner_required
def create_order():
    shop_id = _require_shop_id()
    is_json = request.is_json

    try:
        if is_json:
            payload = request.get_json(silent=True) or {}
            items_spec = payload.get("items") or []
            supplier_id = payload.get("supplier_id")
            notes = payload.get("notes")
            status = payload.get("status") or "Draft"
        else:
            supplier_id = request.form.get("supplier_id") or None
            notes = request.form.get("notes")
            status = "Ordered" if request.form.get("submit_action") == "order" else "Draft"
            product_ids = request.form.getlist("product_id")
            items_spec = []
            for pid in product_ids:
                include_flag = request.form.get(f"include_{pid}")
                # For manual single-product/quick-add forms, include_flag isn't present
                if request.form.get("mode") == "reorder_list" and not include_flag:
                    continue
                qty_raw = (request.form.get(f"qty_{pid}") or request.form.get("quantity") or "").strip()
                price_raw = (request.form.get(f"price_{pid}") or request.form.get("purchase_price") or "").strip()
                if not qty_raw:
                    continue
                try:
                    if Decimal(qty_raw) <= 0:
                        continue
                except Exception:
                    raise ValueError("Invalid quantity provided.")
                items_spec.append({
                    "product_id": int(pid),
                    "ordered_quantity": qty_raw,
                    "purchase_price": price_raw if price_raw != "" else None,
                })

        po = create_purchase_order(
            shop_id=shop_id,
            items_spec=items_spec,
            supplier_id=supplier_id,
            notes=notes,
            status=status,
        )
    except ValueError as err:
        if is_json:
            return jsonify({"success": False, "error": str(err)}), 400
        flash(str(err))
        return redirect(url_for("purchases.purchase_orders"))
    except Exception:
        if is_json:
            return jsonify({"success": False, "error": "Could not create purchase order."}), 500
        flash("Could not create purchase order.")
        return redirect(url_for("purchases.purchase_orders"))

    if is_json:
        return jsonify({"success": True, "po_id": po.id, "order_number": po.order_number, "status": po.status, "total_amount": str(po.total_amount)}), 201

    flash(f"Purchase order {po.order_number} created ({po.status}).")
    return redirect(url_for("purchases.order_detail", po_id=po.id))


@purchases.route("/purchases/<int:po_id>", methods=["GET"])
@login_required
def order_detail(po_id):
    shop_id = _require_shop_id()
    po = (
        PurchaseOrder.query
        .options(
            joinedload(PurchaseOrder.supplier),
            joinedload(PurchaseOrder.items),
            joinedload(PurchaseOrder.receipts),
        )
        .filter_by(id=po_id, shop_id=shop_id)
        .first_or_404()
    )
    shop = Shop.query.filter_by(id=shop_id).first()
    suppliers = Supplier.query.filter_by(shop_id=shop_id).order_by(Supplier.supplier_name.asc()).all()
    products = Product.query.filter_by(shop_id=shop_id).order_by(Product.name.asc()).all()
    dispatch = get_default_supplier_channel().prepare_order_dispatch(
        po, shop.shop_name if shop else "DukaanSathi Shop"
    )
    receipt_token = uuid.uuid4().hex
    return render_template(
        "purchase_order_detail.html",
        po=po,
        suppliers=suppliers,
        products=products,
        dispatch=dispatch,
        receipt_token=receipt_token,
        can_manage=_is_owner(),
    )


@purchases.route("/purchases/<int:po_id>/update", methods=["POST"])
@owner_required
def update_order(po_id):
    shop_id = _require_shop_id()
    PurchaseOrder.query.filter_by(id=po_id, shop_id=shop_id).first_or_404()

    try:
        items_updates = []
        for item_id_str in request.form.getlist("item_id"):
            iid = int(item_id_str)
            remove_flag = bool(request.form.get(f"remove_{iid}"))
            items_updates.append({
                "item_id": iid,
                "remove": remove_flag,
                "ordered_quantity": request.form.get(f"qty_{iid}"),
                "purchase_price": request.form.get(f"price_{iid}"),
            })

        add_items = []
        add_pid = (request.form.get("add_product_id") or "").strip()
        add_qty = (request.form.get("add_quantity") or "").strip()
        if add_pid and add_qty:
            add_items.append({
                "product_id": int(add_pid),
                "ordered_quantity": add_qty,
                "purchase_price": request.form.get("add_price"),
                "mode": "add",
            })

        po = update_draft_purchase_order(
            shop_id=shop_id,
            po_id=po_id,
            items_updates=items_updates,
            add_items=add_items,
            supplier_id=request.form.get("supplier_id"),
            notes=request.form.get("notes"),
        )
        flash(f"Draft order {po.order_number} updated (Total: ₹{po.total_amount}).")
    except ValueError as err:
        flash(str(err))
    return redirect(url_for("purchases.order_detail", po_id=po_id))


@purchases.route("/purchases/<int:po_id>/send", methods=["POST"])
@owner_required
def send_order(po_id):
    shop_id = _require_shop_id()
    PurchaseOrder.query.filter_by(id=po_id, shop_id=shop_id).first_or_404()
    try:
        po = mark_purchase_order_ordered(
            shop_id=shop_id,
            po_id=po_id,
            supplier_id=request.form.get("supplier_id"),
        )
        flash(f"Order {po.order_number} marked as Ordered. Inventory updates only after goods receipt is confirmed.")
    except ValueError as err:
        flash(str(err))
    return redirect(url_for("purchases.order_detail", po_id=po_id))


@purchases.route("/purchases/<int:po_id>/cancel", methods=["POST"])
@owner_required
def cancel_order(po_id):
    shop_id = _require_shop_id()
    PurchaseOrder.query.filter_by(id=po_id, shop_id=shop_id).first_or_404()
    try:
        po = cancel_purchase_order(shop_id=shop_id, po_id=po_id)
        flash(f"Order {po.order_number} cancelled.")
    except ValueError as err:
        flash(str(err))
    return redirect(url_for("purchases.order_detail", po_id=po_id))


@purchases.route("/purchases/<int:po_id>/receive", methods=["POST"])
@owner_required
def receive_order(po_id):
    shop_id = _require_shop_id()
    PurchaseOrder.query.filter_by(id=po_id, shop_id=shop_id).first_or_404()
    is_json = request.is_json

    try:
        if is_json:
            payload = request.get_json(silent=True) or {}
            receipts_spec = payload.get("items") or []
            idem_key = payload.get("idempotency_key")
            notes = payload.get("notes")
        else:
            idem_key = request.form.get("idempotency_key")
            notes = request.form.get("receipt_notes")
            receipts_spec = []
            for item_id_str in request.form.getlist("item_id"):
                iid = int(item_id_str)
                qty_raw = (request.form.get(f"recv_qty_{iid}") or "").strip()
                if not qty_raw:
                    continue
                price_raw = (request.form.get(f"recv_price_{iid}") or "").strip()
                receipts_spec.append({
                    "item_id": iid,
                    "received_quantity": qty_raw,
                    "purchase_price": price_raw if price_raw != "" else None,
                })

        po, receipt = receive_purchase_order_goods(
            shop_id=shop_id,
            po_id=po_id,
            receipts_spec=receipts_spec,
            user_id=current_user.id,
            idempotency_key=idem_key,
            notes=notes,
        )
    except DuplicateReceiptError as err:
        if is_json:
            return jsonify({"success": False, "error": str(err)}), 409
        flash(str(err))
        return redirect(url_for("purchases.order_detail", po_id=po_id))
    except ValueError as err:
        if is_json:
            return jsonify({"success": False, "error": str(err)}), 400
        flash(str(err))
        return redirect(url_for("purchases.order_detail", po_id=po_id))
    except Exception:
        if is_json:
            return jsonify({"success": False, "error": "Receiving failed."}), 500
        flash("Could not record received goods. Changes were rolled back.")
        return redirect(url_for("purchases.order_detail", po_id=po_id))

    if is_json:
        return jsonify({
            "success": True,
            "po_id": po.id,
            "status": po.status,
            "receipt_id": receipt.id,
            "total_amount": str(po.total_amount),
        }), 200

    flash(f"Goods receipt #{receipt.id} recorded. Order status: {po.status}.")
    return redirect(url_for("purchases.order_detail", po_id=po_id))


@purchases.route("/purchases/<int:po_id>/download", methods=["GET"])
@login_required
def download_order(po_id):
    shop_id = _require_shop_id()
    po = (
        PurchaseOrder.query
        .options(joinedload(PurchaseOrder.supplier), joinedload(PurchaseOrder.items))
        .filter_by(id=po_id, shop_id=shop_id)
        .first_or_404()
    )
    shop = Shop.query.filter_by(id=shop_id).first()
    dispatch = get_default_supplier_channel().prepare_order_dispatch(
        po, shop.shop_name if shop else "DukaanSathi Shop"
    )
    return Response(
        dispatch["message_text"] + "\n\n" + dispatch["disclaimer"] + "\n",
        mimetype="text/plain",
        headers={"Content-Disposition": f"attachment; filename={po.order_number}.txt"},
    )
