"""app.py — Flask-сервер учебного проекта «Клевер Маркет: диспетчер возвратов».

Инварианты (см. spec.md):
  - состояние дел меняют только менеджерские эндпоинты (human gate);
  - разрешение на возврат создаётся ТОЛЬКО когда менеджер подтвердил
    маршрут RECOMMEND_APPROVE, прошедший серверную валидацию;
  - клиентский контур не получает рекомендацию и заметки менеджера
    до решения менеджера (фильтрация на сервере, а не в браузере);
  - никаких внешних действий, кроме вызова LLM-API для разбора текста.
"""

from __future__ import annotations

import json
import os

from flask import Flask, jsonify, render_template, request

import agent
import db
import guards
import journal
import llm

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STARTER_DIR = os.environ.get(
    "STARTER_DIR", os.path.join(os.path.dirname(APP_DIR), "return-dispatcher-starter")
)

app = Flask(__name__)


def conn():
    return db.connect()


def ensure_data() -> None:
    """Инициализация схемы, автосев стартовых данных и загрузка политики.
    Отсутствие документов политики — ошибка запуска (фидбек п. 9)."""
    agent.load_policies(os.path.join(STARTER_DIR, "policy"))
    journal.log_file("app_start", {
        "policies": {n: len(t) for n, t in agent._POLICY_CACHE.items()},
    })
    with conn() as c:
        db.init_schema(c)
        n = c.execute("SELECT COUNT(*) AS n FROM cases").fetchone()["n"]
        if n == 0:
            stats = db.import_starter(c, STARTER_DIR)
            journal.log_file("import_reset", {"source": STARTER_DIR, **stats})
            db.journal_add(c, "import_reset", None, {"источник": "стартовые данные", **stats})


# --------------------------------------------------------------------------
# Сериализация (контурная фильтрация — на сервере)
# --------------------------------------------------------------------------

def _order_info(c, order_number: str) -> dict | None:
    o = db.get_order(c, order_number)
    if not o:
        return None
    items = json.loads(o["items_json"])
    main = max(items, key=lambda i: i["price_rub"])
    return {
        "order_number": o["order_number"],
        "customer_name": o["customer_name"],
        "delivered_at": o["delivered_at"][:10],
        "delivery_city": o["delivery_city"],
        "items": items,
        "main_item": main["name"],
        "category": main["category"],
        "price_rub": main["price_rub"],
    }


def _latest_card(c, case_id: str) -> dict | None:
    row = db.latest_analysis(c, case_id)
    return json.loads(row["card_json"]) if row else None


def case_brief(c, row, contour: str = "manager") -> dict:
    info = _order_info(c, row["order_number"])
    brief = {
        "case_id": row["case_id"],
        "status": row["status"],
        "opened_at": row["opened_at"],
        "sender_name": row["sender_name"],
        "subject": row["subject"],
        "order_number": row["order_number"],
        "item": info["main_item"] if info else None,
    }
    # Маршрут — только менеджерскому контуру: фильтрация на сервере (фидбек п. 2).
    if contour == "manager":
        card = _latest_card(c, row["case_id"])
        brief["route"] = card["validation"]["route_validated"] if card else None
    return brief


def case_detail(c, row, contour: str) -> dict:
    case_id = row["case_id"]
    info = _order_info(c, row["order_number"])
    history = [dict(h) for h in db.get_history_for_order(c, row["order_number"])]
    decision = db.last_decision(c, case_id)
    ra = c.execute(
        "SELECT * FROM authorizations WHERE case_id = ?", (case_id,)
    ).fetchone()

    base = {
        "case_id": case_id,
        "status": row["status"],
        "status_label": db.STATUSES.get(row["status"], row["status"]),
        "opened_at": row["opened_at"],
        "channel": row["channel"],
        "sender_name": row["sender_name"],
        "subject": row["subject"],
        "letter": row["letter"],
        "order": info,
        "history": history,
        "messages": [
            {"role": m["role"], "body": m["body"], "created_at": m["created_at"]}
            for m in db.list_messages(c, case_id, contour)
        ],
    }

    if contour == "client":
        # Клиентский контур: без карточки агента, без рекомендации и заметок.
        decided = decision is not None
        return {
            **base,
            "decided": decided,
            "final_status": row["status"],
            "authorization": dict(ra) if ra else None,
        }

    card = _latest_card(c, case_id)
    return {
        **base,
        "card": card,
        "decision": dict(decision) if decision else None,
        "authorization": dict(ra) if ra else None,
        "routes": guards.ROUTES,
        "statuses": db.STATUSES,
    }


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------

def contour_of() -> str:
    """Учебный контур из запроса; по умолчанию (параметр не передан) — менеджер."""
    c = request.args.get("contour", "manager")
    return c if c in ("client", "manager") else "manager"


def require_manager():
    """Права контура в изменяющих эндпоинтах (фидбек п. 10 и 12): клиентский
    контур не может запускать анализ, принимать решения, писать заметки и
    сбрасывать данные. Для изменяющих операций требуется ЯВНЫЙ contour=manager:
    отсутствие или неизвестное значение прав менеджера не даёт. 403 до любого
    изменения состояния."""
    if request.args.get("contour") != "manager":
        return jsonify({
            "error": "Действие доступно только менеджерскому контуру; "
                     "передайте contour=manager"
        }), 403
    return None

@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/meta")
def api_meta():
    return jsonify({
        "model_configured": llm.llm_configured(),
        "model_name": llm.model_name() if llm.llm_configured() else None,
        "statuses": db.STATUSES,
        "routes": guards.ROUTES,
    })


@app.get("/api/cases")
def api_cases():
    contour = request.args.get("contour", "manager")
    if contour not in ("client", "manager"):
        contour = "manager"
    with conn() as c:
        rows = db.list_cases(c)
        return jsonify({"cases": [case_brief(c, r, contour) for r in rows]})


@app.get("/api/cases/<case_id>")
def api_case(case_id: str):
    contour = request.args.get("contour", "manager")
    if contour not in ("client", "manager"):
        contour = "manager"
    with conn() as c:
        row = db.get_case(c, case_id)
        if row is None:
            return jsonify({"error": "дело не найдено"}), 404
        return jsonify(case_detail(c, row, contour))


@app.post("/api/cases/<case_id>/analyze")
def api_analyze(case_id: str):
    denied = require_manager()
    if denied:
        return denied
    with conn() as c:
        row = db.get_case(c, case_id)
        if row is None:
            return jsonify({"error": "дело не найдено"}), 404
        if row["status"] not in ("OPEN",):
            return jsonify({"error": f"анализ возможен только для дела в статусе OPEN"}), 409
    card = agent.analyze_case(db, case_id)
    return jsonify({"ok": True, "route": card["validation"]["route_validated"], "card": card})


@app.post("/api/cases/<case_id>/reply")
def api_reply(case_id: str):
    """Клиентский контур: ответ на вопросы. Возвращает дело на переанализ."""
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()
    if not text:
        return jsonify({"error": "пустой ответ"}), 400
    with conn() as c:
        row = db.get_case(c, case_id)
        if row is None:
            return jsonify({"error": "дело не найдено"}), 404
        if row["status"] != "WAIT_CLIENT":
            return jsonify({"error": "дело не ждёт ответа клиента"}), 409
        db.add_message(c, case_id, "client_reply", text, visibility="both")
        c.execute(
            "UPDATE cases SET status = 'OPEN', updated_at = ? WHERE case_id = ?",
            (db.utcnow(), case_id),
        )
        c.commit()
        db.journal_add(c, "state_changed", case_id, {
            "из": "WAIT_CLIENT", "в": "OPEN", "причина": "получен ответ клиента, дело готово к повторному анализу",
        })
        db.journal_add(c, "client_reply", case_id, {"длина_ответа": len(text)})
        journal.log_file("client_reply", {"case_id": case_id, "chars": len(text)})
    return jsonify({"ok": True})


@app.post("/api/cases/<case_id>/note")
def api_note(case_id: str):
    """Менеджерская заметка до принятия решения."""
    denied = require_manager()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()
    if not text:
        return jsonify({"error": "пустая заметка"}), 400
    with conn() as c:
        row = db.get_case(c, case_id)
        if row is None:
            return jsonify({"error": "дело не найдено"}), 404
        db.add_message(c, case_id, "manager_note", text, visibility="manager")
        db.journal_add(c, "manager_note", case_id, {"символов": len(text)})
    return jsonify({"ok": True})


@app.post("/api/cases/<case_id>/decision")
def api_decision(case_id: str):
    """Human gate: единственная точка, где закрываются дела и создаются разрешения."""
    denied = require_manager()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    action = body.get("action")
    chosen_route = body.get("chosen_route")
    note = (body.get("note") or "").strip()
    draft_override = (body.get("draft_override") or "").strip()

    if action not in ("confirm", "override"):
        return jsonify({"error": "action должен быть confirm или override"}), 400
    if action == "override" and chosen_route not in guards.ROUTES:
        return jsonify({"error": "при override укажите chosen_route из допустимых"}), 400
    # MANUAL_REVIEW — не итоговое решение, а передача дела менеджеру:
    # выбрать его результатом override нельзя (фидбек п. 4).
    if action == "override" and chosen_route == "MANUAL_REVIEW":
        return jsonify({
            "error": "MANUAL_REVIEW не является итоговым решением; при override выберите "
                     "RECOMMEND_APPROVE, RECOMMEND_DENY, DUPLICATE_OR_PROCESSED "
                     "или NEED_MORE_INFORMATION (запросить уточнение)"
        }), 400

    with conn() as c:
        row = db.get_case(c, case_id)
        if row is None:
            return jsonify({"error": "дело не найдено"}), 404
        if row["status"] != "ANALYZED":
            return jsonify({"error": "решение возможно только после анализа (статус ANALYZED)"}), 409

        card = _latest_card(c, case_id)
        route_validated = card["validation"]["route_validated"]
        draft = draft_override or card["model"]["outputs"]["draft_client"]
        model_card = card["model"]

        # --- запрос уточнения: подтверждение INFO или override менеджера на INFO ---
        requested_route = route_validated if action == "confirm" else chosen_route
        if requested_route == "NEED_MORE_INFORMATION":
            questions = model_card.get("questions_for_client") or []
            # Фидбек п. 5: уточнение не должно уходить без вопросов.
            if not questions and "?" not in draft:
                return jsonify({
                    "error": "Нечего уточнять: в карточке нет вопросов, и в черновике "
                             "их тоже нет. Выберите итоговое решение (approve/deny/duplicate) "
                             "или впишите вопрос в черновик перед отправкой."
                }), 400
            q_lines = "\n".join(
                f"{i + 1}. {q['question']}" for i, q in enumerate(questions)
            )
            message = draft if draft.strip() else "Добрый день!"
            if q_lines:
                message += "\n\n" + q_lines
            # Сообщение, решение и статус — одной транзакцией, без промежуточных
            # коммитов (фидбек п. 4).
            c.execute(
                "INSERT INTO messages (case_id, role, visibility, body, created_at)"
                " VALUES (?,?,?,?,?)",
                (case_id, "question_sent", "both", message, db.utcnow()),
            )
            c.execute(
                "UPDATE cases SET status = 'WAIT_CLIENT', updated_at = ? WHERE case_id = ?",
                (db.utcnow(), case_id),
            )
            c.execute(
                "INSERT INTO decisions (case_id, action, chosen_route, note, draft_sent,"
                " created_at) VALUES (?,?,?,?,?,?)",
                (case_id, action, "NEED_MORE_INFORMATION", note or None, message, db.utcnow()),
            )
            c.commit()
            db.journal_add(c, "state_changed", case_id, {
                "из": "ANALYZED", "в": "WAIT_CLIENT", "причина": "отправлены вопросы клиенту",
                "вопросов": len(questions),
            })
            db.journal_add(c, "manager_decision", case_id, {
                "action": action, "маршрут": "NEED_MORE_INFORMATION",
                "разрешение": None, "вопросов_отправлено": len(questions),
            })
            journal.log_file("manager_decision", {
                "case_id": case_id, "action": action, "route": "NEED_MORE_INFORMATION",
                "questions_sent": len(questions),
            })
            return jsonify({"ok": True, "status": "WAIT_CLIENT"})

        # --- терминальные маршруты ---
        final_route = route_validated if action == "confirm" else chosen_route

        if action == "confirm" and route_validated == "MANUAL_REVIEW":
            return jsonify({
                "error": "для MANUAL_REVIEW менеджер принимает решение сам: "
                         "укажите chosen_route (RECOMMEND_APPROVE или RECOMMEND_DENY) с action=override"
            }), 400

        ra_ref: str | None = None
        ra_note = None
        # Разрешение создаётся ТОЛЬКО для подтверждённого маршрута RECOMMEND_APPROVE.
        if final_route == "RECOMMEND_APPROVE":
            if action == "confirm" and route_validated == "RECOMMEND_APPROVE":
                ra_ref = "RA-" + case_id.split("-")[1]
                c.execute(
                    "INSERT INTO authorizations VALUES (?,?,?,?,?)",
                    (ra_ref, case_id, row["order_number"], "manager", db.utcnow()),
                )
            else:
                ra_note = (
                    "решение менеджера зафиксировано; учебное разрешение не создано, "
                    "потому что маршрут агента не был подтверждённым RECOMMEND_APPROVE"
                )

        # Итоговое сообщение, решение и статус пишем одной транзакцией:
        # сначала вычисляем всё, что может упасть, потом записи, в конце commit.
        if final_route == "RECOMMEND_APPROVE":
            outcome = (
                f"Возврат подтверждён менеджером. Учебное разрешение: {ra_ref}."
                if ra_ref else
                # Одобрение по решению менеджера (override): учебное разрешение
                # не создаётся — объясняем клиенту следующий шаг (фидбек п. 8).
                "Возврат одобрен решением менеджера. Учебное разрешение по этому "
                "обращению не оформляется автоматически: менеджер отдельно направит "
                "вам его номер следующим сообщением."
            )
        elif final_route == "RECOMMEND_DENY":
            outcome = "Менеджер рассмотрел обращение: в возврате отказано."
        else:  # DUPLICATE_OR_PROCESSED — третий и последний терминальный маршрут
            dup = card["validation"]["checks"].get("duplicate")
            outcome = (
                f"Обращение закрыто как повторное: по этому основанию уже выдано разрешение. "
                f"Действующая запись истории: {dup}." if dup else
                "Обращение закрыто как повторное."
            )
        new_status = {
            "RECOMMEND_APPROVE": "CLOSED_APPROVED",
            "RECOMMEND_DENY": "CLOSED_DENIED",
            "DUPLICATE_OR_PROCESSED": "CLOSED_DUPLICATE",
        }[final_route]

        clean_draft = agent.strip_expectation_phrases(draft).rstrip()
        outcome_body = (clean_draft + "\n\n" if clean_draft else "") + outcome
        c.execute(
            "INSERT INTO messages (case_id, role, visibility, body, created_at)"
            " VALUES (?,?,?,?,?)",
            (case_id, "outcome", "both", outcome_body, db.utcnow()),
        )
        c.execute(
            "INSERT INTO decisions (case_id, action, chosen_route, note, draft_sent,"
            " ra_reference, created_at) VALUES (?,?,?,?,?,?,?)",
            (case_id, action, final_route, note or None, draft, ra_ref, db.utcnow()),
        )
        c.execute(
            "UPDATE cases SET status = ?, updated_at = ? WHERE case_id = ?",
            (new_status, db.utcnow(), case_id),
        )
        c.commit()

        db.journal_add(c, "state_changed", case_id, {
            "из": "ANALYZED", "в": new_status, "причина": "решение менеджера",
        })
        db.journal_add(c, "manager_decision", case_id, {
            "action": action, "маршрут": final_route, "разрешение": ra_ref,
            "примечание": note or None, "без_разрешения_потому_что": ra_note,
        })
        journal.log_file("manager_decision", {
            "case_id": case_id, "action": action, "route": final_route,
            "ra": ra_ref, "ra_note": ra_note,
        })
        return jsonify({"ok": True, "status": new_status, "ra": ra_ref, "ra_note": ra_note})


@app.post("/api/reset")
def api_reset():
    denied = require_manager()
    if denied:
        return denied
    with conn() as c:
        stats = db.import_starter(c, STARTER_DIR)
        db.journal_add(c, "import_reset", None, {"источник": "сброс через API", **stats})
    journal.log_file("import_reset", {"via": "api", **stats})
    return jsonify({"ok": True, **stats})


@app.get("/api/journal")
def api_journal():
    if request.args.get("contour", "manager") != "manager":
        return jsonify({"error": "журнал доступен только менеджерскому контуру"}), 403
    limit = min(int(request.args.get("limit", 50)), 200)
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM journal ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return jsonify({"entries": [dict(r) for r in rows]})


@app.get("/api/health")
def api_health():
    with conn() as c:
        n = c.execute("SELECT COUNT(*) AS n FROM cases").fetchone()["n"]
        ra = c.execute("SELECT COUNT(*) AS n FROM authorizations").fetchone()["n"]
    return jsonify({
        "cases": n,
        "authorizations": ra,
        "model_configured": llm.llm_configured(),
        "journal_file": journal.LOG_FILE,
    })


ensure_data()

if __name__ == "__main__":
    print("== Клевер Маркет: диспетчер возвратов ==")
    print("Модель настроена:", llm.llm_configured())
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5010)), debug=False)
