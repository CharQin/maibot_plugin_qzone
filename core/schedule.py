import asyncio
import json
import random
from datetime import datetime, timedelta
from pathlib import Path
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
    def __init__(self, logger, state_path: Path | None = None):
        self.tasks: list[asyncio.Task] = []
        self.logger = logger
        self.state_path = Path(state_path) if state_path else None
        self._last_due: dict[str, str] = self._load_state()
        self.next_runs: dict[str, str] = {}

    def _load_state(self) -> dict[str, str]:
        if not self.state_path or not self.state_path.is_file():
            return {}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf8"))
            if isinstance(raw, dict):
                return {str(k): str(v) for k, v in raw.items()}
        except (OSError, ValueError, TypeError):
            pass
        return {}

    def _save_state_sync(self) -> None:
        if not self.state_path:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.state_path.with_suffix(".tmp")
            temp.write_text(
                json.dumps(self._last_due, ensure_ascii=False, indent=2),
                encoding="utf8",
            )
            temp.replace(self.state_path)
        except OSError:
            pass

    async def _record_due(self, name: str, due: datetime) -> None:
        self._last_due[name] = due.isoformat()
        if self.state_path:
            await asyncio.to_thread(self._save_state_sync)

    def get_summary(self) -> str:
        if not self.next_runs:
            return "未启用定时任务"
        return "；".join(f"{name}：{when}" for name, when in self.next_runs.items())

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
            now = datetime.now(zone)
            next_due = croniter(expression, now).get_next(datetime)
            # 若同一计划点已在提前偏移窗口内执行过，重载后跳过该周期，避免重复触发。
            if self._last_due.get(name) == next_due.isoformat():
                next_due = croniter(expression, next_due).get_next(datetime)
        except (ValueError, KeyError) as exc:
            self.logger.error("未启动%s：%s", name, exc)
            return

        async def run():
            nonlocal next_due
            first_cycle = True
            while True:
                now = datetime.now(zone)
                target = apply_schedule_offset(
                    next_due,
                    before_seconds=offset_before,
                    after_seconds=offset_after,
                )
                # 刚启动或重载时若随机提前落到过去，避免瞬间意外触发，改为落在 [now+10s, due+after] 之间。
                if first_cycle and target <= now:
                    upper = max(
                        now + timedelta(seconds=10),
                        next_due + timedelta(seconds=max(0, int(offset_after or 0))),
                    )
                    span = max(0, int((upper - now).total_seconds()))
                    delay = random.randint(min(10, span), span) if span > 0 else 10
                    target = now + timedelta(seconds=delay)
                first_cycle = False
                self.next_runs[name] = target.strftime("%m-%d %H:%M")

                await asyncio.sleep(max(0.0, target.timestamp() - now.timestamp()))
                await self._record_due(name, next_due)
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

    def start_interval(self, interval_minutes: int, timezone: str, callback, name: str):
        minutes = max(1, int(interval_minutes or 0))
        try:
            zone = ZoneInfo(timezone)
        except (ValueError, KeyError):
            zone = ZoneInfo("Asia/Shanghai")

        async def run():
            while True:
                now = datetime.now(zone)
                target = now + timedelta(minutes=minutes)
                self.next_runs[name] = target.strftime("%m-%d %H:%M")
                await asyncio.sleep(minutes * 60)
                try:
                    await callback()
                except Exception as exc:  # noqa: BLE001 - task boundary
                    self.logger.warning("%s失败：%s", name, safe_error_text(exc))

        self.tasks.append(asyncio.create_task(run(), name=name))

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        self.next_runs.clear()
