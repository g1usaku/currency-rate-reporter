"""
reporter.py — формирование отчётов и доставка.

  * build_excel_report — Excel-файл с листами:
      «Сводка», «Курсы (факты)», «Сценарии и риски», «История», «Методика»;
  * build_text_summary — короткая текстовая сводка (консоль / Telegram);
  * send_telegram_report — отправка сводки и файла через Telegram Bot API.

Отправка в Telegram никогда не роняет программу: при отсутствии токена
или ошибке API функция возвращает (False, причина).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

import requests
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from analyzer import (
    LEVEL_HIGH,
    LEVEL_LOW,
    LEVEL_MEDIUM,
    SCENARIO_DOWN,
    SCENARIO_FLAT,
    SCENARIO_UP,
    PortfolioAssessment,
)
from config import Settings
from fetcher import DATA_STATUS_RU, FetchResult, RateFact, snapshot_time

logger = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org/bot{token}/{method}"
TELEGRAM_TEXT_LIMIT = 4096
TELEGRAM_CAPTION_LIMIT = 1024

# --- Оформление ---
HEADER_FILL = PatternFill("solid", fgColor="1F4E78")
HEADER_FONT = Font(bold=True, color="FFFFFF")
TITLE_FONT = Font(bold=True, size=14)
LABEL_FONT = Font(bold=True)
THIN_BORDER = Border(*(Side(style="thin", color="BFBFBF"),) * 4)
LEVEL_FILLS = {
    LEVEL_LOW: PatternFill("solid", fgColor="C6EFCE"),
    LEVEL_MEDIUM: PatternFill("solid", fgColor="FFEB9C"),
    LEVEL_HIGH: PatternFill("solid", fgColor="FFC7CE"),
}
SCENARIO_ICONS = {SCENARIO_UP: "↑", SCENARIO_DOWN: "↓", SCENARIO_FLAT: "→"}

RATE_FMT = "#,##0.0000"
MONEY_FMT = "#,##0.00"
PCT_FMT = '+0.00"%";-0.00"%";0.00"%"'

DISCLAIMER = (
    "Сценарии и уровни риска — описательная оценка по прошлым наблюдениям, "
    "а не прогноз и не инвестиционная рекомендация."
)


def _fmt_dt(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M UTC") if value else "—"


# ---------------------------------------------------------------------------
# Excel
# ---------------------------------------------------------------------------

def _write_table(ws: Worksheet, start_row: int, headers: list[str], rows: list[list]) -> int:
    """Пишет таблицу с оформленной шапкой. Возвращает номер последней строки."""
    for col, title in enumerate(headers, start=1):
        cell = ws.cell(row=start_row, column=col, value=title)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = THIN_BORDER
    for r, row in enumerate(rows, start=start_row + 1):
        for c, value in enumerate(row, start=1):
            cell = ws.cell(row=r, column=c, value=value)
            cell.border = THIN_BORDER
            cell.alignment = Alignment(vertical="top", wrap_text=isinstance(value, str))
    return start_row + len(rows)


def _set_widths(ws: Worksheet, widths: list[int]) -> None:
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width


def _apply_formats(ws: Worksheet, first_row: int, last_row: int, formats: dict[int, str]) -> None:
    """Числовые форматы по номерам колонок."""
    for row in range(first_row, last_row + 1):
        for col, fmt in formats.items():
            ws.cell(row=row, column=col).number_format = fmt


def _color_levels(ws: Worksheet, first_row: int, last_row: int, columns: list[int]) -> None:
    """Подсветка ячеек с уровнями «Низкий/Средний/Высокий»."""
    for row in range(first_row, last_row + 1):
        for col in columns:
            cell = ws.cell(row=row, column=col)
            fill = LEVEL_FILLS.get(str(cell.value))
            if fill:
                cell.fill = fill


def _sheet_summary(ws: Worksheet, fetch: FetchResult, assessment: PortfolioAssessment,
                   facts: list[RateFact], settings: Settings, generated_at: datetime) -> None:
    ws.title = "Сводка"
    ws["A1"] = "Мониторинг курсов валют, сценариев и рисков"
    ws["A1"].font = TITLE_FONT

    meta = [
        ("Отчёт сформирован", _fmt_dt(generated_at)),
        ("Базовая валюта", settings.base_currency),
        ("Условная сумма", f"{settings.conversion_amount:,.2f} {settings.base_currency}"),
        ("Источник данных", fetch.provider or settings.api_url),
        ("Обновление у провайдера", _fmt_dt(fetch.provider_updated_at)),
        ("Возраст данных, ч",
         round(fetch.data_age_hours, 1) if fetch.data_age_hours is not None else "—"),
        ("Статус данных", DATA_STATUS_RU.get(fetch.status, fetch.status)),
        ("Комментарий по данным", fetch.message),
        ("Риск качества данных", assessment.data_risk),
        ("ОБЩИЙ УРОВЕНЬ РИСКА", assessment.overall_risk),
    ]
    for i, (label, value) in enumerate(meta, start=3):
        ws.cell(row=i, column=1, value=label).font = LABEL_FONT
        cell = ws.cell(row=i, column=2, value=value)
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        if label in ("Риск качества данных", "ОБЩИЙ УРОВЕНЬ РИСКА"):
            cell.fill = LEVEL_FILLS.get(str(value), PatternFill())
            cell.font = LABEL_FONT

    start = len(meta) + 5
    ws.cell(row=start - 1, column=1, value="Кратко по валютам").font = LABEL_FONT
    rows = []
    for fact, a in zip(facts, assessment.currencies):
        rows.append([
            fact.currency,
            fact.rate,
            fact.pct_change,
            fact.converted_amount,
            a.scenario,
            a.risk_level,
        ])
    last = _write_table(
        ws, start,
        ["Валюта", f"Курс за 1 {settings.base_currency}", "Изм., %",
         f"Сумма ({settings.conversion_amount:,.0f} {settings.base_currency})",
         "Сценарий", "Риск"],
        rows,
    )
    _apply_formats(ws, start + 1, last, {2: RATE_FMT, 3: PCT_FMT, 4: MONEY_FMT})
    _color_levels(ws, start + 1, last, [6])

    ws.cell(row=last + 2, column=1, value=DISCLAIMER).font = Font(italic=True, color="7F7F7F")
    _set_widths(ws, [28, 30, 12, 22, 22, 12])


def _sheet_facts(ws: Worksheet, facts: list[RateFact], settings: Settings) -> None:
    ws.title = "Курсы (факты)"
    headers = [
        "Валюта", f"Текущий курс (за 1 {settings.base_currency})", "Предыдущий курс",
        "Дата предыдущего", "Абс. изменение", "Изменение, %",
        f"{settings.conversion_amount:,.0f} {settings.base_currency} =", "Статус данных", "Примечание",
    ]
    rows = [
        [
            f.currency, f.rate, f.previous_rate, _fmt_dt(f.previous_date) if f.previous_date else "—",
            f.abs_change, f.pct_change, f.converted_amount,
            DATA_STATUS_RU.get(f.status, f.status), f.note,
        ]
        for f in facts
    ]
    last = _write_table(ws, 1, headers, rows)
    _apply_formats(ws, 2, last, {2: RATE_FMT, 3: RATE_FMT, 5: RATE_FMT, 6: PCT_FMT, 7: MONEY_FMT})
    ws.freeze_panes = "B2"
    _set_widths(ws, [10, 20, 18, 22, 16, 14, 20, 15, 40])


def _sheet_risks(ws: Worksheet, assessment: PortfolioAssessment, settings: Settings) -> None:
    ws.title = "Сценарии и риски"
    headers = [
        "Валюта", "Наблюдений", "Сценарий", "Тренд, % за период", "Изм. за окно, %",
        "Волатильность, %", "Уровень волатильности", "Неопределённость",
        "Уровень риска", "Факторы риска", "Интерпретация",
    ]
    rows = [
        [
            a.currency, a.points_used,
            f"{SCENARIO_ICONS.get(a.scenario, '?')} {a.scenario}",
            a.trend_pct_per_period, a.window_change_pct, a.volatility_pct,
            a.volatility_level, a.uncertainty_level, a.risk_level,
            "\n".join(f"• {factor}" for factor in a.risk_factors),
            a.interpretation,
        ]
        for a in assessment.currencies
    ]
    last = _write_table(ws, 1, headers, rows)
    _apply_formats(ws, 2, last, {4: PCT_FMT, 5: PCT_FMT, 6: "0.00"})
    _color_levels(ws, 2, last, [7, 8, 9])
    ws.freeze_panes = "B2"
    _set_widths(ws, [10, 12, 22, 16, 15, 15, 16, 16, 14, 55, 45])


def _sheet_history(ws: Worksheet, snapshots: list[dict], settings: Settings) -> None:
    ws.title = "История"
    base = settings.base_currency
    relevant = [s for s in snapshots if s.get("base") == base]
    headers = ["Дата (провайдер)"] + settings.target_currencies
    rows = []
    for snap in relevant:
        rates = snap.get("rates", {})
        rows.append([_fmt_dt(snapshot_time(snap))] + [rates.get(c) for c in settings.target_currencies])
    last = _write_table(ws, 1, headers, rows)
    _apply_formats(ws, 2, last, {i: RATE_FMT for i in range(2, len(headers) + 1)})
    ws.freeze_panes = "B2"
    _set_widths(ws, [22] + [14] * len(settings.target_currencies))
    if not rows:
        ws.cell(row=2, column=1, value="История пока пуста")


def _sheet_method(ws: Worksheet, settings: Settings) -> None:
    ws.title = "Методика"
    lines = [
        ("Факты", "Курс, предыдущий курс, абсолютное и % изменение, пересчёт суммы — "
                  "только данные API и сохранённой истории."),
        ("Оценка", "Сценарий, волатильность, неопределённость и риск — расчёт analyzer.py."),
        ("Тренд", f"Наклон линейной регрессии по последним {settings.history_window} наблюдениям, "
                  f"в % за период. |тренд| ≤ {settings.trend_threshold_pct}% → «Боковик»."),
        ("Волатильность", f"Ст. отклонение % изменений: < {settings.volatility_low_pct}% — низкая, "
                          f"≥ {settings.volatility_high_pct}% — высокая."),
        ("Резкое движение", f"|изменение к прошлому снимку| ≥ {settings.sharp_move_pct}%."),
        ("Свежесть данных", f"Данные старше {settings.max_data_age_hours:.0f} ч считаются устаревшими."),
        ("Минимум истории", f"{settings.min_history_points} наблюдения для оценки тренда."),
        ("Отказ от ответственности", DISCLAIMER),
    ]
    for i, (label, text) in enumerate(lines, start=1):
        ws.cell(row=i, column=1, value=label).font = LABEL_FONT
        ws.cell(row=i, column=2, value=text).alignment = Alignment(wrap_text=True, vertical="top")
    _set_widths(ws, [24, 100])


def build_excel_report(
    fetch: FetchResult,
    facts: list[RateFact],
    assessment: PortfolioAssessment,
    snapshots: list[dict],
    settings: Settings,
    generated_at: datetime | None = None,
) -> Path | None:
    """
    Собирает и сохраняет Excel-отчёт. Возвращает путь к файлу или None.

    Если основной файл занят (например, открыт в Excel), сохраняет копию
    с меткой времени в имени, чтобы отчёт не потерялся.
    """
    generated_at = generated_at or datetime.now(timezone.utc)
    wb = Workbook()
    _sheet_summary(wb.active, fetch, assessment, facts, settings, generated_at)
    _sheet_facts(wb.create_sheet(), facts, settings)
    _sheet_risks(wb.create_sheet(), assessment, settings)
    _sheet_history(wb.create_sheet(), snapshots, settings)
    _sheet_method(wb.create_sheet(), settings)

    target = settings.report_file
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        wb.save(target)
        return target
    except PermissionError:
        fallback = target.with_name(f"{target.stem}_{generated_at:%Y%m%d_%H%M%S}{target.suffix}")
        logger.warning("Файл %s занят (открыт в Excel?), сохраняю как %s", target.name, fallback.name)
        try:
            wb.save(fallback)
            return fallback
        except OSError as exc:
            logger.error("Не удалось сохранить отчёт: %s", exc)
            return None
    except OSError as exc:
        logger.error("Не удалось сохранить отчёт %s: %s", target, exc)
        return None


# ---------------------------------------------------------------------------
# Текстовая сводка
# ---------------------------------------------------------------------------

def build_text_summary(
    fetch: FetchResult,
    facts: list[RateFact],
    assessment: PortfolioAssessment,
    settings: Settings,
) -> str:
    """Короткая сводка для консоли и Telegram (обычный текст без разметки)."""
    base = settings.base_currency
    lines = [
        f"📊 Курсы валют к {base}",
        f"Данные: {DATA_STATUS_RU.get(fetch.status, fetch.status)}"
        f" (обновлены {_fmt_dt(fetch.provider_updated_at)})",
        "",
        "ФАКТЫ:",
    ]
    for f in facts:
        if f.rate is None:
            lines.append(f"• {f.currency}: нет данных")
            continue
        change = f"{f.pct_change:+.2f}%" if f.pct_change is not None else "н/д"
        lines.append(
            f"• {f.currency}: {f.rate:,.4f} ({change}); "
            f"{settings.conversion_amount:,.0f} {base} = {f.converted_amount:,.2f} {f.currency}"
        )

    lines += ["", "ОЦЕНКА (не прогноз):"]
    for a in assessment.currencies:
        icon = SCENARIO_ICONS.get(a.scenario, "?")
        vol = f"{a.volatility_pct:.2f}%" if a.volatility_pct is not None else "н/д"
        lines.append(
            f"• {a.currency}: {icon} {a.scenario}, волатильность {vol} ({a.volatility_level}), "
            f"риск — {a.risk_level}"
        )

    lines += ["", f"Общий риск: {assessment.overall_risk}"]
    data_line, *risk_lines = assessment.summary_lines
    lines.append(f"• {data_line}")
    lines += [f"⚠ {line}" for line in risk_lines]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def _telegram_call(settings: Settings, method: str, **kwargs) -> tuple[bool, str]:
    """Вызов метода Bot API с обработкой сетевых ошибок и ответа {'ok': false}."""
    url = TELEGRAM_API.format(token=settings.telegram_bot_token, method=method)
    try:
        response = requests.post(url, timeout=max(settings.request_timeout_sec, 30), **kwargs)
    except requests.Timeout:
        return False, f"{method}: таймаут соединения с Telegram"
    except requests.RequestException as exc:
        # Текст исключения может содержать URL с токеном — его не выводим
        return False, f"{method}: сетевая ошибка ({type(exc).__name__})"

    try:
        payload = response.json()
    except ValueError:
        return False, f"{method}: некорректный ответ Telegram (HTTP {response.status_code})"

    if not payload.get("ok"):
        return False, f"{method}: {payload.get('description', f'HTTP {response.status_code}')}"
    return True, f"{method}: OK"


def send_telegram_report(settings: Settings, text: str, report_path: Path | None) -> tuple[bool, str]:
    """
    Отправляет текстовую сводку и (если есть) Excel-файл в Telegram.

    Возвращает (успех, понятное сообщение). Исключений наружу не бросает.
    """
    if not settings.telegram_enabled:
        return False, (
            "Telegram не настроен: задайте TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID в .env "
            "(отчёт сохранён только локально)"
        )

    if len(text) > TELEGRAM_TEXT_LIMIT:
        text = text[: TELEGRAM_TEXT_LIMIT - 20] + "\n…(обрезано)"

    ok, message = _telegram_call(
        settings, "sendMessage",
        data={"chat_id": settings.telegram_chat_id, "text": text,
              "disable_web_page_preview": True},
    )
    if not ok:
        return False, f"Не удалось отправить сводку в Telegram — {message}"

    if report_path is None:
        return True, "Сводка отправлена в Telegram (файл отчёта не был создан)"

    try:
        with report_path.open("rb") as fh:
            ok, message = _telegram_call(
                settings, "sendDocument",
                data={"chat_id": settings.telegram_chat_id,
                      "caption": f"Excel-отчёт: {report_path.name}"[:TELEGRAM_CAPTION_LIMIT]},
                files={"document": (report_path.name, fh,
                                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )
    except OSError as exc:
        return False, f"Сводка отправлена, но файл не прочитан: {exc}"

    if not ok:
        return False, f"Сводка отправлена, но файл не доставлен — {message}"
    return True, "Сводка и Excel-отчёт отправлены в Telegram"

