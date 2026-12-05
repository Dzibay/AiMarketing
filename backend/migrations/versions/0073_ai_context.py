"""Заполненность контекста ИИ: окно модели у класса и последний замер у чата

ai_model_classes.context_window — окно контекста модели класса в токенах; NULL — по названию модели
(ai.context_window). ai_chats.context — замер последнего вызова модели в чате: {tokens, window, parts, at},
из него индикатор «Память разговора» в строке ввода.

Revision ID: 0073_ai_context
Revises: 0072_telegram_decisions
Create Date: 2026-12-05
"""

from alembic import op

revision = "0073_ai_context"
down_revision = "0072_telegram_decisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE ai_model_classes ADD COLUMN IF NOT EXISTS context_window INTEGER")
    op.execute("ALTER TABLE ai_chats ADD COLUMN IF NOT EXISTS context JSONB")


def downgrade() -> None:
    op.execute("ALTER TABLE ai_chats DROP COLUMN IF EXISTS context")
    op.execute("ALTER TABLE ai_model_classes DROP COLUMN IF EXISTS context_window")
