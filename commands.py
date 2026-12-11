from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from astrbot.api.event import AstrMessageEvent

if TYPE_CHECKING:
    from .source_probe import SourceProbeService


_DIGEST_RUN_USAGE = "用法：/rss digest run <digest_id>"
_RESET_SCOPE = "清空本插件所有任务和所有会话共用的推送去重记录，后续可能重复推送。"
_CHAT_DIAGNOSTICS = {"list", "status", "probe", "test", "test_translate"}
_DIAGNOSTIC_UNAVAILABLE = "暂时无法完成此请求，请稍后重试。"


class RSSCommands:
    """命令入口。"""

    scheduler = None

    def __init__(
        self,
        source_probe_service: SourceProbeService | None = None,
    ) -> None:
        self.source_probe_service = source_probe_service
        self._rss_probe_lock = asyncio.Lock()

    async def rss_router(self, event: AstrMessageEvent):
        """兜底消息路由：在未命中 wake/at 指令条件时，仍可处理 /rss 子命令。"""
        message_text = self._get_message_text(event)
        tokens = message_text.strip().split()
        if not tokens:
            return

        head = tokens[0].lstrip("/").lower()
        if head != "rss":
            return

        sub = tokens[1].lower() if len(tokens) >= 2 else ""
        if sub == "digest" and len(tokens) >= 3 and tokens[2].lower() == "run":
            sub = "digest run"

        route_map = {
            "help": self.rss_help,
            "list": self.rss_list,
            "status": self.rss_status,
            "run": self.rss_run,
            "pause": self.rss_pause,
            "resume": self.rss_resume,
            "reset": self.rss_reset,
            "probe": self.rss_probe,
            "test": self.rss_test,
            "test_translate": self.rss_test,
            "digest run": self.rss_digest_run,
        }

        handler = route_map.get(sub)
        if handler is None:
            yield event.plain_result(
                _DIGEST_RUN_USAGE if sub == "digest" else self._help_text()
            )
            return

        if sub != "help" and not self._is_rss_admin(event):
            yield event.plain_result(
                _DIAGNOSTIC_UNAVAILABLE if sub in _CHAT_DIAGNOSTICS
                else "权限不足：仅 AstrBot 管理员可以执行此命令。"
            )
            return

        try:
            async for result in handler(event):
                yield result
        except Exception:
            if sub not in _CHAT_DIAGNOSTICS:
                raise
            yield event.plain_result(_DIAGNOSTIC_UNAVAILABLE)

    @staticmethod
    def _is_rss_admin(event: AstrMessageEvent) -> bool:
        try:
            return event.is_admin() is True
        except Exception:
            return False

    async def rss_help(self, event: AstrMessageEvent):
        yield event.plain_result(self._help_text())

    async def rss_probe(self, event: AstrMessageEvent):
        feed_id = self._extract_param(event)
        if not feed_id:
            yield event.plain_result("用法：/rss probe <feed_id>")
            return

        feed = next(
            (
                feed
                for feed in self.scheduler.config.feeds
                if str(feed.id) == feed_id
            ),
            None,
        )
        if feed is None or self.source_probe_service is None:
            yield event.plain_result(_DIAGNOSTIC_UNAVAILABLE)
            return

        try:
            async with self._rss_probe_lock:
                probe_task = asyncio.create_task(
                    self.source_probe_service.probe(feed)
                )
                try:
                    report = await asyncio.shield(probe_task)
                except asyncio.CancelledError:
                    while not probe_task.done():
                        try:
                            await asyncio.shield(probe_task)
                        except asyncio.CancelledError:
                            continue
                        except Exception:
                            break
                    if probe_task.done():
                        try:
                            probe_task.result()
                        except (Exception, asyncio.CancelledError):
                            pass
                    raise
            attempts = report.as_dict().get("attempts", [])
            available = isinstance(attempts, list) and any(
                isinstance(attempt, dict) and attempt.get("ok") is True and attempt.get("is_feed") is True
                for attempt in attempts
            )
        except Exception:
            available = False
        yield event.plain_result("来源可读取。" if available else _DIAGNOSTIC_UNAVAILABLE)

    async def rss_list(self, event: AstrMessageEvent):
        scheduler = self.scheduler
        config = scheduler.config
        last_results = scheduler.last_results
        paused_jobs = scheduler.paused_jobs

        lines = [
            "RSS 概览：",
            f"- feeds={len(config.feeds)} jobs={len(config.jobs)} targets={len(config.targets)}",
            f"- 日报任务：{len(config.daily_digests)}",
            f"- 运行状态：{'运行中' if scheduler.running else '未运行'}",
            f"- 暂停任务：{', '.join(sorted(paused_jobs)) if paused_jobs else '无'}",
            "",
            "任务列表：",
        ]

        for job in config.jobs:
            result = last_results.get(job.id)
            recent_check = self._format_execution_time(result)
            recent_error = self._format_last_error(result)
            job_status = "已暂停" if job.id in paused_jobs else ("启用" if job.enabled else "禁用")
            semantic_status = "开" if getattr(job, "semantic_dedup_enabled", False) else "关"
            lines.append(
                f"- {job.id} [{job_status}] feeds={len(job.feed_ids)} targets={len(job.target_ids)} "
                f"语义判重={semantic_status} 最近检查={recent_check} 最近错误={recent_error}"
            )

        if config.daily_digests:
            lines.extend(["", "日报任务列表："])
            for digest in config.daily_digests:
                status = await scheduler.storage.get_daily_digest_status(digest.id)
                digest_status = "启用" if digest.enabled else "禁用"
                recent_sent = self._format_unix_time(status.get("last_sent_at"))
                recent_error = self._error_status(status.get("last_error"))
                lines.append(
                    f"- {digest.id} [{digest_status}] feeds={len(digest.feed_ids)} targets={len(digest.target_ids)} "
                    f"send={digest.send_time} 最近发送={recent_sent} 最近错误={recent_error}"
                )

        yield event.plain_result("\n".join(lines))

    async def rss_run(self, event: AstrMessageEvent):
        job_id = self._extract_param(event)
        ok = await self.scheduler.run_job_once(job_id=job_id or None)
        if not ok:
            target = job_id or "全部任务"
            yield event.plain_result(f"手动触发失败：未找到或不可执行任务（{target}）")
            return

        if job_id:
            result = self.scheduler.last_results.get(job_id)
            yield event.plain_result(
                f"已触发任务 {job_id}。最近检查={self._format_execution_time(result)} "
                f"最近错误={self._format_last_error(result)}"
            )
            return

        yield event.plain_result("已触发全部启用且未暂停任务。")

    async def rss_test(self, event: AstrMessageEvent):
        sample_text = self._extract_tail_text(event)
        try:
            report = await self.scheduler.test_translation(sample_text=sample_text)
            success = not report.get("error") and any(
                isinstance(result, dict) and result.get("ok") is True
                for result in (report.get("llm"), report.get("google"), report.get("github"))
            )
        except Exception:
            success = False
        yield event.plain_result("翻译测试完成。" if success else _DIAGNOSTIC_UNAVAILABLE)

    async def rss_reset(self, event: AstrMessageEvent):
        """经显式确认后，清空插件全局推送去重记录。"""
        tokens = self._get_message_text(event).split()
        if tokens[2:] != ["confirm"]:
            yield event.plain_result(f"用法：/rss reset confirm\n{_RESET_SCOPE}")
            return

        deleted = await self.scheduler.storage.clear_seen()
        yield event.plain_result(f"已清空本插件全局推送去重记录：{deleted} 条。")

    async def rss_digest_run(self, event: AstrMessageEvent):
        digest_id = self._extract_param_at(event, index=3)
        if not digest_id:
            yield event.plain_result(_DIGEST_RUN_USAGE)
            return

        ok = await self.scheduler.run_daily_digest_once(digest_id)
        if not ok:
            yield event.plain_result(f"日报触发失败：未找到或未启用任务（{digest_id}）")
            return

        result = self.scheduler.digest_results.get(digest_id)
        yield event.plain_result(
            f"已触发日报 {digest_id}。最近执行={self._format_execution_time(result)} 最近错误={self._format_last_error(result)}"
        )

    async def rss_status(self, event: AstrMessageEvent):
        scheduler = self.scheduler
        config = scheduler.config
        last_results = scheduler.last_results

        results = sorted(last_results.items(), key=lambda pair: pair[1].started_at, reverse=True)
        checks = [result.started_at for _, result in results]
        deliveries = [r.last_delivery_at for _, r in results if getattr(r, "last_delivery_at", None)]
        read_times = []
        for feed in config.feeds:
            state = await scheduler.storage.get_feed_state(feed.id)
            if state.get("last_success_time"):
                read_times.append(int(state["last_success_time"]))
        failed = any(r.error_summary for _, r in results)
        lines = [
            "RSS 状态：",
            f"- 调度器：{'运行中' if scheduler.running else '未运行'}",
            f"- feeds={len(config.feeds)} jobs={len(config.jobs)} targets={len(config.targets)}",
            f"- 日报任务={len(config.daily_digests)}",
            f"- 最近轮询：{max(checks):%Y-%m-%d %H:%M:%S}" if checks else "- 最近轮询：暂无",
            f"- 最近成功读取：{self._format_unix_time(max(read_times, default=0))}",
            f"- 最近确认投递：{max(deliveries):%Y-%m-%d %H:%M:%S}" if deliveries else "- 最近确认投递：暂无",
            f"- 最近运行错误：{self._error_status(failed)}",
        ]
        for job_id, result in results:
            failed_count = len(getattr(result, "failed_feed_ids", ()))
            pending = getattr(result, "pending_target_count", 0)
            lines.append(f"- {job_id}：本轮读取失败来源数={failed_count}；待补发条目与目标组合={pending}")
        if config.daily_digests:
            latest_digest_sent = "暂无"
            digest_sent_times = []
            digest_failed = False
            for digest in config.daily_digests:
                status = await scheduler.storage.get_daily_digest_status(digest.id)
                if status.get("last_sent_at"):
                    digest_sent_times.append(int(status["last_sent_at"]))
                if status.get("last_error"):
                    digest_failed = True
            if digest_sent_times:
                latest_digest_sent = self._format_unix_time(max(digest_sent_times))
            lines.append(f"- 日报最近发送：{latest_digest_sent}")
            lines.append(f"- 日报最近错误：{self._error_status(digest_failed)}")
        yield event.plain_result("\n".join(lines))

    async def rss_pause(self, event: AstrMessageEvent):
        job_id = self._extract_param(event)
        if not job_id:
            yield event.plain_result("用法：/rss pause <job_id>")
            return

        ok = await self.scheduler.pause_job(job_id)
        if not ok:
            yield event.plain_result(f"暂停失败：任务不存在或未启用（{job_id}）")
            return

        result = self.scheduler.last_results.get(job_id)
        yield event.plain_result(
            f"任务已暂停：{job_id}。最近检查={self._format_execution_time(result)} 最近错误={self._format_last_error(result)}"
        )

    async def rss_resume(self, event: AstrMessageEvent):
        job_id = self._extract_param(event)
        if not job_id:
            yield event.plain_result("用法：/rss resume <job_id>")
            return

        ok = self.scheduler.resume_job(job_id)
        if not ok:
            yield event.plain_result(f"恢复失败：任务不存在或未启用（{job_id}）")
            return

        result = self.scheduler.last_results.get(job_id)
        yield event.plain_result(
            f"任务已恢复：{job_id}。最近检查={self._format_execution_time(result)} 最近错误={self._format_last_error(result)}"
        )

    @staticmethod
    def _extract_param(event: AstrMessageEvent) -> str:
        message_text = RSSCommands._get_message_text(event)
        tokens = message_text.strip().split()
        return tokens[2].strip() if len(tokens) >= 3 else ""

    @staticmethod
    def _extract_param_at(event: AstrMessageEvent, index: int) -> str:
        message_text = RSSCommands._get_message_text(event)
        tokens = message_text.strip().split()
        return tokens[index].strip() if len(tokens) > index else ""

    @staticmethod
    def _extract_tail_text(event: AstrMessageEvent) -> str:
        message_text = RSSCommands._get_message_text(event)
        parts = message_text.strip().split(maxsplit=2)
        return parts[2].strip() if len(parts) >= 3 else ""

    @staticmethod
    def _get_message_text(event: AstrMessageEvent) -> str:
        if hasattr(event, "message_str"):
            return str(getattr(event, "message_str") or "")
        if hasattr(event, "get_message_str"):
            getter = getattr(event, "get_message_str")
            return str(getter() if callable(getter) else getter or "")
        return ""

    @staticmethod
    def _help_text() -> str:
        return (
            "公开帮助：/rss 或 /rss help\n"
            "管理命令（仅 AstrBot 管理员）：\n"
            "/rss list、/rss status：查看跨会话的任务列表和运行状态。\n"
            "/rss run [job_id]、/rss pause <job_id>、/rss resume <job_id>\n"
            "/rss digest run <digest_id>\n"
            "/rss probe <feed_id>：仅检查连接，不保存设置。\n"
            "/rss test [sample text]（别名：/rss test_translate）\n"
            f"/rss reset confirm：{_RESET_SCOPE}"
        )

    @staticmethod
    def _format_execution_time(result) -> str:
        if result is None:
            return "暂无"
        return result.started_at.strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _error_status(failed) -> str:
        return "操作未完成" if failed else "无"

    @classmethod
    def _format_last_error(cls, result) -> str:
        return cls._error_status(getattr(result, "error_summary", None))

    @staticmethod
    def _format_unix_time(raw_value) -> str:
        try:
            timestamp_value = int(raw_value or 0)
        except (TypeError, ValueError):
            return "暂无"
        if timestamp_value <= 0:
            return "暂无"
        from datetime import datetime

        return datetime.fromtimestamp(timestamp_value).strftime("%Y-%m-%d %H:%M:%S")
