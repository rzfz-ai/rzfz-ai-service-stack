# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
"""The params an engine instance was launched with (`deployment_instances.launch_params`, #3644).

A PATCH of a deployment's params changes desired state only; the running engine
keeps its launch-time flags until apply-params relaunches it. The manager now
records, per instance, the params it enqueued the load with, so the console can
show "params changed — not applied" while the two differ.

NULL = no record (every existing row): the console shows "unknown", never
"applied".

Revision ID: 0035_instance_launch_params
Revises: 0034_deployment_runner_channel
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "0035_instance_launch_params"
down_revision = "0034_deployment_runner_channel"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("deployment_instances", sa.Column("launch_params", pg.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("deployment_instances", "launch_params")
