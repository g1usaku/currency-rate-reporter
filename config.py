"""
config.py — загрузка настроек проекта.

Все параметры читаются из переменных окружения (и файла .env, если он есть).
Для каждого параметра задано безопасное значение по умолчанию, поэтому проект
запускается «из коробки» даже без .env (Telegram в этом случае просто отключён).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

# Корень проекта — папка, в которой лежит этот файл.
# Все относительные пути считаются от него, а не от текущей директории терминала.
PROJECT_ROOT = Path(__file__).resolve().parent

# Значения-заглушки из .env.example, которые считаем «не заданными».
_PLACEHOLDER_VALUES = {"", "your_bot_token_here", "your_chat_id_here"}


def _get_str(name: str, default: str = "") -> str:
    """Читает строковую переменную окружения и обрезает пробелы."""
    return os.getenv(name, default).strip()


def _get_float(name: str, default: float) -> float:
    """Читает число с плавающей точкой; при ошибке возвращает значение по умолчанию."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.replace(",", "."))
    except ValueError:
        print(f"[config] Некорректное значение {name}={raw!r}, используется {default}")
        return default


def _get_int(name: str, default: int) -> int:
    """Читает целое число; при ошибке возвращает значение по умолчанию."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        print(f"[config] Некорректное значение {name}={raw!r}, используется {default}")
        return default


def _get_list(name: str, default: list[str]) -> list[str]:
    """Читает список валют через запятую: 'KZT, EUR,try' -> ['KZT', 'EUR', 'TRY']."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return list(default)
    items = [item.strip().upper() for item in raw.split(",")]
    # Убираем пустые элементы и дубликаты, сохраняя порядок
    return list(dict.fromkeys(item for item in items if item))


def _resolve_path(raw: str) -> Path:
    """Превращает путь из настроек в абсолютный (относительно корня проекта)."""
    path = Path(raw).expanduser()
    return path if path.is_absolute() else PROJECT_ROOT / path


@dataclass(frozen=True)
class Settings:
    """Все настройки приложения в одном неизменяемом объекте."""

    # --- Telegram ---
    telegram_bot_token: str
    telegram_chat_id: str

    # --- Валюты и сумма для пересчёта ---
    base_currency: str
    target_currencies: list[str]
    conversion_amount: float

    # --- Источник данных ---
    api_url_template: str          # шаблон URL, {base} заменяется на базовую валюту
    request_timeout_sec: float
    max_data_age_hours: float      # старше — данные считаются устаревшими

    # --- Пороги аналитики ---
    history_window: int            # сколько последних точек истории анализировать
    min_history_points: int        # минимум точек для оценки тренда/волатильности
    trend_threshold_pct: float     # |наклон тренда| за период ниже порога — «боковик»
    volatility_low_pct: float      # ст. отклонение изменений ниже — низкая волатильность
    volatility_high_pct: float     # выше — высокая волатильность
    sharp_move_pct: float          # разовое изменение выше — «резкое движение»

    # --- Пути ---
    output_dir: Path
    data_dir: Path
    report_file: Path
    history_file: Path
    max_history_records: int = field(default=365)

    @property
    def telegram_enabled(self) -> bool:
        """Telegram включён, только если заданы и токен, и chat_id (не заглушки)."""
        return (
            self.telegram_bot_token not in _PLACEHOLDER_VALUES
            and self.telegram_chat_id not in _PLACEHOLDER_VALUES
        )

    @property
    def api_url(self) -> str:
        """Готовый URL запроса для базовой валюты."""
        return self.api_url_template.format(base=self.base_currency)


def load_settings(env_file: Path | None = None) -> Settings:
    """
    Загружает настройки из .env (если файл существует) и переменных окружения.

    Переменные, уже заданные в окружении, имеют приоритет над .env.
    """
    load_dotenv(env_file or PROJECT_ROOT / ".env", override=False)

    output_dir = _resolve_path(_get_str("OUTPUT_DIR", "output"))
    data_dir = _resolve_path(_get_str("DATA_DIR", "data"))

    base_currency = _get_str("BASE_CURRENCY", "USD").upper() or "USD"
    targets = [
        code
        for code in _get_list("TARGET_CURRENCIES", ["KZT", "EUR", "TRY", "GBP"])
        if code != base_currency  # курс базовой валюты к самой себе бессмыслен
    ]

    return Settings(
        telegram_bot_token=_get_str("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=_get_str("TELEGRAM_CHAT_ID"),
        base_currency=base_currency,
        target_currencies=targets,
        conversion_amount=_get_float("CONVERSION_AMOUNT", 1000.0),
        api_url_template=_get_str(
            "API_URL_TEMPLATE", "https://open.er-api.com/v6/latest/{base}"
        ),
        request_timeout_sec=_get_float("REQUEST_TIMEOUT_SEC", 10.0),
        max_data_age_hours=_get_float("MAX_DATA_AGE_HOURS", 36.0),
        history_window=max(2, _get_int("HISTORY_WINDOW", 14)),
        min_history_points=max(2, _get_int("MIN_HISTORY_POINTS", 3)),
        trend_threshold_pct=_get_float("TREND_THRESHOLD_PCT", 0.15),
        volatility_low_pct=_get_float("VOLATILITY_LOW_PCT", 0.3),
        volatility_high_pct=_get_float("VOLATILITY_HIGH_PCT", 1.0),
        sharp_move_pct=_get_float("SHARP_MOVE_PCT", 2.0),
        output_dir=output_dir,
        data_dir=data_dir,
        report_file=output_dir / _get_str("REPORT_FILENAME", "exchange_report.xlsx"),
        history_file=data_dir / _get_str("HISTORY_FILENAME", "rates_history.json"),
        max_history_records=max(10, _get_int("MAX_HISTORY_RECORDS", 365)),
    )
