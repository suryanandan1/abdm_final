"""ABHA profile requests: fetch a patient's basic details from ABDM after the patient approves in the ABHA app."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0010'
down_revision: Union[str, Sequence[str], None] = '0009'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'abha_profile_requests',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('hospital_id', sa.Integer(), sa.ForeignKey('hospitals.id'), nullable=False),
        sa.Column('requested_by_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('abha_address', sa.String(100), nullable=False),
        sa.Column('method', sa.String(10), nullable=False),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('profile', sa.JSON(), nullable=True),
        sa.Column('message', sa.String(300), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.Column('decided_at', sa.DateTime(), nullable=True),
        sa.Column('used_by_patient_id', sa.Integer(), sa.ForeignKey('patients.id'), nullable=True),
    )
    op.create_index('ix_abha_profile_requests_hospital_id', 'abha_profile_requests', ['hospital_id'])
    op.create_index('ix_abha_profile_requests_abha_address', 'abha_profile_requests', ['abha_address'])


def downgrade() -> None:
    op.drop_index('ix_abha_profile_requests_abha_address', 'abha_profile_requests')
    op.drop_index('ix_abha_profile_requests_hospital_id', 'abha_profile_requests')
    op.drop_table('abha_profile_requests')
