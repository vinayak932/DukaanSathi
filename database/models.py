from email.policy import default

from flask_migrate import Migrate

from database.db import db
from flask_login import UserMixin
from datetime import datetime


class Shop(db.Model):

    id = db.Column(db.Integer, primary_key = True)
    shop_name = db.Column(db.String(100), nullable = False)
    created_at = db.Column(db.DateTime, default = datetime.utcnow)
    users = db.relationship("User", backref="shop", lazy = True)
    products = db.relationship("Product", backref="shop", lazy = True)
    customers = db.relationship("Customer", backref = "shop", lazy = True)

class User(UserMixin, db.Model):

    id = db.Column(db.Integer, primary_key = True)
    username = db.Column(db.String(100), nullable = False)
    email = db.Column(db.String(250), nullable = False, unique = True)
    password_hash = db.Column(db.String(250), nullable = False)
    role = db.Column(db.String(100), default="employee", nullable = False)
    shop_id = db.Column(db.Integer, db.ForeignKey("shop.id"), nullable = True)
    is_active = db.Column(db.Boolean, default = True)
    created_at = db.Column(db.DateTime, default = datetime.utcnow)
    voice_profiles = db.relationship("VoiceProfile", backref="user", uselist = True)

class VoiceProfile(db.Model):

    id = db.Column(db.Integer, primary_key = True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable = False)
    embedding_path = db.Column(db.String(256), nullable = False)
    is_verified = db.Column(db.Boolean, default = False)

class Product(db.Model):

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    price = db.Column(db.Numeric(10, 2), nullable=False)
    unit = db.Column(db.String(20), nullable=False)
    cost_price = db.Column(db.Numeric(10, 2), nullable=True)
    stock_quantity = db.Column(db.Numeric(12, 3),nullable=False,default=0)
    low_stock_threshold = db.Column(db.Numeric(12, 3),nullable=True)
    aliases = db.relationship("ProductAlias",backref="product",lazy=True,cascade="all, delete-orphan")
    packs = db.relationship("ProductPack",backref="product",lazy=True,cascade="all, delete-orphan")
    preferred_supplier_id = db.Column(db.Integer, db.ForeignKey("supplier.id"), nullable=True)
    lead_time_days = db.Column(db.Integer, nullable=True, default=2)
    safety_stock = db.Column(db.Numeric(12, 3), nullable=True)
    shop_id = db.Column(db.Integer,db.ForeignKey("shop.id"),nullable=False)
    created_at = db.Column(db.DateTime,default=datetime.utcnow)

class ProductPack(db.Model):

    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer,db.ForeignKey("product.id"),nullable=False)
    pack_name = db.Column(db.String(100), nullable=False)
    quantity = db.Column(db.Numeric(12, 3), nullable=False)
    price = db.Column(db.Numeric(10, 2), nullable=False)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime,default=datetime.utcnow)

class Customer(db.Model):

    id = db.Column(db.Integer, primary_key = True)
    name = db.Column(db.String(100), nullable = False)
    phone = db.Column(db.String(15), nullable = True)
    outstanding_balance = db.Column(db.Numeric(10,2), default = 0)
    shop_id = db.Column(db.Integer, db.ForeignKey("shop.id"), nullable = False)
    created_at = db.Column(db.DateTime, default = datetime.utcnow)


class Sale(db.Model):

    id = db.Column(db.Integer, primary_key=True)

    shop_id = db.Column(db.Integer,db.ForeignKey("shop.id"),nullable=False)
    customer_id = db.Column(db.Integer,db.ForeignKey("customer.id"),nullable=True)
    total_amount = db.Column(db.Numeric(12, 2),nullable=False)
    paid_amount = db.Column(db.Numeric(12, 2),nullable=False,default=0)
    payment_method = db.Column(db.String(20),nullable=False)
    created_at = db.Column(db.DateTime,default=datetime.utcnow)
    items = db.relationship("SaleItem",backref="sale",lazy=True,cascade="all, delete-orphan")

class SaleItem(db.Model):

    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.Integer,db.ForeignKey("sale.id"),nullable=False)
    product_id = db.Column(db.Integer,db.ForeignKey("product.id"),nullable=False)
    product_name = db.Column(db.String(100),nullable=False)
    quantity = db.Column(db.Numeric(12, 3),nullable=False)
    unit = db.Column(db.String(20),nullable=False)
    unit_price = db.Column(db.Numeric(10, 2),nullable=False)
    line_total = db.Column(db.Numeric(12, 2),nullable=False)
    pack_name = db.Column(db.String(100),nullable=True)

class ProductAlias(db.Model):
    id = db.Column(db.Integer, primary_key=True)

    product_id = db.Column(db.Integer,db.ForeignKey("product.id"),nullable=False)
    alias = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime,default=datetime.utcnow)

class ConversationState(db.Model):

    id = db.Column(db.Integer,primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable = False, index = True)
    shop_id = db.Column(db.Integer, db.ForeignKey("shop.id"), nullable = False, index = True)
    state_data = db.Column(db.JSON,nullable=False)
    state = db.Column(db.String(25),nullable=False)
    created_at = db.Column(db.DateTime,default=datetime.utcnow)
    updated_at = db.Column(db.DateTime,onupdate=datetime.utcnow,default=datetime.utcnow,nullable=False)
    expires_at = db.Column(db.DateTime,default=datetime.utcnow,nullable=False)

class CustomerPayment(db.Model):

    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer,db.ForeignKey("customer.id"),nullable=False)
    shop_id = db.Column(db.Integer,db.ForeignKey("shop.id"),nullable=False)
    amount = db.Column(db.Numeric(10, 2),nullable=False)
    payment_method = db.Column(db.String(20),nullable=False)
    created_at = db.Column(db.DateTime,default=datetime.utcnow,nullable=False)


class Expense(db.Model):

    id = db.Column(db.Integer, primary_key=True)
    shop_id = db.Column(db.Integer, db.ForeignKey("shop.id"), nullable=False, index=True)
    category = db.Column(db.String(80), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    description = db.Column(db.String(250), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class Supplier(db.Model):

    id = db.Column(db.Integer, primary_key=True)
    shop_id = db.Column(db.Integer, db.ForeignKey("shop.id"), nullable=False, index=True)
    supplier_name = db.Column(db.String(120), nullable=False)
    contact_person = db.Column(db.String(100), nullable=True)
    phone = db.Column(db.String(25), nullable=True)
    address = db.Column(db.String(250), nullable=True)
    notes = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    products = db.relationship("Product", backref="preferred_supplier", lazy=True)


class PurchaseOrder(db.Model):

    id = db.Column(db.Integer, primary_key=True)
    shop_id = db.Column(db.Integer, db.ForeignKey("shop.id"), nullable=False, index=True)
    supplier_id = db.Column(db.Integer, db.ForeignKey("supplier.id"), nullable=True, index=True)
    order_number = db.Column(db.String(40), nullable=False, index=True)
    status = db.Column(db.String(30), nullable=False, default="Draft")
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    ordered_at = db.Column(db.DateTime, nullable=True)
    notes = db.Column(db.String(500), nullable=True)
    total_amount = db.Column(db.Numeric(12, 2), nullable=False, default=0)

    supplier = db.relationship("Supplier", backref="purchase_orders")
    items = db.relationship("PurchaseOrderItem", backref="purchase_order", lazy=True, cascade="all, delete-orphan")
    receipts = db.relationship("PurchaseReceipt", backref="purchase_order", lazy=True, cascade="all, delete-orphan")


class PurchaseOrderItem(db.Model):

    id = db.Column(db.Integer, primary_key=True)
    purchase_order_id = db.Column(db.Integer, db.ForeignKey("purchase_order.id"), nullable=False, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=False)
    ordered_quantity = db.Column(db.Numeric(12, 3), nullable=False)
    received_quantity = db.Column(db.Numeric(12, 3), nullable=False, default=0)
    purchase_price = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    total_amount = db.Column(db.Numeric(12, 2), nullable=False, default=0)

    product = db.relationship("Product")


class PurchaseReceipt(db.Model):

    id = db.Column(db.Integer, primary_key=True)
    purchase_order_id = db.Column(db.Integer, db.ForeignKey("purchase_order.id"), nullable=False, index=True)
    shop_id = db.Column(db.Integer, db.ForeignKey("shop.id"), nullable=False, index=True)
    received_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    idempotency_key = db.Column(db.String(64), nullable=True, index=True)
    notes = db.Column(db.String(250), nullable=True)
    items_summary = db.Column(db.JSON, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
