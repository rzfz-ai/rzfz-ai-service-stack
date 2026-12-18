# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
"""Where a deployment's footprint comes from (#3930).

`est_source` = "engine projection" when `est_gb` is llama.cpp's own
projection for the deployment's params (`llama-fit-params --fit-print on`,
run by the node right before the engine starts); NULL = an estimate (the
console's or the deploy path's formula). `est_projection` holds the parsed
projection (model / context / compute MiB per device, the image, the params
it was taken for, the worker and the time).

`replaced_est_gb` = the estimate a projection replaced: the floor a params
change keeps when the new params cannot be sized (offline).

NULL on every existing row: their `est_gb` stays the estimate it was.

Revision ID: 0036_deployment_est_projection
Revises: 0035_instance_launch_params
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0036_deployment_est_projection"
down_revision = "0035_instance_launch_params"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("deployments", sa.Column("est_source", sa.Text(), nullable=True))
    op.add_column("deployments", sa.Column("est_projection", postgresql.JSONB(), nullable=True))
    # #3936: the weight's per-layer token table, measured from its header
    op.add_column("deployments", sa.Column("resident_table_gb", sa.Float(), nullable=True))
    op.add_column("deployments", sa.Column("replaced_est_gb", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("deployments", "replaced_est_gb")
    op.drop_column("deployments", "resident_table_gb")
    op.drop_column("deployments", "est_projection")
    op.drop_column("deployments", "est_source")
