"""Add suppliers, purchase orders, receiving receipts, and product reorder fields

Revision ID: f4a91d2c8e11
Revises: ec20c43c4f3b
Create Date: 2026-11-27 22:15:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'f4a91d2c8e11'
down_revision = 'ec20c43c4f3b'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'supplier',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('shop_id', sa.Integer(), nullable=False),
        sa.Column('supplier_name', sa.String(length=120), nullable=False),
        sa.Column('contact_person', sa.String(length=100), nullable=True),
        sa.Column('phone', sa.String(length=25), nullable=True),
        sa.Column('address', sa.String(length=250), nullable=True),
        sa.Column('notes', sa.String(length=500), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['shop_id'], ['shop.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_supplier_shop_id'), 'supplier', ['shop_id'], unique=False)

    with op.batch_alter_table('product', schema=None) as batch_op:
        batch_op.add_column(sa.Column('preferred_supplier_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('lead_time_days', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('safety_stock', sa.Numeric(precision=12, scale=3), nullable=True))
        batch_op.create_foreign_key('fk_product_preferred_supplier', 'supplier', ['preferred_supplier_id'], ['id'])

    op.create_table(
        'purchase_order',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('shop_id', sa.Integer(), nullable=False),
        sa.Column('supplier_id', sa.Integer(), nullable=True),
        sa.Column('order_number', sa.String(length=40), nullable=False),
        sa.Column('status', sa.String(length=30), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('ordered_at', sa.DateTime(), nullable=True),
        sa.Column('notes', sa.String(length=500), nullable=True),
        sa.Column('total_amount', sa.Numeric(precision=12, scale=2), nullable=False),
        sa.ForeignKeyConstraint(['shop_id'], ['shop.id']),
        sa.ForeignKeyConstraint(['supplier_id'], ['supplier.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_purchase_order_order_number'), 'purchase_order', ['order_number'], unique=False)
    op.create_index(op.f('ix_purchase_order_shop_id'), 'purchase_order', ['shop_id'], unique=False)
    op.create_index(op.f('ix_purchase_order_supplier_id'), 'purchase_order', ['supplier_id'], unique=False)

    op.create_table(
        'purchase_order_item',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('purchase_order_id', sa.Integer(), nullable=False),
        sa.Column('product_id', sa.Integer(), nullable=False),
        sa.Column('ordered_quantity', sa.Numeric(precision=12, scale=3), nullable=False),
        sa.Column('received_quantity', sa.Numeric(precision=12, scale=3), nullable=False),
        sa.Column('purchase_price', sa.Numeric(precision=10, scale=2), nullable=False),
        sa.Column('total_amount', sa.Numeric(precision=12, scale=2), nullable=False),
        sa.ForeignKeyConstraint(['product_id'], ['product.id']),
        sa.ForeignKeyConstraint(['purchase_order_id'], ['purchase_order.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_purchase_order_item_purchase_order_id'), 'purchase_order_item', ['purchase_order_id'], unique=False)

    op.create_table(
        'purchase_receipt',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('purchase_order_id', sa.Integer(), nullable=False),
        sa.Column('shop_id', sa.Integer(), nullable=False),
        sa.Column('received_by_user_id', sa.Integer(), nullable=True),
        sa.Column('idempotency_key', sa.String(length=64), nullable=True),
        sa.Column('notes', sa.String(length=250), nullable=True),
        sa.Column('items_summary', sa.JSON(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['purchase_order_id'], ['purchase_order.id']),
        sa.ForeignKeyConstraint(['received_by_user_id'], ['user.id']),
        sa.ForeignKeyConstraint(['shop_id'], ['shop.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_purchase_receipt_idempotency_key'), 'purchase_receipt', ['idempotency_key'], unique=False)
    op.create_index(op.f('ix_purchase_receipt_purchase_order_id'), 'purchase_receipt', ['purchase_order_id'], unique=False)
    op.create_index(op.f('ix_purchase_receipt_shop_id'), 'purchase_receipt', ['shop_id'], unique=False)


def downgrade():
    op.drop_table('purchase_receipt')
    op.drop_table('purchase_order_item')
    op.drop_table('purchase_order')
    with op.batch_alter_table('product', schema=None) as batch_op:
        batch_op.drop_constraint('fk_product_preferred_supplier', type_='foreignkey')
        batch_op.drop_column('safety_stock')
        batch_op.drop_column('lead_time_days')
        batch_op.drop_column('preferred_supplier_id')
    op.drop_table('supplier')
