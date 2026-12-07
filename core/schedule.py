import asyncio
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from croniter import croniter

from .errors import safe_error_text

WEEKDAY_NUMBERS = {
    "monday": "1",
    "tuesday": "2",
    "wednesday": "3",
    "thursday": "4",
    "friday": "5",
    "saturday": "6",
    "sunday": "0",
}


def build_schedule_expression(
    *,
    enabled: bool,
    repeat: str,
    hour: int,
    minute: int,
) -> str:
    """把单一日期选项转换成 croniter 使用的五段表达式。"""
    if not enabled:
        return ""
    if repeat == "weekdays":
        day_of_week = "1-5"
    else:
        day_of_week = WEEKDAY_NUMBERS.get(repeat, "*")
    return f"{minute} {hour} * * {day_of_week}"


def apply_schedule_offset(
    due: datetime,
    *,
    before_seconds: int = 0,
    after_seconds: int = 0,
    randint=random.randint,
) -> datetime:
    """在计划时间的提前/延后范围内随机偏移一次。"""
    before = max(0, int(before_seconds or 0))
    after = max(0, int(after_seconds or 0))
    offset = randint(-before, after) if before or after else 0
    return due + timedelta(seconds=offset)


class ScheduleRunner:
    def __init__(self, logger):
        self.tasks = []
        self.logger = logger

    def start(
        self,
        expression,
        timezone,
        callback,
        name,
        *,
        offset_before: int = 0,
        offset_after: int = 0,
    ):
        expression = str(expression or "").strip()
        if not expression:
            return
        try:
            zone = ZoneInfo(timezone)
            if len(expression.split()) != 5 or not croniter.is_valid(expression):
                raise ValueError("定时表达式无效")
            next_due = croniter(expression, datetime.now(zone)).get_next(datetime)
        except (ValueError, KeyError) as exc:
            self.logger.error("未启动%s：%s", name, exc)
            return

        async def run():
            nonlocal next_due
            while True:
                target = apply_schedule_offset(
                    next_due,
                    before_seconds=offset_before,
                    after_seconds=offset_after,
                )
                now = datetime.now(zone)
                await asyncio.sleep(max(0, target.timestamp() - now.timestamp()))
                try:
                    await callback()
                except Exception as exc:  # noqa: BLE001 - task boundary
                    self.logger.warning("%s失败：%s", name, safe_error_text(exc))

                # 以本次计划时间或实际结束时间中较晚者为基准，避免提前执行后
                # 在同一个计划点再触发一次；耗时过长时则跳过已经错过的周期。
                after_run = datetime.now(zone)
                anchor = max(after_run, next_due)
                next_due = croniter(expression, anchor).get_next(datetime)

        self.tasks.append(asyncio.create_task(run(), name=name))

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()