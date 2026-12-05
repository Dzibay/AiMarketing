"""Сводка длинного чата: начало разговора, сжатое в текст

ai_chats.summary — сводка сообщений до summary_upto включительно (id ai_messages); summary_at — когда сделана.
Сами сообщения остаются в ai_messages: ИИ находит их дословно инструментом search_chat_history.

Revision ID: 0074_ai_chat_summary
Revises: 0073_ai_context
Create Date: 2026-12-05
"""

from alembic import op

revision = "0074_ai_chat_summary"
down_revision = "0073_ai_context"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE ai_chats ADD COLUMN IF NOT EXISTS summary TEXT")
    op.execute("ALTER TABLE ai_chats ADD COLUMN IF NOT EXISTS summary_upto BIGINT")
    op.execute("ALTER TABLE ai_chats ADD COLUMN IF NOT EXISTS summary_at TIMESTAMPTZ")


def downgrade() -> None:
    op.execute("ALTER TABLE ai_chats DROP COLUMN IF EXISTS summary_at")
    op.execute("ALTER TABLE ai_chats DROP COLUMN IF EXISTS summary_upto")
    op.execute("ALTER TABLE ai_chats DROP COLUMN IF EXISTS summary")
