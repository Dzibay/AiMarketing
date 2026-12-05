"""«Новый чат с итогами»: ссылка на прошлый чат

ai_chats.parent_chat_id — чат, итоги которого перенесены сводкой (summary при summary_upto = 0).
Поиск по переписке (search_chat_history) заходит и в прошлые чаты цепочки.

Revision ID: 0075_ai_chat_parent
Revises: 0074_ai_chat_summary
Create Date: 2026-12-05
"""

from alembic import op

revision = "0075_ai_chat_parent"
down_revision = "0074_ai_chat_summary"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE ai_chats ADD COLUMN IF NOT EXISTS parent_chat_id BIGINT REFERENCES ai_chats(id) ON DELETE SET NULL"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE ai_chats DROP COLUMN IF EXISTS parent_chat_id")
