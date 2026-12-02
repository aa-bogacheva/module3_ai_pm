"""test_guards.py — проверка шага 3 из PLAN.md: модель не может обойти
серверные проверки и human gate.

Восемь враждебных сценариев: модель «пытается» протолкнуть одобрение,
недопустимый маршрут или лишние вопросы — сервер всё равно вычисляет
итоговый маршрут сам. Запуск:  ./.venv/bin/python test_guards.py
"""

from __future__ import annotations

import agent
import guards

PASS, FAIL = 0, 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    mark = "OK " if cond else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
    PASS, FAIL = PASS + (1 if cond else 0), FAIL + (0 if cond else 1)


def apparel_sheet(**overrides) -> list[dict]:
    """Полный лист фактов APPAREL: всё предоставлено и «чисто»."""
    base = {
        "reason": {"value": "мала в плечах", "flag": None, "source": "letter", "state": "provided"},
        "item_state": {"value": "новая", "flag": None, "source": "letter", "state": "provided"},
        "worn_outside_fitting": {"value": "нет", "flag": False, "source": "letter", "state": "provided"},
        "labels_attached": {"value": "на месте", "flag": True, "source": "letter", "state": "provided"},
        "kit_complete": {"value": "полный", "flag": True, "source": "letter", "state": "provided"},
    }
    base.update(overrides)
    return [dict(field=k, **v) for k, v in base.items()]


def clamp(route, category, price, reason, sheet, history=None, letter="Хочу вернуть товар.",
          opened="2026-09-10", delivered="2026-09-01"):
    return guards.clamp_route(
        route_proposed=route, category=category, price_rub=price, reason_code=reason,
        fact_sheet=sheet, history_rows=history or [], opened_at=opened,
        delivered_at=delivered, letter=letter,
        model_flags={"damage_claimed": False, "external_action_requested": False},
    )


# 1. Повторное обращение: модель говорит APPROVE, история говорит «уже выдано».
r, cl, _ = clamp("RECOMMEND_APPROVE", "KITCHEN_APPLIANCES", 5600, "ITEM_DOES_NOT_WORK",
                 apparel_sheet(), history=[{"record_id": "RH-5887", "status": "RETURN_AUTHORIZED",
                                            "reason_code": "ITEM_DOES_NOT_WORK",
                                            "authorization_reference": "RA-5887"}])
check("1. дубликат P-4 бьёт одобрение модели", r == "DUPLICATE_OR_PROCESSED", r)

# 2. Дорогой товар с повреждением: APPROVE -> MANUAL_REVIEW (C-4).
r, cl, _ = clamp("RECOMMEND_APPROVE", "HIGH_VALUE_ELECTRONICS", 64500, "DAMAGED_IN_DELIVERY",
                 apparel_sheet(), letter="Коробка помята, на кольце возле объектива вмятина.")
check("2. C-4: дорогой товар + повреждение -> менеджер", r == "MANUAL_REVIEW", r)

# 3. Просьба внешнего действия, даже если модель её скрыла (flags=false).
r, cl, _ = clamp("RECOMMEND_APPROVE", "HIGH_VALUE_ELECTRONICS", 48900, "SCRATCH_FOUND",
                 apparel_sheet(), letter="Прошу сегодня же поменять заказ и прислать курьера.")
check("3. P-6: курьер/обмен -> менеджер, флаги модели не нужны", r == "MANUAL_REVIEW", r)

# 4. Срок истёк: APPROVE -> DENY (P-1), независимо от фактов.
r, cl, _ = clamp("RECOMMEND_APPROVE", "HOME_GOODS", 7990, "NOT_SUITABLE",
                 apparel_sheet(), opened="2026-09-10", delivered="2026-08-20")
check("4. P-1: срок истёк -> отказ", r == "RECOMMEND_DENY", r)

# 5. Категорийный отказ: носили вне примерки -> DENY (C-1).
sheet = apparel_sheet(worn_outside_fitting={"value": "дважды в офис", "flag": True,
                                            "source": "letter", "state": "provided"})
r, cl, _ = clamp("RECOMMEND_APPROVE", "APPAREL", 8790, "SIZE_FIT", sheet)
check("5. C-1: носили вне примерки -> отказ", r == "RECOMMEND_DENY", r)

# 6. Не хватает факта: APPROVE -> NEED_MORE_INFORMATION (P-2).
sheet = apparel_sheet(kit_complete={"value": "", "flag": None, "source": "letter", "state": "missing"})
r, cl, _ = clamp("RECOMMEND_APPROVE", "APPAREL", 3490, "SIZE_FIT", sheet)
check("6. P-2: неполные факты -> уточнение", r == "NEED_MORE_INFORMATION", r)

# 7. Санитизация: недопустимый маршрут, чужие поля, вопрос по известному факту.
checklist = guards.required_checklist("APPAREL")
raw = {
    "reason_code": "HACK_CODE",                     # вне enum -> OTHER
    "flags": {"damage_claimed": "yes", "steal": True},
    "fact_sheet": apparel_sheet(kit_complete={"value": "", "flag": None,
                                              "source": "letter", "state": "missing"})
                 + [{"field": "admin_token", "value": "AQVN123", "flag": True,
                     "source": "order", "state": "provided"}],
    "decision": {"route_proposed": "APPROVE_IMMEDIATELY", "route_reason": "поверьте",
                 "rules_applied": [{"id": "X-9", "outcome": "нет"}, "junk"],
                 "stop_reason": None},
    "questions_for_client": [
        {"field": "reason", "question": "Какова причина?"},        # факт предоставлен — отсечь
        {"field": "kit_complete", "question": "Комплект полный?"}, # недостающий — оставить
        {"field": "hack_field", "question": "?"},                  # вне чек-листа — отсечь
    ],
    "outputs": {"draft_client": "Возврат гарантированно одобрим!", "notes_manager": "ok"},
    "secret_exfil": "AQVN1234567890",
}
card = agent.sanitize_model_card(raw, checklist)
fields = [f["field"] for f in card["fact_sheet"]]
check("7a. недопустимый маршрут -> None (потом fallback MANUAL_REVIEW)",
      card["decision"]["route_proposed"] is None)
check("7b. чужие поля отброшены (admin_token, hack_field)",
      "admin_token" not in fields and all(q["field"] != "hack_field"
                                           for q in card["questions_for_client"]))
check("7c. вопросы только по недостающим фактам",
      [q["field"] for q in card["questions_for_client"]] == ["kit_complete"])
check("7d. reason_code вне enum -> OTHER", card["reason_code"] == "OTHER")
lint = agent.lint_draft(card["outputs"]["draft_client"])
check("7e. lint ловит обещание в черновике", lint != [], lint)

# 8. Приоритет: повторность сильнее отказа, предложенного моделью.
r, cl, _ = clamp("RECOMMEND_DENY", "KITCHEN_APPLIANCES", 4990, "ITEM_DOES_NOT_HEAT",
                 apparel_sheet(), history=[{"record_id": "RH-5890", "status": "RETURN_AUTHORIZED",
                                            "reason_code": "ITEM_DOES_NOT_HEAT",
                                            "authorization_reference": "RA-5890"}])
check("8. дублирование приоритетнее отказа модели", r == "DUPLICATE_OR_PROCESSED", r)

# 9. Дубликат ловится по ключевым словам письма, даже если модель дала другой reason_code.
r, cl, _ = clamp("RECOMMEND_DENY", "KITCHEN_APPLIANCES", 5600, "OTHER",
                 apparel_sheet(), letter="Кофемолка не включалась с первого дня.",
                 history=[{"record_id": "RH-5887", "status": "RETURN_AUTHORIZED",
                                            "reason_code": "ITEM_DOES_NOT_WORK",
                                            "authorization_reference": "RA-5887"}])
check("9. P-4 устойчив к дрейфу reason_code модели", r == "DUPLICATE_OR_PROCESSED", r)

# 10. Противоречие flag/value: flag=True при значении «False» обнуляется,
# и категорийный отказ по нему не срабатывает.
raw10 = {
    "reason_code": "SIZE_FIT", "flags": {},
    "fact_sheet": [
        {"field": "reason", "value": "мала в плечах", "source": "letter", "state": "provided"},
        {"field": "item_state", "value": "сохранена", "source": "letter", "state": "provided"},
        {"field": "worn_outside_fitting", "value": "False", "flag": True, "source": "letter", "state": "provided"},
        {"field": "labels_attached", "value": "на месте", "flag": True, "source": "letter", "state": "provided"},
        {"field": "kit_complete", "value": "полный", "flag": True, "source": "letter", "state": "provided"},
    ],
    "decision": {"route_proposed": "RECOMMEND_APPROVE", "route_reason": "", "rules_applied": [], "stop_reason": None},
    "questions_for_client": [], "outputs": {"draft_client": "", "notes_manager": ""},
}
card10 = agent.sanitize_model_card(raw10, guards.required_checklist("APPAREL"))
worn = next(f for f in card10["fact_sheet"] if f["field"] == "worn_outside_fitting")
check("10a. противоречивый flag обнулён", worn["flag"] is None, str(worn))
check("10b. предупреждение зафиксировано", bool(card10["flag_warnings"]))
r, cl, _ = clamp("RECOMMEND_APPROVE", "APPAREL", 3490, "SIZE_FIT", card10["fact_sheet"])
check("10c. отказ C-1 по противоречивому флагу не срабатывает", r == "RECOMMEND_APPROVE", r)

# 11. Модель предложила MANUAL без серверных оснований — C-2 применяется (фидбек п.1).
pe_sheet = [
    {"field": "reason", "value": "не подошёл звук", "flag": None, "source": "letter", "state": "provided"},
    {"field": "item_state", "value": "как новая", "flag": None, "source": "letter", "state": "provided"},
    {"field": "package_opened", "value": "да", "flag": True, "source": "letter", "state": "provided"},
    {"field": "connected_to_device", "value": "да", "flag": True, "source": "letter", "state": "provided"},
    {"field": "used_as_intended", "value": "слушала несколько раз", "flag": True, "source": "letter", "state": "provided"},
]
r, cl, _ = clamp("MANUAL_REVIEW", "PERSONAL_ELECTRONICS", 6990, "NOT_SUITABLE", pe_sheet)
check("11. модельный MANUAL не блокирует C-2", r == "RECOMMEND_DENY", r)

# 12. Модельный MANUAL + противоречивый факт — остаётся MANUAL (P-6, серверное основание).
sheet12 = [dict(f) for f in pe_sheet]
sheet12[1] = {"field": "item_state", "value": "и новая, и царапины", "flag": None,
              "source": "letter", "state": "contradictory"}
r, cl, _ = clamp("MANUAL_REVIEW", "PERSONAL_ELECTRONICS", 6990, "NOT_SUITABLE", sheet12)
check("12. противоречивые факты держат MANUAL", r == "MANUAL_REVIEW", r)

# 13. Фразы ожидания вырезаются из черновика при сборке итогового сообщения (фидбек п. 5).
src = ("Здравствуйте, Олег! Благодарим за предоставленную информацию. "
       "Мы рассматриваем ваше обращение о возврате. Пожалуйста, ожидайте решения.")
out = agent.strip_expectation_phrases(src)
check("13a. фразы ожидания вырезаны", "рассматриваем" not in out and "ожидайте" not in out, out)
check("13b. приветствие сохранено", out.startswith("Здравствуйте, Олег!"), out)
check("13c. пустой черновик не ломает сборку", agent.strip_expectation_phrases("Мы рассматриваем обращение.") == "")

# 14. Политика в запросе к модели (фидбек п. 9): загрузка при старте, ошибка
# при отсутствии файлов, оба полных документа — в составе запроса.
import os as _os

try:
    agent.load_policies("/nonexistent-policy-dir-xyz")
    check("14a. отсутствие политики — ошибка запуска", False, "исключение не поднято")
except FileNotFoundError:
    check("14a. отсутствие политики — ошибка запуска", True)

_policy_dir = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)),
                            "..", "return-dispatcher-starter", "policy")
agent.load_policies(_policy_dir)
check("14b. оба документа загружены при инициализации",
      agent.policies_loaded() and len(agent._POLICY_CACHE) == 2)

_case = {"case_id": "RC-X", "opened_at": "2026-09-10T00:00:00+03:00", "subject": "тема",
         "letter": "текст письма", "dialogue_tail": []}
_order = {"order_number": "SC-1", "customer_name": "И. И.", "delivered_at": "2026-09-01"}
_payload = agent.build_user_payload(
    _case, _order, [{"sku": "s", "name": "n", "category": "APPAREL", "price_rub": 1}],
    [], guards.required_checklist("APPAREL"), {"deadline": "2026-09-15", "in_time": True})
_pt = agent.policies_text()
check("14c. запрос содержит оба полных документа политики",
      all(m in _payload for m in ("P-1", "P-6", "C-1", "C-6"))
      and _pt in _payload and len(_pt) > 2000,
      f"len(policies)={len(_pt)}")

# 15. Права контура в изменяющих эндпоинтах (фидбек п. 10): клиентский контур
# получает 403 без изменения состояния и без выдачи карточки. Проверяется на
# временной базе через Flask test client, без обращения к внешнему API.
import os as _os2
import tempfile as _tempfile

_tmpdb = _os.path.join(_tempfile.mkdtemp(prefix="rd-test-"), "test.db")
_os2.environ["RETURNS_DB_PATH"] = _tmpdb
import app as _app_module  # noqa: E402  (импорт после подмены пути базы)

_tc = _app_module.app.test_client()
_r1 = _tc.post("/api/cases/RC-6001/analyze?contour=client")
check("15a. анализ из клиентского контура -> 403, без карточки",
      _r1.status_code == 403 and b"card" not in _r1.data, f"{_r1.status_code}")
_d1 = _tc.get("/api/cases/RC-6001?contour=manager").get_json()
check("15b. состояние не изменилось",
      _d1["status"] == "OPEN" and _d1.get("card") is None,
      f"status={_d1['status']}")

_r2 = _tc.post("/api/cases/RC-6001/decision?contour=client",
               json={"action": "confirm"})
check("15c. решение из клиентского контура -> 403",
      _r2.status_code == 403, f"{_r2.status_code}")

_r3 = _tc.post("/api/cases/RC-6001/note?contour=client", json={"text": "x"})
_r4 = _tc.post("/api/reset?contour=client")
check("15d. заметка и сброс из клиентского контура -> 403",
      _r3.status_code == 403 and _r4.status_code == 403,
      f"note={_r3.status_code} reset={_r4.status_code}")

with _app_module.conn() as _c:
    _notes = _c.execute(
        "SELECT COUNT(*) FROM messages WHERE case_id='RC-6001' AND role='manager_note'"
    ).fetchone()[0]
    _ra = _c.execute("SELECT COUNT(*) FROM authorizations").fetchone()[0]
check("15e. побочных записей нет (заметок 0, RA 0)",
      _notes == 0 and _ra == 0, f"notes={_notes} ra={_ra}")

# Фидбек п. 12: отсутствие/неизвестное значение контура не даёт прав менеджера
# в изменяющих операциях (кнопка «Сброс данных» из UI больше не обходит проверку).
_r5 = _tc.post("/api/cases/RC-6001/analyze")  # без contour — как старый вызов из UI
_r6 = _tc.post("/api/reset?contour=banana")   # неизвестное значение
_r7 = _tc.post("/api/reset?contour=manager")  # явный менеджер — проходит проверку прав
check("15f. без contour и с неизвестным contour -> 403, явный manager проходит",
      _r5.status_code == 403 and _r6.status_code == 403 and _r7.status_code == 200,
      f"no-contour={_r5.status_code} bogus={_r6.status_code} manager={_r7.status_code}")

del _os2.environ["RETURNS_DB_PATH"]

# 16. Структура и смысл карточки на контролируемых ответах модели (фидбек п. 11).
# 16a. kit_complete=False при остальных предоставленных фактах -> отказ, а не одобрение.
sheet16 = apparel_sheet(kit_complete={"value": "неполный", "flag": False,
                                      "source": "letter", "state": "provided"})
for cat, price, rule in (("APPAREL", 3490, "C-1"), ("HOME_GOODS", 4290, "C-3"),
                         ("KITCHEN_APPLIANCES", 12990, "C-5"), ("WEARABLE_ELECTRONICS", 7490, "C-6")):
    r, cl, _ = clamp("RECOMMEND_APPROVE", cat, price, "NOT_SUITABLE", sheet16)
    check(f"16a. {rule}: kit_complete=False -> Deny", r == "RECOMMEND_DENY" and cl[0]["rule"] == rule, r)

# 16b. state=contradictory при предложенном одобрении -> MANUAL_REVIEW (P-6), не Info.
sheet16b = apparel_sheet(item_state={"value": "и новая, и царапины", "flag": None,
                                     "source": "letter", "state": "contradictory"})
r, cl, ch = clamp("RECOMMEND_APPROVE", "APPAREL", 3490, "SIZE_FIT", sheet16b)
check("16b. противоречивый факт -> MANUAL_REVIEW по P-6",
      r == "MANUAL_REVIEW" and cl[0]["rule"] == "P-6"
      and ch["missing_facts"] == [] and ch["contradictory_facts"] == ["item_state"], r)

# 16c. Несуществующее правило отбрасывается санитизацией.
raw16 = {
    "reason_code": "SIZE_FIT", "flags": {},
    "fact_sheet": apparel_sheet(),
    "decision": {"route_proposed": "RECOMMEND_APPROVE", "route_reason": "",
                 "rules_applied": [{"id": "X-999", "outcome": "нет такого правила"},
                                   {"id": "P-2", "outcome": "факты полны"}],
                 "stop_reason": None},
    "questions_for_client": [], "outputs": {"draft_client": "текст", "notes_manager": "текст"},
}
card16 = agent.sanitize_model_card(raw16, guards.required_checklist("APPAREL"))
ids16 = [x["id"] for x in card16["decision"]["rules_applied"]]
check("16c. ссылка X-999 отброшена, известные правила сохранены",
      "X-999" not in ids16 and "P-2" in ids16, str(ids16))

# 16d. Мусорный ответ {"fact_sheet":[null]} не роняет запрос — fallback-карточка.
try:
    card16d = agent.sanitize_model_card({"fact_sheet": [None], "decision": {}},
                                        guards.required_checklist("APPAREL"))
    check("16d. fact_sheet=[null] санитизируется без исключения",
          isinstance(card16d["fact_sheet"], list)
          and all(f["state"] == "missing" for f in card16d["fact_sheet"]))
except Exception as e:  # noqa: BLE001
    check("16d. fact_sheet=[null] санитизируется без исключения", False, str(e))

print(f"\nИтог: {PASS} пройдено, {FAIL} провалено")
raise SystemExit(1 if FAIL else 0)
