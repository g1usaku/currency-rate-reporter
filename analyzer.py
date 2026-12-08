"""
analyzer.py — АНАЛИТИЧЕСКАЯ оценка по накопленной истории курсов.

Важно: модуль не делает «гарантированных прогнозов». Он описывает, что
происходило с курсом в последнем окне наблюдений, и на этой основе выдаёт:
  * сценарий — рост / снижение / боковик (или «недостаточно данных»);
  * уровень волатильности и неопределённости оценки;
  * уровень риска с перечнем факторов (резкое движение, высокая
    волатильность, устаревшие/недоступные данные, короткая история).

Методика намеренно простая и прозрачная:
  * тренд — наклон линейной регрессии курса по номеру наблюдения,
    выраженный в % от среднего курса за одно наблюдение;
  * волатильность — стандартное отклонение процентных изменений между
    соседними наблюдениями.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field

from config import Settings
from fetcher import DATA_ERROR, DATA_STALE, FetchResult, RateFact, get_rate_series

# Сценарии
SCENARIO_UP = "Рост курса"
SCENARIO_DOWN = "Снижение курса"
SCENARIO_FLAT = "Боковик"
SCENARIO_UNKNOWN = "Недостаточно данных"

# Уровни (используются и для волатильности, и для риска, и для неопределённости)
LEVEL_LOW = "Низкий"
LEVEL_MEDIUM = "Средний"
LEVEL_HIGH = "Высокий"
LEVEL_UNKNOWN = "Не определён"

_LEVEL_ORDER = {LEVEL_UNKNOWN: -1, LEVEL_LOW: 0, LEVEL_MEDIUM: 1, LEVEL_HIGH: 2}


@dataclass
class CurrencyAssessment:
    """Аналитическая оценка по одной валюте (не путать с фактами RateFact)."""

    currency: str
    points_used: int
    scenario: str
    trend_pct_per_period: float | None
    window_change_pct: float | None
    volatility_pct: float | None
    volatility_level: str
    uncertainty_level: str
    risk_level: str
    risk_factors: list[str] = field(default_factory=list)
    interpretation: str = ""


@dataclass
class PortfolioAssessment:
    """Сводная оценка по всем валютам."""

    overall_risk: str
    data_risk: str
    currencies: list[CurrencyAssessment]
    summary_lines: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Вспомогательные расчёты
# ---------------------------------------------------------------------------

def _linear_trend_pct(values: list[float]) -> float:
    """Наклон линейной регрессии в % от среднего значения за одно наблюдение."""
    n = len(values)
    x_mean = (n - 1) / 2
    y_mean = statistics.fmean(values)
    numerator = sum((i - x_mean) * (y - y_mean) for i, y in enumerate(values))
    denominator = sum((i - x_mean) ** 2 for i in range(n))
    slope = numerator / denominator if denominator else 0.0
    return slope / y_mean * 100 if y_mean else 0.0


def _pct_changes(values: list[float]) -> list[float]:
    """Процентные изменения между соседними наблюдениями."""
    return [(b - a) / a * 100 for a, b in zip(values, values[1:]) if a]


def _volatility_level(volatility: float | None, settings: Settings) -> str:
    if volatility is None:
        return LEVEL_UNKNOWN
    if volatility < settings.volatility_low_pct:
        return LEVEL_LOW
    if volatility < settings.volatility_high_pct:
        return LEVEL_MEDIUM
    return LEVEL_HIGH


def _max_level(levels: list[str]) -> str:
    return max(levels, key=lambda lvl: _LEVEL_ORDER.get(lvl, -1)) if levels else LEVEL_UNKNOWN


def _interpret(scenario: str, currency: str, base: str) -> str:
    """Человеческое пояснение: курс = сколько единиц валюты дают за 1 базовую."""
    if scenario == SCENARIO_UP:
        return f"{currency} в окне наблюдений дешевел относительно {base}"
    if scenario == SCENARIO_DOWN:
        return f"{currency} в окне наблюдений укреплялся относительно {base}"
    if scenario == SCENARIO_FLAT:
        return f"Выраженного направления нет: колебания {currency}/{base} в пределах порога"
    return "Оценка тренда невозможна без накопленной истории"


# ---------------------------------------------------------------------------
# Оценка одной валюты
# ---------------------------------------------------------------------------

def assess_currency(
    fact: RateFact,
    snapshots: list[dict],
    fetch_result: FetchResult,
    settings: Settings,
) -> CurrencyAssessment:
    """Строит сценарий, волатильность и риск по одной валюте."""
    code = fact.currency

    # Нет актуального курса — оценку не строим, но честно фиксируем риск данных
    if fact.rate is None:
        return CurrencyAssessment(
            currency=code,
            points_used=0,
            scenario=SCENARIO_UNKNOWN,
            trend_pct_per_period=None,
            window_change_pct=None,
            volatility_pct=None,
            volatility_level=LEVEL_UNKNOWN,
            uncertainty_level=LEVEL_HIGH,
            risk_level=LEVEL_HIGH,
            risk_factors=[f"Данные недоступны: {fact.note or fetch_result.message}"],
            interpretation="Актуальный курс не получен — выводы не делаются",
        )

    series = get_rate_series(snapshots, settings.base_currency, code)
    values = [value for _, value in series][-settings.history_window:]
    n = len(values)

    # Факторы риска: (вес, описание). Сумма весов определяет уровень риска,
    # а сортировка по весу ставит главную причину первой.
    weighted: list[tuple[int, str]] = []

    # --- Тренд и волатильность ---
    trend = window_change = volatility = None
    if n >= 2:
        window_change = (values[-1] - values[0]) / values[0] * 100
        changes = _pct_changes(values)
        volatility = statistics.pstdev(changes) if len(changes) >= 2 else abs(changes[0])

    if n >= settings.min_history_points:
        trend = _linear_trend_pct(values)
        if trend > settings.trend_threshold_pct:
            scenario = SCENARIO_UP
        elif trend < -settings.trend_threshold_pct:
            scenario = SCENARIO_DOWN
        else:
            scenario = SCENARIO_FLAT
    else:
        scenario = SCENARIO_UNKNOWN
        weighted.append((
            1,
            f"Короткая история: {n} из {settings.min_history_points} наблюдений — "
            "оценка тренда ненадёжна",
        ))

    vol_level = _volatility_level(volatility, settings)
    if vol_level == LEVEL_HIGH:
        weighted.append((2, f"Высокая волатильность: {volatility:.2f}% за период"))
    elif vol_level == LEVEL_MEDIUM:
        weighted.append((1, f"Умеренная волатильность: {volatility:.2f}% за период"))

    # --- Резкое движение за последний период ---
    if fact.pct_change is not None:
        move = abs(fact.pct_change)
        if move >= settings.sharp_move_pct:
            weighted.append((2, f"Резкое движение: {fact.pct_change:+.2f}% к прошлому снимку"))
        elif move >= settings.sharp_move_pct / 2:
            weighted.append((1, f"Заметное движение: {fact.pct_change:+.2f}% к прошлому снимку"))

    # --- Качество данных ---
    if fetch_result.status == DATA_STALE:
        weighted.append((1, "Данные устарели или их свежесть не подтверждена"))

    # --- Итоговые уровни ---
    risk_score = sum(weight for weight, _ in weighted)
    factors = [text for _, text in sorted(weighted, key=lambda item: -item[0])]
    if risk_score >= 3:
        risk_level = LEVEL_HIGH
    elif risk_score >= 1:
        risk_level = LEVEL_MEDIUM
    else:
        risk_level = LEVEL_LOW

    if scenario == SCENARIO_UNKNOWN or vol_level == LEVEL_HIGH:
        uncertainty = LEVEL_HIGH
    elif vol_level == LEVEL_MEDIUM or n < settings.history_window // 2:
        uncertainty = LEVEL_MEDIUM
    else:
        uncertainty = LEVEL_LOW

    if not factors:
        factors.append("Существенных факторов риска не выявлено")

    return CurrencyAssessment(
        currency=code,
        points_used=n,
        scenario=scenario,
        trend_pct_per_period=trend,
        window_change_pct=window_change,
        volatility_pct=volatility,
        volatility_level=vol_level,
        uncertainty_level=uncertainty,
        risk_level=risk_level,
        risk_factors=factors,
        interpretation=_interpret(scenario, code, settings.base_currency),
    )


# ---------------------------------------------------------------------------
# Сводная оценка
# ---------------------------------------------------------------------------

def assess_all(
    facts: list[RateFact],
    snapshots: list[dict],
    fetch_result: FetchResult,
    settings: Settings,
) -> PortfolioAssessment:
    """Оценивает все валюты и формирует общий уровень риска."""
    assessments = [assess_currency(f, snapshots, fetch_result, settings) for f in facts]

    if fetch_result.status == DATA_ERROR:
        data_risk = LEVEL_HIGH
    elif fetch_result.status == DATA_STALE or fetch_result.missing_currencies:
        data_risk = LEVEL_MEDIUM
    else:
        data_risk = LEVEL_LOW

    overall = _max_level([a.risk_level for a in assessments] + [data_risk])

    summary = [f"Риск качества данных: {data_risk} ({fetch_result.message})"]
    for a in assessments:
        # При полном отказе API общая строка о данных уже всё объясняет
        if a.risk_level == LEVEL_HIGH and a.points_used > 0:
            summary.append(f"{a.currency}: высокий риск — {a.risk_factors[0]}")

    return PortfolioAssessment(
        overall_risk=overall,
        data_risk=data_risk,
        currencies=assessments,
        summary_lines=summary,
    )
