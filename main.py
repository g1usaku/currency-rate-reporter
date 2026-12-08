"""
main.py — точка входа: связывает модули и управляет сценарием запуска.

Порядок работы:
  1. загрузка настроек и создание рабочих папок;
  2. запрос курсов и проверка качества данных (fetcher);
  3. обновление истории и расчёт фактических изменений (fetcher);
  4. аналитическая оценка сценариев и рисков (analyzer);
  5. сохранение Excel-отчёта и отправка в Telegram (reporter).

Код возврата: 0 — отчёт сохранён; 1 — отчёт сохранить не удалось;
2 — отчёт сохранён, но актуальные данные не получены.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from analyzer import assess_all
from config import Settings, load_settings
from fetcher import (
    DATA_ERROR,
    build_rate_facts,
    fetch_latest_rates,
    load_history,
    save_history,
    update_history,
)
from reporter import build_excel_report, build_text_summary, send_telegram_report


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )


def ensure_directories(settings: Settings) -> None:
    """Создаёт папки для отчётов и истории, если их ещё нет."""
    for directory in (settings.output_dir, settings.data_dir):
        Path(directory).mkdir(parents=True, exist_ok=True)


def run() -> int:
    # Windows-консоль: включаем UTF-8, чтобы кириллица и значки выводились корректно
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    setup_logging()
    log = logging.getLogger("main")

    settings = load_settings()
    try:
        ensure_directories(settings)
    except OSError as exc:
        log.error("Не удалось создать рабочие папки: %s", exc)
        return 1

    log.info(
        "Старт: база %s, валюты %s, сумма %s",
        settings.base_currency, ", ".join(settings.target_currencies), settings.conversion_amount,
    )

    # --- Факты ---
    fetch_result = fetch_latest_rates(settings)
    history = load_history(settings.history_file)
    history = update_history(history, fetch_result, settings.max_history_records)
    if fetch_result.has_rates and not save_history(settings.history_file, history):
        log.warning("История не сохранена — изменения в следующий запуск могут быть неполными")
    facts = build_rate_facts(fetch_result, history, settings)

    # --- Аналитика ---
    assessment = assess_all(facts, history, fetch_result, settings)

    # --- Отчёты ---
    summary_text = build_text_summary(fetch_result, facts, assessment, settings)
    report_path = build_excel_report(fetch_result, facts, assessment, history, settings)

    print("\n" + summary_text + "\n")
    if report_path:
        print(f"✅ Excel-отчёт сохранён: {report_path}")
    else:
        print("❌ Excel-отчёт сохранить не удалось (подробности в логе выше)")

    sent, telegram_message = send_telegram_report(settings, summary_text, report_path)
    print(("✅ " if sent else "ℹ️  ") + telegram_message)

    if report_path is None:
        return 1
    if fetch_result.status == DATA_ERROR:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(run())
