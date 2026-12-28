from aiogram import F, Router
from aiogram.filters import Filter
from aiogram.types import Message

from .. import settings
from . import (achievements, admin_reports, antispam, guard, captcha, chats, content, discussion, helpers, minigames, moderation,
               panel, reposts, sky)


class FullGroup(Filter):
    async def __call__(self, message: Message):
        return settings.chat_profile(await settings.get(message.chat.id)) == "group"


def build():
    """Порядок важен: служебные события → капча → мини-игры и панель в ЛС → всё, что в группах."""
    group = Router(name="group")
    group.message.filter(F.chat.type.in_({"group", "supergroup"}))
    group.message.outer_middleware(discussion.CommentsOnly())
    group.message.outer_middleware(antispam.Antispam())
    group.edited_message.outer_middleware(antispam.Antispam(edited=True))
    extra = Router(name="group_features")
    extra.message.filter(FullGroup())
    extra.edited_message.filter(FullGroup())
    extra.include_routers(sky.router, helpers.router, achievements.router, minigames.chat_router, content.router)
    group.include_routers(admin_reports.router, moderation.router, extra)
    return [chats.router, reposts.router, captcha.router, minigames.router, panel.router, guard.router, discussion.router,
            group]
