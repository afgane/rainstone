"""Attached GPUs in prices and resource lifetimes.

Revision ID: 0002
Revises: 0001

A price now describes a machine configuration: its machine type plus the GPUs
attached to it, such as an N1 machine with T4s. Prices without attached GPUs
keep ''/0. A lifetime records the GPUs observed on its VM, and NULL when they
were not observed.

The price constraint is reordered so the configuration leads: costing looks
prices up by configuration, never by catalog, and the constraint's index is the
table's only one.
"""

import sqlalchemy as sa

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

OLD_CONSTRAINT = "price_version_catalog_id_machine_type_region_purchase_model_key"
NEW_CONSTRAINT = "uq_price_version_configuration"


def upgrade() -> None:
    op.add_column(
        "price_version",
        sa.Column("accelerator_type", sa.String(length=100), nullable=False, server_default=""),
    )
    op.add_column(
        "price_version",
        sa.Column("accelerator_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.drop_constraint(OLD_CONSTRAINT, "price_version", type_="unique")
    op.create_unique_constraint(
        NEW_CONSTRAINT,
        "price_version",
        ["machine_type", "region", "purchase_model", "accelerator_type", "accelerator_count", "catalog_id"],
    )
    op.add_column("resource_lifetime", sa.Column("accelerator_type", sa.String(length=100), nullable=True))
    op.add_column("resource_lifetime", sa.Column("accelerator_count", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("resource_lifetime", "accelerator_count")
    op.drop_column("resource_lifetime", "accelerator_type")
    op.drop_constraint(NEW_CONSTRAINT, "price_version", type_="unique")
    # The old schema cannot tell an N1 price with T4s from one without, and
    # releases before this revision never priced N1. All N1 prices go, so an
    # older release leaves those VMs unpriced rather than pricing a T4 VM as a
    # bare N1 one.
    removed = "accelerator_count <> 0 OR accelerator_type <> '' OR machine_type LIKE 'n1-%'"
    op.execute(
        "UPDATE cost_line SET price_version_id = NULL WHERE price_version_id IN "
        f"(SELECT id FROM price_version WHERE {removed})"
    )
    op.execute(f"DELETE FROM price_version WHERE {removed}")
    op.create_unique_constraint(
        OLD_CONSTRAINT, "price_version", ["catalog_id", "machine_type", "region", "purchase_model"]
    )
    op.drop_column("price_version", "accelerator_count")
    op.drop_column("price_version", "accelerator_type")
