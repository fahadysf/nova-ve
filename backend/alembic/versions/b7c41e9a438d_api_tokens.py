"""Personal access tokens (#438)

Revision ID: b7c41e9a438d
Revises: a436e4f1b7c2
Create Date: 2026-11-29 20:00:00.000000

One row per token an account created for a non-browser client. Only a
SHA-256 digest of the secret is stored; ``prefix`` is the public leading
part shown in listings. The row carries the owner, the granted scopes, an
optional folder/lab restriction, and the lifecycle timestamps (epoch
seconds, as in ``users``).

The rows cascade from ``users``: an account's tokens die with it at the
database, whatever path the deletion takes.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b7c41e9a438d'
down_revision: Union[str, None] = 'a436e4f1b7c2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'api_tokens',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column(
            'user_username', sa.String(length=64),
            sa.ForeignKey('users.username', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('name', sa.String(length=64), nullable=False),
        sa.Column('prefix', sa.String(length=32), nullable=False),
        sa.Column('token_digest', sa.String(length=64), nullable=False),
        sa.Column('scopes', sa.JSON(), nullable=False),
        sa.Column('lab_prefix', sa.String(length=255), nullable=True),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('expires_at', sa.BigInteger(), nullable=True),
        sa.Column('last_used_at', sa.BigInteger(), nullable=True),
        sa.Column('revoked_at', sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    # Every authentication looks a token up by digest: unique, and indexed.
    op.create_index(op.f('ix_api_tokens_token_digest'), 'api_tokens', ['token_digest'], unique=True)
    # Listings and the active-token count are per account.
    op.create_index(op.f('ix_api_tokens_user_username'), 'api_tokens', ['user_username'])


def downgrade() -> None:
    op.drop_index(op.f('ix_api_tokens_user_username'), table_name='api_tokens')
    op.drop_index(op.f('ix_api_tokens_token_digest'), table_name='api_tokens')
    op.drop_table('api_tokens')
