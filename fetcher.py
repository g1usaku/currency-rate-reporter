"""
fetcher.py — получение ФАКТИЧЕСКИХ данных о курсах.

Модуль отвечает только за факты:
  * запрос к публичному API и проверку ответа (статус, структура, свежесть);
  * чтение/сохранение истории курсов в JSON;
  * расчёт абсолютного и процентного изменения относительно прошлого снимка;
  * пересчёт условной суммы в целевые валюты.

Никакой аналитики (сценариев, рисков) здесь нет — это задача analyzer.py.
Если данные получить не удалось, модуль честно возвращает статус ошибки
и НЕ подставляет выдуманные или «примерные» курсы.
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import requests

from config import Settings

logger = logging.getLogger(__name__)

# Статусы качества данных
DATA_OK = "OK"
DATA_STALE = "STALE"      # данные получены, но устарели
DATA_ERROR = "ERROR"      # данных нет (сеть, таймаут, некорректный ответ)

DATA_STATUS_RU = {
    DATA_OK: "Актуальные",
    DATA_STALE: "Устаревшие",
    DATA_ERROR: "Недоступны",
}


@dataclass
class FetchResult:
    """Результат запроса к API: курсы + метаданные о качестве данных."""

    status: str
    message: str
    base_currency: str
    rates: dict[str, float] = field(default_factory=dict)
    provider: str = ""
    provider_updated_at: datetime | None = None   # когда провайдер обновил курсы
    fetched_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    missing_currencies: list[str] = field(default_factory=list)

    @property
    def data_age_hours(self) -> float | None:
        """Возраст данных провайдера в часах на момент запроса."""
        if self.provider_updated_at is None:
            return None
        return (self.fetched_at - self.provider_updated_at).total_seconds() / 3600

    @property
    def has_rates(self) -> bool:
        return self.status != DATA_ERROR and bool(self.rates)


@dataclass
class RateFact:
    """Фактические данные по одной валюте (без какой-либо оценки)."""

    currency: str
    rate: float | None                 # единиц валюты за 1 единицу базовой
    previous_rate: float | None
    previous_date: datetime | None
    abs_change: float | None
    pct_change: float | None
    converted_amount: float | None     # условная сумма базовой валюты в этой валюте
    status: str                        # статус данных по конкретной валюте
    note: str = ""


# ---------------------------------------------------------------------------
# Запрос к API
# ---------------------------------------------------------------------------

def _parse_provider_time(payload: dict[str, Any]) -> datetime | None:
    """Извлекает время последнего обновления курсов провайдером."""
    unix_time = payload.get("time_last_update_unix")
    if isinstance(unix_time, (int, float)) and unix_time > 0:
        return datetime.fromtimestamp(unix_time, tz=timezone.utc)

    utc_string = payload.get("time_last_update_utc")
    if isinstance(utc_string, str) and utc_string:
        try:
            return parsedate_to_datetime(utc_string).astimezone(timezone.utc)
        except (TypeError, ValueError):
            return None
    return None


def _is_valid_rate(value: Any) -> bool:
    """Курс должен быть конечным положительным числом."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def fetch_latest_rates(settings: Settings) -> FetchResult:
    """
    Запрашивает актуальные курсы и проверяет качество ответа.

    Обрабатываются: таймаут, сетевые ошибки, HTTP-ошибки, невалидный JSON,
    статус result != success, несовпадение базовой валюты, отсутствие
    или некорректность курсов, устаревшие данные.
    """
    base = settings.base_currency

    def error(message: str) -> FetchResult:
        logger.error("Данные не получены: %s", message)
        return FetchResult(status=DATA_ERROR, message=message, base_currency=base)

    # 1. Сетевой запрос
    try:
        response = requests.get(settings.api_url, timeout=settings.request_timeout_sec)
        response.raise_for_status()
    except requests.Timeout:
        return error(f"Таймаут запроса к API ({settings.request_timeout_sec:.0f} с)")
    except requests.ConnectionError as exc:
        return error(f"Ошибка сети / API недоступен: {type(exc).__name__}")
    except requests.HTTPError as exc:
        return error(f"API вернул HTTP {exc.response.status_code if exc.response is not None else '?'}")
    except requests.RequestException as exc:
        return error(f"Ошибка запроса: {exc}")

    # 2. Разбор JSON
    try:
        payload = response.json()
    except ValueError:
        return error("API вернул некорректный JSON")
    if not isinstance(payload, dict):
        return error("Неожиданная структура ответа API")

    # 3. Проверка статуса ответа
    if payload.get("result") != "success":
        error_type = payload.get("error-type") or payload.get("error") or "unknown"
        return error(f"API сообщил об ошибке: {error_type}")

    response_base = str(payload.get("base_code", "")).upper()
    if response_base != base:
        return error(f"Базовая валюта в ответе ({response_base or '—'}) не совпадает с {base}")

    raw_rates = payload.get("rates")
    if not isinstance(raw_rates, dict) or not raw_rates:
        return error("В ответе API нет курсов")

    # 4. Отбираем только целевые валюты с корректными значениями
    rates: dict[str, float] = {}
    missing: list[str] = []
    for code in settings.target_currencies:
        value = raw_rates.get(code)
        if _is_valid_rate(value):
            rates[code] = float(value)
        else:
            missing.append(code)

    if not rates:
        return error("В ответе нет корректных курсов ни по одной целевой валюте")

    # 5. Проверка свежести
    result = FetchResult(
        status=DATA_OK,
        message="Данные получены и прошли проверку",
        base_currency=base,
        rates=rates,
        provider=str(payload.get("provider", "")),
        provider_updated_at=_parse_provider_time(payload),
        missing_currencies=missing,
    )

    age = result.data_age_hours
    if age is None:
        result.status = DATA_STALE
        result.message = "Провайдер не сообщил время обновления — свежесть не подтверждена"
    elif age > settings.max_data_age_hours:
        result.status = DATA_STALE
        result.message = (
            f"Данные устарели: обновлены {age:.1f} ч назад "
            f"(допустимо до {settings.max_data_age_hours:.0f} ч)"
        )
    if missing:
        result.message += f". Нет корректного курса для: {', '.join(missing)}"

    logger.info("Статус данных: %s — %s", result.status, result.message)
    return result


# ---------------------------------------------------------------------------
# История курсов
# ---------------------------------------------------------------------------

def load_history(history_file: Path) -> list[dict[str, Any]]:
    """
    Читает историю снимков курсов из JSON.

    Если файл повреждён, он переименовывается в *.corrupted, а работа
    продолжается с пустой историей (программа не падает).
    """
    if not history_file.exists():
        return []
    try:
        with history_file.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        snapshots = data.get("snapshots", []) if isinstance(data, dict) else []
        return [s for s in snapshots if isinstance(s, dict) and isinstance(s.get("rates"), dict)]
    except (OSError, ValueError) as exc:
        logger.warning("Не удалось прочитать историю (%s): %s", history_file, exc)
        try:
            backup = history_file.with_suffix(history_file.suffix + ".corrupted")
            history_file.replace(backup)
            logger.warning("Повреждённый файл истории сохранён как %s", backup.name)
        except OSError:
            pass
        return []


def save_history(history_file: Path, snapshots: list[dict[str, Any]]) -> bool:
    """
    Атомарно сохраняет историю: пишем во временный файл и заменяем исходный,
    чтобы при сбое не получить «полузаписанный» JSON.
    """
    try:
        history_file.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=history_file.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"snapshots": snapshots}, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, history_file)
        return True
    except OSError as exc:
        logger.error("Не удалось сохранить историю в %s: %s", history_file, exc)
        return False


def update_history(
    snapshots: list[dict[str, Any]], result: FetchResult, max_records: int
) -> list[dict[str, Any]]:
    """
    Добавляет новый снимок в историю.

    Провайдер обновляет курсы примерно раз в сутки, поэтому снимок с тем же
    временем обновления не дублируется — иначе «изменение» было бы
    искусственно нулевым, а волатильность занижена.
    """
    if not result.has_rates:
        return snapshots  # при ошибке историю не трогаем

    provider_time = (
        result.provider_updated_at.isoformat() if result.provider_updated_at else None
    )
    new_snapshot = {
        "provider_time_utc": provider_time,
        "fetched_at_utc": result.fetched_at.isoformat(),
        "base": result.base_currency,
        "status": result.status,
        "rates": result.rates,
    }

    same_base = [s for s in snapshots if s.get("base") == result.base_currency]
    last_time = snapshot_time(same_base[-1]) if same_base else None
    if result.provider_updated_at and last_time and result.provider_updated_at < last_time:
        # Провайдер отдал данные старше уже сохранённых — в историю не пишем,
        # иначе получилось бы ложное «изменение» курса
        logger.warning("Ответ API старее последнего снимка в истории — история не обновлена")
        return snapshots
    if provider_time and same_base and same_base[-1].get("provider_time_utc") == provider_time:
        # Тот же снимок провайдера: обновляем курсы (могли добавиться валюты), не дублируем
        same_base[-1]["rates"] = {**same_base[-1]["rates"], **result.rates}
        same_base[-1]["fetched_at_utc"] = new_snapshot["fetched_at_utc"]
        return snapshots[-max_records:]

    return (snapshots + [new_snapshot])[-max_records:]


def snapshot_time(snapshot: dict[str, Any]) -> datetime | None:
    """Дата снимка: время провайдера, а если его нет — время запроса."""
    raw = snapshot.get("provider_time_utc") or snapshot.get("fetched_at_utc")
    try:
        return datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def get_rate_series(
    snapshots: list[dict[str, Any]], base: str, currency: str
) -> list[tuple[datetime | None, float]]:
    """Временной ряд курса одной валюты из истории (от старых к новым)."""
    series = []
    for snap in snapshots:
        if snap.get("base") != base:
            continue
        value = snap.get("rates", {}).get(currency)
        if _is_valid_rate(value):
            series.append((snapshot_time(snap), float(value)))
    return series


# ---------------------------------------------------------------------------
# Факты: изменения и пересчёт суммы
# ---------------------------------------------------------------------------

def build_rate_facts(
    result: FetchResult, snapshots: list[dict[str, Any]], settings: Settings
) -> list[RateFact]:
    """
    Формирует фактическую таблицу по каждой целевой валюте:
    текущий курс, предыдущий курс, абсолютное/процентное изменение, сумма.

    `snapshots` — история УЖЕ с добавленным текущим снимком.
    """
    facts: list[RateFact] = []
    for code in settings.target_currencies:
        current = result.rates.get(code) if result.has_rates else None

        if current is None:
            reason = (
                result.message if result.status == DATA_ERROR
                else "Курс отсутствует или некорректен в ответе API"
            )
            facts.append(RateFact(code, None, None, None, None, None, None, DATA_ERROR, reason))
            continue

        series = get_rate_series(snapshots, settings.base_currency, code)
        # Точка для сравнения — последний снимок СТРОГО раньше текущих данных
        current_time = result.provider_updated_at
        earlier = [
            point for point in series
            if current_time is None or (point[0] is not None and point[0] < current_time)
        ]
        if current_time is None:
            earlier = earlier[:-1]  # без времени считаем, что текущий снимок — последний
        previous_date, previous = earlier[-1] if earlier else (None, None)

        abs_change = pct_change = None
        note = ""
        if previous is not None:
            abs_change = current - previous
            pct_change = abs_change / previous * 100
        else:
            note = "Первый снимок — сравнивать пока не с чем"

        facts.append(
            RateFact(
                currency=code,
                rate=current,
                previous_rate=previous,
                previous_date=previous_date,
                abs_change=abs_change,
                pct_change=pct_change,
                converted_amount=settings.conversion_amount * current,
                status=result.status,
                note=note,
            )
        )
    return facts
