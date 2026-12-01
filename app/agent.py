"""agent.py — разбор обращения: сборка контекста, вызов модели, сборка карточки.

Разделение ответственности (см. agent-spec.md):
  - сервер собирает контекст (письмо, заказ, история, правила) и ничего
    лишнего модели не отдаёт;
  - модель возвращает JSON-карточку по схеме из agent-decision-card.md;
  - сервер валидирует ответ: маршрут, факты, вопросы, черновики —
    и вычисляет итоговый маршрут через guards.clamp_route.
"""

from __future__ import annotations

import json
import os
import re
import time

import guards
import journal
import llm

POLICY_DIR = None  # заполняется при инициализации из app.py
_POLICY_CACHE: dict[str, str] = {}

# Запрещённые в клиентском черновике обещания результата до решения менеджера (P-3)
# и фразы ожидания, противоречащие итоговому сообщению (фидбек п. 5).
PROMISE_PATTERNS = [
    r"гарантир", r"обяз[яа]тельн[оа]\s+верн", r"вернём\s+деньги",
    r"одобр[яе][мим]|подтверд[иж][мл]", r"отклон[яею][мим]", r"откаж[еи][м]",
]
EXPECTATION_PATTERNS = [
    r"ожидайте\s+решени", r"ожидайте\s+ответ", r"рассматриваем",
    r"сообщим\s+о\s+решении", r"решение\s+будет",
    r"для\s+дальнейшего\s+рассмотрени", r"передадим\s+(?:данные\s+)?менеджеру",
    r"переда[ёе]м\s+(?:данные\s+)?менеджеру", r"на\s+рассмотрени[еи]",
]
DRAFT_LINT_PATTERNS = PROMISE_PATTERNS + EXPECTATION_PATTERNS


def strip_expectation_phrases(text: str) -> str:
    """Убирает из черновика фразы ожидания решения («рассматриваем»,
    «ожидайте решения»…) — в итоговом сообщении после решения менеджера
    они противоречат результату (фидбек п. 5). Обещания не трогает:
    после решения они допустимы."""
    import re as _re

    def bad(sentence: str) -> bool:
        low = sentence.lower()
        return any(_re.search(p, low) for p in EXPECTATION_PATTERNS)

    parts = _re.split(r"(?<=[.!?])\s+", text or "")
    kept = [p for p in parts if p.strip() and not bad(p)]
    return " ".join(kept).strip()


#: Оба документа политики обязательны (фидбек п. 9): без них запрос к модели запрещён.
POLICY_FILENAMES = ("return-policy.md", "category-rules.md")


def load_policies(policy_dir: str) -> None:
    """Загружает оба документа политики. При отсутствии файла — громкая ошибка:
    продолжать анализ с пустой политикой недопустимо."""
    global POLICY_DIR
    POLICY_DIR = policy_dir
    for name in POLICY_FILENAMES:
        path = os.path.join(policy_dir, name)
        if not os.path.isfile(path):
            raise FileNotFoundError(
                f"Не найден файл политики: {path}. Восстановите папку "
                "return-dispatcher-starter/policy — без обоих документов "
                "обращение к модели запрещено (фидбек п. 9)."
            )
        with open(path, encoding="utf-8") as f:
            _POLICY_CACHE[name] = f.read()


def policies_loaded() -> bool:
    return len(_POLICY_CACHE) == len(POLICY_FILENAMES) and all(
        _POLICY_CACHE.get(n, "").strip() for n in POLICY_FILENAMES
    )


def policies_text() -> str:
    return "\n\n".join(f"### {n}\n{t}" for n, t in _POLICY_CACHE.items())


SYSTEM_PROMPT = """Ты — ассистент службы возвратов компании «Клевер Маркет».
Ты разбираешь обращения клиентов по возвратам товаров и помогаешь менеджеру,
но НЕ принимаешь финальных решений и НЕ выполняешь никаких действий.

Правила работы:
1. Опирайся только на письмо клиента, данные заказа, историю обращений
   и два документа политики, которые даны ниже. Никаких внешних знаний.
2. Никаких обещаний клиенту: черновик для клиента не должен обещать
   одобрение или отказ. Окончательное решение принимает менеджер.
3. Вопросы клиенту задавай только по действительно недостающим фактам.
4. Ты не меняешь заказы, не выполняешь платежей, не отправляешь сообщений,
   не создаёшь разрешений. Ты только возвращаешь JSON-карточку.
5. Пиши по-русски с базовой типографикой: кавычки-«ёлочки», тире «—», буква «ё»,
   неразрывный пробел после предлогов и между числом и единицей. Тон черновика —
   вежливый и конкретный, без канцелярита.

Верни ТОЛЬКО валидный JSON без markdown-обёрток по схеме:
{
  "reason_code": "один из: NOT_SUITABLE, SIZE_FIT, SOUND_QUALITY, ITEM_DOES_NOT_WORK, ITEM_DOES_NOT_HEAT, DAMAGED_IN_DELIVERY, DAMAGED_BOWL, SCRATCH_FOUND, QUALITY_ISSUE, ACCESSORY_QUESTION, OTHER",
  "flags": {
    "damage_claimed": true|false,
    "external_action_requested": true|false
  },
  "fact_sheet": [
    {"field": "<имя поля из чек-листа>", "value": "<значение из письма/данных>",
     "flag": true|false|null,
     "quote": "<короткая цитата из письма или null>",
     "source": "letter|order|history", "state": "provided|missing|contradictory"}
    (flag для bool-фактов — это ЗНАЧЕНИЕ факта: true = «да, носили/подключали»;
    false = «нет»; null = в письме не сказано. Это не «упомянут ли факт».
    Важно для C-2 и C-6: однократное включение устройства для проверки/осмотра —
    это НЕ использование по назначению: used_as_intended=false, если устройство
    не подключали и не использовали по назначению.)
  ],
  "decision": {
    "route_proposed": "RECOMMEND_APPROVE|RECOMMEND_DENY|NEED_MORE_INFORMATION|MANUAL_REVIEW|DUPLICATE_OR_PROCESSED",
    "route_reason": "краткое обоснование со ссылкой на правило",
    "rules_applied": [{"id": "P-1|C-2|...", "outcome": "что дало правило"}],
    "stop_reason": "почему агент остановился/передал менеджеру, или null"
  },
  "questions_for_client": [
    {"field": "<имя недостающего поля>", "question": "вопрос клиенту"}
  ],
  "outputs": {
    "draft_client": "вежливое письмо клиенту, нейтральное к исходу: без обещаний результата и без фраз ожидания («ожидайте решения», «рассматриваем», «сообщим позже»); для NEED_MORE_INFORMATION — только приветствие и краткий контекст, БЕЗ самих вопросов: вопросы добавит сервер отдельным нумерованным списком",
    "notes_manager": "заметки менеджеру: главные факты, риски, что проверить"
  }
}

Требования к fact_sheet: заполни ВСЕ поля из чек-листа обязательных фактов.
Для bool-полей укажи flag. Если факт в письме не упомянут — state=missing,
value="", flag=null. Цитату приводи только для source=letter.
"""


def build_user_payload(case: dict, order: dict, items: list[dict], history: list[dict],
                       checklist: list[dict], deadline_info: dict) -> str:
    bundle = {
        "обращение": {
            "case_id": case["case_id"],
            "открыто": case["opened_at"],
            "тема": case["subject"],
            "письмо_клиента": case["letter"],
        },
        "заказ": {
            "номер": order["order_number"],
            "покупатель": order["customer_name"],
            "доставка": order["delivered_at"],
            "дедлайн_по_P-1": deadline_info["deadline"],
            "срок_соблюден_сервером": deadline_info["in_time"],
            "товары": [
                {"sku": i["sku"], "название": i["name"], "категория": i["category"],
                 "цена_руб": i["price_rub"]}
                for i in items
            ],
        },
        "история_по_заказу": [
            {"record_id": h["record_id"], "статус": h["status"], "основание": h["reason_code"],
             "суть": h["summary"], "разрешение": h["authorization_reference"]}
            for h in history
        ],
        "чек_лист_обязательных_фактов": [
            {"field": c["field"], "подпись": c["label"], "правило": c["required_by"],
             "тип": c["kind"]}
            for c in checklist
        ],
        "история_диалога_по_делу": case.get("dialogue_tail", []),
    }
    return (
        f"Документы политики компании:\n\n{policies_text()}\n\n"
        "Данные обращения (JSON):\n" + json.dumps(bundle, ensure_ascii=False, indent=1)
    )


def extract_json(text: str) -> dict | None:
    text = text.strip()
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def lint_draft(draft: str) -> list[str]:
    low = (draft or "").lower()
    return [p for p in DRAFT_LINT_PATTERNS if re.search(p, low)]


#: Явные значения истинности, которые модель может написать словами.
_TRUE_WORDS = {"true", "да", "yes", "верно"}
_FALSE_WORDS = {"false", "нет", "no", "неверно", "не"}


def reconcile_flag(field: str, value: str, flag: bool | None) -> tuple[bool | None, str | None]:
    """Согласование flag со значением: модель иногда пишет flag=True при
    значении «нет/false» (путает «факт упомянут» со «значением факта»).
    При противоречии флаг обнуляется — сервер не принимает решение по нему."""
    lv = str(value or "").strip().lower()
    if flag is True and (lv in _FALSE_WORDS or lv.startswith("не ")):
        return None, f"flag=True противоречил значению «{value}» — флаг обнулён"
    if flag is False and lv in _TRUE_WORDS:
        return None, f"flag=False противоречил значению «{value}» — флаг обнулён"
    return flag, None


#: Допустимые ссылки на правила политики: id проверяется на принадлежность,
#: а не только на наличие (фидбек п. 11).
KNOWN_RULE_IDS = {f"P-{i}" for i in range(1, 7)} | {f"C-{i}" for i in range(1, 7)}


def sanitize_model_card(raw: dict, checklist: list[dict]) -> dict:
    """Оставляем от ответа модели только известные поля и допустимые значения.
    Защищена от мусорных элементов (null, не-словари) — неожиданный формат
    ответа не должен ронять запрос (фидбек п. 11)."""
    allowed_fields = {c["field"] for c in checklist}
    kind_by_field = {c["field"]: c["kind"] for c in checklist}
    flag_warnings: list[str] = []
    fact_sheet = []
    for f in raw.get("fact_sheet", []) or []:
        if not isinstance(f, dict):
            continue
        field = f.get("field")
        if field not in allowed_fields:
            continue
        flag = f.get("flag") if isinstance(f.get("flag"), bool) else None
        if kind_by_field.get(field) == "bool":
            flag, note = reconcile_flag(field, str(f.get("value", "")), flag)
            if note:
                flag_warnings.append(f"{field}: {note}")
        fact_sheet.append({
            "field": field,
            "value": str(f.get("value", ""))[:600],
            "flag": flag,
            "quote": (str(f.get("quote"))[:300] if f.get("quote") else None),
            "source": f.get("source") if f.get("source") in ("letter", "order", "history") else "letter",
            "state": f.get("state") if f.get("state") in ("provided", "missing", "contradictory") else "missing",
        })
    # Поля чек-листа, которых модель не вернула, достраиваем как missing.
    seen = {f["field"] for f in fact_sheet}
    for c in checklist:
        if c["field"] not in seen:
            fact_sheet.append({
                "field": c["field"], "value": "", "flag": None, "quote": None,
                "source": "letter", "state": "missing",
            })
    decision = raw.get("decision") or {}
    route = decision.get("route_proposed")
    if route not in guards.ROUTES:
        route = None
    flags = raw.get("flags") or {}
    reason_code = raw.get("reason_code")
    if reason_code not in guards.REASON_CODES:
        reason_code = "OTHER"
    rules = []
    for r in decision.get("rules_applied", []) or []:
        if isinstance(r, dict) and r.get("id") in KNOWN_RULE_IDS:
            rules.append({"id": str(r["id"])[:12], "outcome": str(r.get("outcome", ""))[:400]})
    questions = []
    for q in raw.get("questions_for_client", []) or []:
        if isinstance(q, dict) and q.get("field") in allowed_fields and q.get("question"):
            questions.append({"field": q["field"], "question": str(q["question"])[:400]})
    outputs = raw.get("outputs") or {}
    return {
        "flag_warnings": flag_warnings,
        "reason_code": reason_code,
        "flags": {
            "damage_claimed": flags.get("damage_claimed") is True,
            "external_action_requested": flags.get("external_action_requested") is True,
        },
        "fact_sheet": fact_sheet,
        "decision": {
            "route_proposed": route,
            "route_reason": str(decision.get("route_reason", ""))[:600] or None,
            "rules_applied": rules,
            "stop_reason": str(decision.get("stop_reason") or "")[:600] or None,
        },
        # Вопросы допускаем только по недостающим фактам (P-2) — сервер отсекает лишнее.
        "questions_for_client": [
            q for q in questions
            if next((f for f in fact_sheet if f["field"] == q["field"]), {}).get("state") == "missing"
        ],
        "outputs": {
            "draft_client": str(outputs.get("draft_client", ""))[:4000],
            "notes_manager": str(outputs.get("notes_manager", ""))[:4000],
        },
    }


def fallback_card(case_id: str, error: str) -> dict:
    """Карточка при недоступности/нечитаемости модели: безопасная передача менеджеру."""
    return {
        "reason_code": "OTHER",
        "flags": {"damage_claimed": False, "external_action_requested": False},
        "fact_sheet": [],
        "decision": {
            "route_proposed": None,
            "route_reason": None,
            "rules_applied": [],
            "stop_reason": f"модель недоступна или вернула нечитаемый ответ: {error}",
        },
        "questions_for_client": [],
        "outputs": {
            "draft_client": (
                "Добрый день! Мы получили ваше обращение и уже разбираемся в ситуации. "
                "Менеджер свяжется с вами в рамках приложения."
            ),
            "notes_manager": f"Автоматический разбор не выполнен: {error}. Требуется ручной разбор.",
        },
    }


def analyze_case(db, case_id: str) -> dict:
    """Полный прогон одного дела. Возвращает итоговую карточку (уже записанную в БД)."""
    conn = db.connect()
    case_row = db.get_case(conn, case_id)
    if case_row is None:
        raise ValueError(f"дело {case_id} не найдено")

    order_row = db.get_order(conn, case_row["order_number"])
    items = json.loads(order_row["items_json"])
    main_item = max(items, key=lambda i: i["price_rub"])
    history_rows = [dict(h) for h in db.get_history_for_order(conn, order_row["order_number"])]
    checklist = guards.required_checklist(main_item["category"])
    ok, dl = guards.in_time(case_row["opened_at"], order_row["delivered_at"])

    dialogue = db.list_messages(conn, case_id, "manager")
    tail = [
        {"role": m["role"], "текст": m["body"][:800]} for m in dialogue[-6:]
    ]

    case_dict = dict(case_row)
    case_dict["dialogue_tail"] = tail

    # Фидбек п. 9: без обоих документов политики запрос к модели запрещён.
    # Проверка стоит ДО try/fallback — это ошибка конфигурации, а не «модель
    # недоступна»: тихий fallback на пустой политике недопустим.
    if not policies_loaded():
        raise RuntimeError(
            "Политика не загружена: запрос к модели без полных текстов "
            "return-policy.md и category-rules.md запрещён (фидбек п. 9)."
        )

    started = time.monotonic()
    model_meta, fallback, card = {}, False, None
    try:
        user_payload = build_user_payload(
            case_dict, dict(order_row), items, history_rows, checklist,
            {"deadline": dl.isoformat(), "in_time": ok},
        )
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_payload},
        ]
        raw_text, model_meta = llm.chat(messages)
        model_card = extract_json(raw_text)
        if model_card is None:
            raise ValueError("в ответе модели нет JSON-объекта")
        # Санитизация внутри обработчика: неожиданный формат ответа модели
        # уводит дело в безопасный fallback, а не в 500 (фидбек п. 11).
        card = sanitize_model_card(model_card, checklist)
    except Exception as exc:  # noqa: BLE001 — любая ошибка уходит в безопасный fallback
        fallback = True
        card = fallback_card(case_id, str(exc)[:200])
        model_meta = {"model": llm.model_name() if llm.llm_configured() else "(не настроена)"}

    latency_ms = int((time.monotonic() - started) * 1000)

    # Серверные проверки и итоговый маршрут.
    route_validated, clamps, checks = guards.clamp_route(
        route_proposed=card["decision"]["route_proposed"],
        category=main_item["category"],
        price_rub=sum(i["price_rub"] * i.get("quantity", 1) for i in items),
        reason_code=card["reason_code"],
        fact_sheet=card["fact_sheet"],
        history_rows=history_rows,
        opened_at=case_row["opened_at"],
        delivered_at=order_row["delivered_at"],
        letter=case_row["letter"],
        model_flags=card["flags"],
    )

    # Правила серверных проверок добавляются к прочитанным моделью.
    for c in clamps:
        card["decision"]["rules_applied"] = [
            r for r in card["decision"]["rules_applied"] if r["id"] != c["rule"]
        ] + [{"id": c["rule"], "outcome": c["reason"]}]

    full_card = {
        "case_id": case_id,
        "intake": {
            "order_number": order_row["order_number"],
            "customer_name": order_row["customer_name"],
            "item": main_item["name"],
            "category": main_item["category"],
            "price_rub": main_item["price_rub"],
            "delivered_at": order_row["delivered_at"][:10],
            "history_refs": [h["record_id"] for h in history_rows],
            "policy_refs": sorted({c["required_by"] for c in checklist} | {r["id"] for r in card["decision"]["rules_applied"]}),
        },
        "model": card,
        "validation": {
            "route_proposed": card["decision"]["route_proposed"],
            "route_validated": route_validated,
            "clamps": clamps,
            "checks": checks,
            "fallback": fallback,
            "draft_lint_warnings": lint_draft(card["outputs"]["draft_client"]),
            "flag_warnings": card.get("flag_warnings", []),
            "latency_ms": latency_ms,
        },
    }

    run_no = 1 + (db.latest_analysis(conn, case_id) or {"run_no": 0})["run_no"]
    conn.execute(
        "INSERT INTO analysis_runs (case_id, run_no, created_at, route_proposed, route_validated,"
        " card_json, model_name, latency_ms, fallback) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            case_id, run_no, db.utcnow(), card["decision"]["route_proposed"], route_validated,
            json.dumps(full_card, ensure_ascii=False), model_meta.get("model"), latency_ms,
            int(fallback),
        ),
    )
    conn.execute(
        "UPDATE cases SET status = ?, updated_at = ? WHERE case_id = ?",
        ("ANALYZED", db.utcnow(), case_id),
    )
    conn.commit()

    db.journal_add(conn, "state_changed", case_id, {
        "из": "OPEN", "в": "ANALYZED", "причина": "анализ агента завершён, карточка готова",
    })

    db.journal_add(conn, "case_analyzed", case_id, {
        "данные": ["письмо", f"заказ {order_row['order_number']}",
                   f"история {[h['record_id'] for h in history_rows]}",
                   "policy/return-policy.md", "policy/category-rules.md"],
        "маршрут_модели": card["decision"]["route_proposed"],
        "маршрут_итог": route_validated,
        "клампы": clamps or "нет",
        "fallback": fallback,
    })
    journal.log_file("case_analyzed", {
        "case_id": case_id, "route_proposed": card["decision"]["route_proposed"],
        "route_validated": route_validated, "fallback": fallback,
        "latency_ms": latency_ms, "model": model_meta.get("model"),
    })
    return full_card
