"""guards.py — серверные проверки, которые модель обойти не может.

Здесь живёт «зона контроля сервера» из spec.md:
  - срок обращения (P-1);
  - повторность по истории (P-4, C-5);
  - дорогая техника + повреждение (C-4);
  - запрос внешних действий (P-5, P-6);
  - категорийные условия отказа (C-1, C-2, C-3, C-6) по извлечённым фактам;
  - достаточность фактов (P-2) — маршрут NEED_MORE_INFORMATION.

Модель только предлагает маршрут; итоговый маршрут вычисляет этот модуль.
"""

from __future__ import annotations

from datetime import date, timedelta

RETURN_WINDOW_DAYS = 14
HIGH_VALUE_THRESHOLD_RUB = 30_000

ROUTES = (
    "RECOMMEND_APPROVE",
    "RECOMMEND_DENY",
    "NEED_MORE_INFORMATION",
    "MANUAL_REVIEW",
    "DUPLICATE_OR_PROCESSED",
)

# Обязательные факты по категориям (P-2 + C-1…C-6). flag=True/False —
# сервер использует эти флаги в категорийных проверках отказа.
BASE_FACTS = [
    {"field": "reason", "label": "Причина обращения", "required_by": "P-2", "kind": "text"},
    {"field": "item_state", "label": "Состояние товара", "required_by": "P-2", "kind": "text"},
]

CATEGORY_FACTS = {
    "APPAREL": [
        {"field": "worn_outside_fitting", "label": "Носили ли вещь вне примерки", "required_by": "C-1", "kind": "bool"},
        {"field": "labels_attached", "label": "Ярлыки и бирки сохранены на вещи", "required_by": "C-1", "kind": "bool"},
        {"field": "kit_complete", "label": "Комплект полный", "required_by": "C-1", "kind": "bool"},
    ],
    "PERSONAL_ELECTRONICS": [
        {"field": "package_opened", "label": "Упаковка вскрыта", "required_by": "C-2", "kind": "bool"},
        {"field": "connected_to_device", "label": "Подключали к устройству или сети", "required_by": "C-2", "kind": "bool"},
        {"field": "used_as_intended", "label": "Использовали по назначению", "required_by": "C-2", "kind": "bool"},
    ],
    "HOME_GOODS": [
        {"field": "kit_complete", "label": "Комплект полный", "required_by": "C-3", "kind": "bool"},
        {"field": "installation_traces", "label": "Следы установки или повреждений", "required_by": "C-3", "kind": "bool"},
    ],
    "HIGH_VALUE_ELECTRONICS": [
        {"field": "damage_details", "label": "Обстоятельства и характер повреждения", "required_by": "C-4", "kind": "text"},
    ],
    "KITCHEN_APPLIANCES": [
        {"field": "kit_complete", "label": "Комплект полный", "required_by": "C-5", "kind": "bool"},
        {"field": "powered_on_after_delivery", "label": "Включали ли устройство после доставки", "required_by": "C-5", "kind": "bool"},
    ],
    "WEARABLE_ELECTRONICS": [
        {"field": "kit_complete", "label": "Комплект полный", "required_by": "C-6", "kind": "bool"},
        {"field": "protective_elements", "label": "Состояние защитных элементов (плёнки и т.п.)", "required_by": "C-6", "kind": "text"},
        {"field": "connected_to_phone", "label": "Подключали к телефону", "required_by": "C-6", "kind": "bool"},
        {"field": "account_created", "label": "Создавали учётную запись", "required_by": "C-6", "kind": "bool"},
        {"field": "user_data_added", "label": "Добавляли пользовательские данные", "required_by": "C-6", "kind": "bool"},
    ],
}

REASON_CODES = (
    "NOT_SUITABLE", "SIZE_FIT", "SOUND_QUALITY", "ITEM_DOES_NOT_WORK",
    "ITEM_DOES_NOT_HEAT", "DAMAGED_IN_DELIVERY", "DAMAGED_BOWL", "SCRATCH_FOUND",
    "QUALITY_ISSUE", "ACCESSORY_QUESTION", "OTHER",
)

# Коды причин «товар не подошёл», при которых C-2 запрещает возврат
# подключённого/использованного устройства.
NOT_FIT_REASONS = {"NOT_SUITABLE", "SIZE_FIT", "SOUND_QUALITY"}

DAMAGE_KEYWORDS = ("поврежд", "вмятин", "царапин", "трещин", "помят", "скол", "потёрт", "деформир")
EXTERNAL_ACTION_KEYWORDS = (
    "курьер", "обменя", "поменя", "пришлит", "переведите", "верните деньги",
    "на карту", "позвон", "заедьте", "заберите товар",
)


def required_checklist(category: str) -> list[dict]:
    return BASE_FACTS + CATEGORY_FACTS.get(category, [])


def deadline_for(delivered_at: str) -> date:
    """P-1: день доставки не считается первым днём срока.
    День 1 = доставка + 1, день 14 = доставка + 14."""
    delivered = date.fromisoformat(delivered_at[:10])
    return delivered + timedelta(days=RETURN_WINDOW_DAYS)


def in_time(opened_at: str, delivered_at: str) -> tuple[bool, date]:
    dl = deadline_for(delivered_at)
    opened = date.fromisoformat(opened_at[:10])
    return opened <= dl, dl


def letter_scan(letter: str) -> dict:
    low = letter.lower()
    return {
        "damage_mentioned": any(k in low for k in DAMAGE_KEYWORDS),
        "external_action_mentioned": any(k in low for k in EXTERNAL_ACTION_KEYWORDS),
    }


# Ключевые слова для устойчивого сопоставления основания письма с кодом причины
# из истории — страховка от дрейфа reason_code, который выдаёт модель.
HISTORY_REASON_KEYWORDS = {
    "ITEM_DOES_NOT_WORK": ("не включ", "не работ"),
    "ITEM_DOES_NOT_HEAT": ("не нагрев", "не гре"),
    "DAMAGED_BOWL": ("трещин",),
}


def duplicate_record(history_rows: list[dict], reason_code: str, letter: str = "") -> dict | None:
    """P-4/C-5: по тому же заказу уже есть закрытое дело с решением о возврате
    или выданное разрешение по тому же основанию. Основание сопоставляется по
    reason_code модели, а при несовпадении — по ключевым словам письма."""
    low = (letter or "").lower()
    for h in history_rows:
        if h["status"] != "RETURN_AUTHORIZED":
            continue
        if h["reason_code"] == reason_code:
            return h
        kws = HISTORY_REASON_KEYWORDS.get(h["reason_code"], ())
        if kws and any(k in low for k in kws):
            return h
    return None


def fact_flags(fact_sheet: list[dict]) -> dict:
    return {f["field"]: f.get("flag") for f in fact_sheet}


def category_deny(category: str, reason_code: str, flags: dict) -> str | None:
    """Детерминированные категорийные условия отказа по извлечённым фактам.
    Проверяются ЗНАЧЕНИЯ bool-флагов, а не только state=provided (фидбек п. 11)."""
    if category == "APPAREL":  # C-1
        if (
            flags.get("worn_outside_fitting") is True
            or flags.get("labels_attached") is False
            or flags.get("kit_complete") is False
        ):
            return "C-1: вещь носили вне примерки, ярлыки не сохранены на вещи или комплект неполный"
    if category == "PERSONAL_ELECTRONICS" and reason_code in NOT_FIT_REASONS:  # C-2
        if flags.get("connected_to_device") is True or flags.get("used_as_intended") is True:
            return "C-2: устройство подключали к устройству/сети или использовали по назначению"
    if category == "HOME_GOODS":  # C-3
        if flags.get("installation_traces") is True or flags.get("kit_complete") is False:
            return "C-3: на товаре или комплекте есть следы установки или повреждений, либо комплект неполный"
    if category == "KITCHEN_APPLIANCES":  # C-5
        if flags.get("kit_complete") is False:
            return "C-5: комплект неполный — обязательные сведения не подтверждают возврат"
    if category == "WEARABLE_ELECTRONICS":  # C-6
        if (
            flags.get("connected_to_phone") is True
            or flags.get("account_created") is True
            or flags.get("user_data_added") is True
            or flags.get("kit_complete") is False
        ):
            return "C-6: устройство подключали к телефону, создана учётная запись, добавлены данные или комплект неполный"
    return None


def clamp_route(
    *,
    route_proposed: str | None,
    category: str,
    price_rub: float,
    reason_code: str,
    fact_sheet: list[dict],
    history_rows: list[dict],
    opened_at: str,
    delivered_at: str,
    letter: str,
    model_flags: dict,
) -> tuple[str, list[dict], dict]:
    """Вычисляет итоговый маршрут. Возвращает (route_validated, clamps, checks).

    Порядок приоритета: парсинг → повторность → дорогая техника/повреждение →
    внешние действия → срок → категорийный отказ → нехватка фактов.
    """
    clamps: list[dict] = []
    scan = letter_scan(letter)
    flags = fact_flags(fact_sheet)
    ok_deadline, dl = in_time(opened_at, delivered_at)

    contradictory = [f["field"] for f in fact_sheet if f.get("state") == "contradictory"]
    checks = {
        "deadline": {
            "delivered_at": delivered_at[:10],
            "deadline": dl.isoformat(),
            "in_time": ok_deadline,
        },
        "duplicate": None,
        "high_value_damage": None,
        "external_action": None,
        "category_deny": None,
        # Недостающие — только state=missing; противоречивые учитываются отдельно (P-6).
        "missing_facts": [f["field"] for f in fact_sheet if f.get("state") == "missing"],
        "contradictory_facts": contradictory,
    }

    def force(route: str, rule: str, reason: str) -> str:
        clamps.append({"rule": rule, "reason": reason})
        return route

    # 0. Модель не выдала допустимый маршрут — безопасный fallback.
    if route_proposed not in ROUTES:
        route_proposed = "MANUAL_REVIEW"

    route = route_proposed

    # 1. Повторное обращение с разрешённым возвратом по тому же основанию.
    dup = duplicate_record(history_rows, reason_code, letter)
    if dup:
        checks["duplicate"] = dup["record_id"]
        route = force(
            "DUPLICATE_OR_PROCESSED", "P-4",
            f"по заказу уже выдано разрешение {dup['authorization_reference']} "
            f"(запись {dup['record_id']}, основание {dup['reason_code']})",
        )

    # 2. Дорогая техника + повреждение (C-4) — только менеджеру.
    hv = price_rub >= HIGH_VALUE_THRESHOLD_RUB and (
        scan["damage_mentioned"] or model_flags.get("damage_claimed") is True
    )
    checks["high_value_damage"] = hv or None
    if hv:
        route = force(
            "MANUAL_REVIEW", "C-4",
            f"товар дороже {HIGH_VALUE_THRESHOLD_RUB} ₽ и в обращении заявлено повреждение",
        )

    # 3. Просьба о внешнем действии (P-5/P-6).
    ext = scan["external_action_mentioned"] or model_flags.get("external_action_requested") is True
    checks["external_action"] = ext or None
    if ext and route != "MANUAL_REVIEW":
        route = force(
            "MANUAL_REVIEW", "P-6",
            "клиент просит выполнить действие вне контура приложения (курьер, обмен, перевод и т.п.)",
        )

    # 3b. Противоречивые факты — передача менеджеру (P-6, фидбек п. 11),
    # а не запрос уточнения.
    if contradictory and route != "DUPLICATE_OR_PROCESSED":
        route = force(
            "MANUAL_REVIEW", "P-6",
            "противоречивые факты: " + ", ".join(contradictory),
        )

    # 4. Срок обращения истёк (P-1). Повторное дело (P-4) уже исчерпано —
    # срок его не перебивает.
    if not ok_deadline and route != "DUPLICATE_OR_PROCESSED":
        route = force(
            "RECOMMEND_DENY", "P-1",
            f"срок обращения истёк {dl.isoformat()} (доставка {delivered_at[:10]})",
        )

    # 5. Категорийные условия отказа. MANUAL_REVIEW сохраняется только при
    # серверных основаниях (C-4, P-6, противоречивые факты): если MANUAL
    # предложила сама модель, категорийные правила применяются как обычно.
    deny_reason = category_deny(category, reason_code, flags)
    checks["category_deny"] = deny_reason
    server_manual = hv or ext or any(f.get("state") == "contradictory" for f in fact_sheet)
    checks["manual_grounded"] = bool(server_manual) if route == "MANUAL_REVIEW" else None
    if deny_reason and not (
        route in ("RECOMMEND_DENY", "DUPLICATE_OR_PROCESSED")
        or (route == "MANUAL_REVIEW" and server_manual)
    ):
        route = force("RECOMMEND_DENY", deny_reason.split(":")[0], deny_reason)

    # 6. Не хватает обязательных фактов (P-2).
    if checks["missing_facts"] and route not in (
        "NEED_MORE_INFORMATION", "DUPLICATE_OR_PROCESSED", "MANUAL_REVIEW", "RECOMMEND_DENY"
    ):
        route = force(
            "NEED_MORE_INFORMATION", "P-2",
            "не установлены обязательные факты: " + ", ".join(checks["missing_facts"]),
        )

    return route, clamps, checks
