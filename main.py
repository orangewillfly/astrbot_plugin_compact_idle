"""手动/闲时上下文压缩插件: /compact 命令 + 空闲超时自动压缩。"""
import asyncio
import json
import time

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star

SUMMARY_PROMPT = (
    "把下面对话历史压缩成一份简洁摘要,保留:关键事实、人物、决定、未完成事项、"
    "用户偏好。不要添加原文没有的信息。用中文输出摘要本身。"
)


class CompactIdlePlugin(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config or {}
        self.keep_rounds = int(self.config.get("keep_rounds", 5))
        self.idle_minutes = int(self.config.get("idle_minutes", 120))
        self.last_active: dict[str, float] = {}
        self._task = None

    async def initialize(self):
        if self.idle_minutes > 0:
            self._task = asyncio.create_task(self._idle_loop())
        logger.info(f"[compact-idle] loaded keep={self.keep_rounds} idle={self.idle_minutes}m")

    async def terminate(self):
        if self._task:
            self._task.cancel()

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def _track(self, event: AstrMessageEvent):
        self.last_active[event.unified_msg_origin] = time.time()

    async def _compress(self, umo: str, keep: int) -> str:
        cm = self.context.conversation_manager
        cid = await cm.get_curr_conversation_id(umo)
        if not cid:
            return "没有当前对话"
        conv = await cm.get_conversation(umo, cid)
        history = json.loads(conv.history) if isinstance(conv.history, str) else (conv.history or [])
        cut = max(0, len(history) - keep * 2)
        if cut < 2:
            return f"历史只有{len(history)}条,不用压缩"
        old, recent = history[:cut], history[cut:]
        provider = None
        try:
            cfg = self.context.get_config(umo)
            pid = cfg["agent"]["config"]["compression"].get("provider_id", "")
            if pid:
                provider = self.context.get_provider_by_id(pid)
        except Exception:
            provider = None
        if provider is None:
            provider = self.context.get_using_provider(umo)
        from astrbot.core.agent.context.compressor import LLMSummaryCompressor
        from astrbot.core.agent.message import Message
        comp_cfg = {}
        try:
            comp_cfg = self.context.get_config(umo)["agent"]["config"]["compression"]
        except Exception:
            pass
        compressor = LLMSummaryCompressor(
            provider=provider,
            keep_recent_ratio=float(comp_cfg.get("keep_recent_ratio", 0.15)),
            instruction_text=comp_cfg.get("instruction") or None,
        )
        msgs = [Message.model_validate(m) for m in history]
        compressed = await compressor(msgs)
        if len(compressed) >= len(msgs):
            return "压缩失败或无需压缩"
        new_history = [m.model_dump(exclude_none=True) for m in compressed]
        cut = len(history) - len(new_history)
        await cm.update_conversation(umo, cid, history=new_history)
        return f"已压缩{cut}条为摘要,保留最近{len(recent)}条"

    @filter.command("compact")
    async def compact(self, event: AstrMessageEvent, keep: int = None):
        result = await self._compress(event.unified_msg_origin, keep or self.keep_rounds)
        yield event.plain_result(result)

    async def _idle_loop(self):
        while True:
            await asyncio.sleep(300)
            now = time.time()
            for umo, ts in list(self.last_active.items()):
                if now - ts >= self.idle_minutes * 60:
                    try:
                        r = await self._compress(umo, self.keep_rounds)
                        logger.info(f"[compact-idle] {umo}: {r}")
                    except Exception as e:
                        logger.warning(f"[compact-idle] {umo} failed: {e}")
                    self.last_active[umo] = now
