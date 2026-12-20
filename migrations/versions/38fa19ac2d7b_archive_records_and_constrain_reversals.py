"""archive properties, rooms, and users; constrain payment reversals

Revision ID: 38fa19ac2d7b
Revises: aac34080245b
Create Date: 2026-12-20
"""
from alembic import op
import sqlalchemy as sa


revision = '38fa19ac2d7b'
down_revision = 'aac34080245b'
branch_labels = None
depends_on = None


def _column_exists(inspector, table_name, column_name):
    return table_name in inspector.get_table_names() and any(
        column['name'] == column_name
        for column in inspector.get_columns(table_name)
    )


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table_name in ('user', 'property', 'room'):
        if not _column_exists(inspector, table_name, 'archived_at'):
            with op.batch_alter_table(table_name) as batch_op:
                batch_op.add_column(sa.Column('archived_at', sa.DateTime(), nullable=True))
            inspector = sa.inspect(bind)

    if 'payment_reversal' not in inspector.get_table_names():
        return
    unique_constraints = inspector.get_unique_constraints('payment_reversal')
    if any(item.get('column_names') == ['payment_id'] for item in unique_constraints):
        return

    duplicate_payment_id = bind.execute(sa.text(
        'SELECT payment_id FROM payment_reversal '
        'GROUP BY payment_id HAVING COUNT(*) > 1 LIMIT 1'
    )).scalar()
    if duplicate_payment_id is not None:
        raise RuntimeError(
            'Cannot enforce one reversal per payment: '
            f'payment {duplicate_payment_id} has multiple reversal records.'
        )

    with op.batch_alter_table('payment_reversal') as batch_op:
        batch_op.create_unique_constraint(
            'uq_payment_reversal_payment_id',
            ['payment_id'],
        )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if 'payment_reversal' in inspector.get_table_names():
        unique_constraints = inspector.get_unique_constraints('payment_reversal')
        if any(
            item.get('name') == 'uq_payment_reversal_payment_id'
            for item in unique_constraints
        ):
            with op.batch_alter_table('payment_reversal') as batch_op:
                batch_op.drop_constraint(
                    'uq_payment_reversal_payment_id',
                    type_='unique',
                )
    inspector = sa.inspect(bind)
    for table_name in ('room', 'property', 'user'):
        if _column_exists(inspector, table_name, 'archived_at'):
            with op.batch_alter_table(table_name) as batch_op:
                batch_op.drop_column('archived_at')
            inspector = sa.inspect(bind)
