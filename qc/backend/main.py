"""Quality-control backend with optional local demo storage.

Запуск:  uvicorn main:app --reload  (из папки backend)
"""

import hashlib
import hmac
import json
import os
import time
import urllib.parse
from datetime import date as date_cls

import base64

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from adapter import Dispatcher, make_event
from bitrix import Bitrix, BitrixError

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROUNDS_DIR = os.environ.get("QC_ROUNDS_DIR", os.path.join(BASE, "data", "rounds"))

with open(os.path.join(BASE, "config", "checklist.json")) as f:
    CHECKLIST = json.load(f)
with open(os.path.join(BASE, "config", "bitrix_ids.json")) as f:
    BITRIX_IDS = json.load(f)

app = FastAPI(title="PRIDE QC Demo")
bx = Bitrix()
dispatcher = Dispatcher()

# ---------- Авторизация (Telegram Mini App, включается при деплое) ----------

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ALLOWED_IDS = {s.strip() for s in os.environ.get("TELEGRAM_ALLOWED_IDS", "").split(",") if s.strip()}

# Временная защита паролем на время, пока не подключён Telegram-бот.
# QC_BASIC_AUTH="логин:пароль" в .env включает HTTP Basic Auth на всё приложение.
BASIC_AUTH = os.environ.get("QC_BASIC_AUTH", "")


@app.middleware("http")
async def basic_auth_middleware(request: Request, call_next):
    # Статика открыта (Telegram-вебвью не умеет Basic Auth и получал пустой
    # экран). Защищаются только /api/*: либо Basic (браузер), либо initData
    # из Telegram — его по-настоящему проверит check_auth.
    if BASIC_AUTH and request.url.path.startswith("/api") \
            and not request.headers.get("X-Telegram-Init-Data"):
        header = request.headers.get("Authorization", "")
        supplied = ""
        if header.startswith("Basic "):
            try:
                supplied = base64.b64decode(header[6:]).decode("utf-8")
            except Exception:
                supplied = ""
        if not hmac.compare_digest(supplied, BASIC_AUTH):
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="PRIDE QC"'})
    return await call_next(request)


def check_auth(request: Request) -> None:
    """Без BOT_TOKEN работаем в открытом dev-режиме (локальный запуск).
    С токеном — проверяем подпись initData и белый список Telegram ID.
    Валидный Basic Auth (уже проверен middleware) принимается как
    альтернатива — для доступа из обычного браузера по паролю."""
    if BASIC_AUTH and request.headers.get("Authorization", "").startswith("Basic "):
        return
    if not BOT_TOKEN:
        return
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    if not init_data:
        raise HTTPException(401, "нет initData")
    pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True)
    data = dict(pairs)
    their_hash = data.pop("hash", "")
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()

    def calc(d):
        s = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
        return hmac.new(secret, s.encode(), hashlib.sha256).hexdigest()

    # поле signature (Bot API 8.0) в подпись hash не входит — проверяем оба варианта
    without_sig = {k: v for k, v in data.items() if k != "signature"}
    if not (hmac.compare_digest(calc(data), their_hash)
            or hmac.compare_digest(calc(without_sig), their_hash)):
        raise HTTPException(401, "подпись initData неверна")
    try:
        user_id = str(json.loads(data.get("user", "{}")).get("id", ""))
    except json.JSONDecodeError:
        user_id = ""
    if ALLOWED_IDS and user_id not in ALLOWED_IDS:
        raise HTTPException(403, "пользователь не в белом списке")


# ---------- Справочники ----------

@app.get("/api/health")
def health():
    return {"ok": True, "demo": os.environ.get("DEMO_MODE", "1") == "1"}

@app.get("/api/checklist")
def get_checklist(request: Request):
    check_auth(request)
    out = json.loads(json.dumps(CHECKLIST))
    for ws in out["workshops"]:
        ws["roster_size"] = len(roster_of(ws.get("dept_id")))
    return out


_users_cache: dict = {"at": 0.0, "items": []}


def get_users() -> list[dict]:
    if time.time() - _users_cache["at"] > 600:
        raw = bx.call_all("user.get", {"filter": {"ACTIVE": True}, "sort": "LAST_NAME"})
        _users_cache["items"] = [
            {
                "id": int(u["ID"]),
                "name": f"{u.get('LAST_NAME', '') or ''} {u.get('NAME', '') or ''}".strip(),
                "position": u.get("WORK_POSITION") or "",
                "departments": [int(d) for d in (u.get("UF_DEPARTMENT") or [])],
            }
            for u in raw
        ]
        _users_cache["at"] = time.time()
    return _users_cache["items"]


def roster_of(dept_id: int | None) -> list[dict]:
    if not dept_id:
        return []
    return [u for u in get_users() if dept_id in u["departments"]]


@app.get("/api/employees")
def get_employees(request: Request):
    check_auth(request)
    return get_users()


# ---------- Приём обхода ----------

# Уведомления после обхода. QC_NOTIFY=1 + QC_NOTIFY_TG_CHAT_IDS — сводка
# сообщением от Telegram-бота. QC_NOTIFY_B24=1 — сводка руководителю
# производства в мессенджер Битрикса; QC_NOTIFY_HEADS=1 — руководителям цехов
# в Битрикс (по решению от 24.08 не включаем). В dev-режиме всё выключено.
NOTIFY = os.environ.get("QC_NOTIFY", "") == "1"
NOTIFY_HEADS = os.environ.get("QC_NOTIFY_HEADS", "") == "1"
NOTIFY_B24 = os.environ.get("QC_NOTIFY_B24", "") == "1"
NOTIFY_TG_CHATS = [s.strip() for s in os.environ.get("QC_NOTIFY_TG_CHAT_IDS", "").split(",") if s.strip()]


def tg_send(chat_id: str, text: str) -> None:
    import urllib.request as _rq
    data = json.dumps({"chat_id": chat_id, "text": text}).encode()
    req = _rq.Request(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                      data=data, headers={"Content-Type": "application/json"})
    with _rq.urlopen(req, timeout=15) as resp:
        resp.read()


def send_notify(user_id: int, message: str) -> None:
    try:
        bx.call("im.notify.personal.add", {"USER_ID": user_id, "MESSAGE": message})
    except BitrixError:
        bx.call("im.notify", {"to": user_id, "message": message, "type": "SYSTEM"})


def notify_round(date: str, notes: dict, errors_count: int, totals: dict,
                 pridecoin_errors_count: int = 0) -> list[str]:
    """notes: {ws_code: [строки нарушений]}. Возвращает список ошибок отправки."""
    problems = []
    ws_by_code = {w["code"]: w for w in CHECKLIST["workshops"]}

    if notes:
        body = []
        for code, lines in notes.items():
            body.append(ws_by_code[code]["name"] + ":\n" + "\n".join("— " + l for l in lines))
        clean = [w["name"] for w in CHECKLIST["workshops"] if w["code"] not in notes]
        msg = f"📋 Итог утреннего обхода {date}:\n\n" + "\n\n".join(body)
        msg += f"\n\nВсего: {totals['count']} наруш. · −{totals['anticoins']} антикоинов"
        if clean:
            msg += f"\n✅ Без замечаний: {', '.join(clean)}"
    else:
        msg = f"📋 Утренний обход {date}: нарушений нет, все цехи чистые ✅"
    if errors_count:
        msg += f"\n\n⚠ {errors_count} записей не создались, см. приложение"
    if pridecoin_errors_count:
        msg += (f"\n\n⚠ В ПРАЙДКОЙН не применено: {pridecoin_errors_count}. "
                "Повторять обход не нужно — записи Битрикса уже созданы.")

    # основной канал — сообщение от Telegram-бота
    if BOT_TOKEN and NOTIFY_TG_CHATS:
        for chat in NOTIFY_TG_CHATS:
            try:
                tg_send(chat, msg)
            except Exception as e:
                problems.append(f"telegram {chat}: {e}")

    # опциональные каналы в Битрикс
    if NOTIFY_HEADS:
        for code, lines in notes.items():
            ws = ws_by_code[code]
            if not ws.get("head_id"):
                continue
            m = f"Утренний обход {date} · {ws['name']}:\n" + "\n".join("— " + l for l in lines)
            try:
                send_notify(ws["head_id"], m)
            except BitrixError as e:
                problems.append(f"{ws['name']}: {e}")
    if NOTIFY_B24 and CHECKLIST.get("production_head_id"):
        try:
            send_notify(CHECKLIST["production_head_id"], msg)
        except BitrixError as e:
            problems.append(f"сводка b24: {e}")
    return problems


class PhotoIn(BaseModel):
    name: str
    data: str  # base64


class ViolationIn(BaseModel):
    code: str
    employee_id: int | None = None
    qty: int = 1  # для пунктов с units: сколько единиц (принтеров/станков) не в порядке
    comment: str = ""
    photos: list[PhotoIn] = Field(default_factory=list)


class CheckResult(BaseModel):
    workshop: str
    check_id: str
    ok: bool
    violations: list[ViolationIn] = Field(default_factory=list)


class RoundIn(BaseModel):
    date: str
    source: str = "morning_round"
    results: list[CheckResult]


@app.post("/api/round")
def submit_round(round_in: RoundIn, request: Request):
    check_auth(request)
    ws_checks = {w["code"]: {c["id"]: c for c in w["checks"]} for w in CHECKLIST["workshops"]}
    ws_by_code = {w["code"]: w for w in CHECKLIST["workshops"]}
    directory = CHECKLIST["violations"]
    users = {u["id"]: u["name"] for u in get_users()}

    created, errors, pridecoin_errors = [], [], []
    notes: dict = {}  # для уведомлений: {ws_code: [строки]}
    for res in round_in.results:
        check = ws_checks.get(res.workshop, {}).get(res.check_id)
        if check is None:
            errors.append({"workshop": res.workshop, "check": res.check_id,
                           "error": "неизвестный цех или пункт"})
            continue
        if res.ok:
            continue
        scope = check.get("scope", "person")
        for v in res.violations:
            if v.code not in check["violations"]:
                errors.append({"workshop": res.workshop, "check": res.check_id,
                               "error": f"нарушение {v.code} не относится к пункту"})
                continue
            if scope != "workshop" and not v.employee_id:
                errors.append({"workshop": res.workshop, "check": res.check_id,
                               "code": v.code, "error": "не указан сотрудник"})
                continue
            spec = directory[v.code]
            # сумма всегда из справочника (пункт может переопределить дефолт кода);
            # для пунктов с units умножается на количество единиц
            base = check.get("anticoins", spec["anticoins"])
            units = check.get("units")
            qty = max(1, min(v.qty, units["count"])) if units else 1
            amount = base * qty
            rule_item = check["title"]
            if units:
                rule_item += f" — {qty} из {units['count']} {units['noun']}"
            event = make_event(
                date=round_in.date,
                workshop=res.workshop,
                violation_type=v.code,
                amount=amount,
                employee_id=None if scope == "workshop" else v.employee_id,
                comment=v.comment,
                rule_item=rule_item,
                source=round_in.source,
                scope=scope,
            )
            roster_ids = None
            if scope == "workshop":
                roster_ids = [u["id"] for u in roster_of(ws_by_code[res.workshop].get("dept_id"))]
            try:
                out = dispatcher.dispatch(
                    event,
                    photos=[p.model_dump() for p in v.photos] or None,
                    employee_name=users.get(v.employee_id or 0, ""),
                    violation_label=spec["label"],
                    roster_ids=roster_ids,
                )
                pridecoin = out.get("pridecoin", {"status": "error", "sent": 0,
                                                   "error": "результат канала отсутствует"})
                created_item = {"workshop": res.workshop, "code": v.code,
                                "anticoins": amount, "scope": scope,
                                "bitrix_id": out["bitrix"]["bitrix_id"],
                                "pridecoin": pridecoin}
                created.append(created_item)
                if pridecoin.get("status") in ("disabled", "error", "partial"):
                    pridecoin_errors.append({
                        "workshop": res.workshop,
                        "check": res.check_id,
                        "code": v.code,
                        "bitrix_id": out["bitrix"]["bitrix_id"],
                        "result": pridecoin,
                    })
                who = "весь цех" if scope == "workshop" else users.get(v.employee_id or 0, "")
                notes.setdefault(res.workshop, []).append(
                    f"{rule_item}: {spec['label']}"
                    + (f" · {who}" if who else "")
                    + f" · −{amount} антикоин." + (" каждому" if scope == "workshop" else ""))
            except BitrixError as e:
                errors.append({"workshop": res.workshop, "check": res.check_id,
                               "code": v.code, "error": str(e)})

    # локальный журнал обходов (аудит)
    os.makedirs(ROUNDS_DIR, exist_ok=True)
    log_name = f"{round_in.date}_{int(time.time())}.json"
    with open(os.path.join(ROUNDS_DIR, log_name), "w") as f:
        json.dump({"round": round_in.model_dump(exclude={"results": {"__all__": {"violations": {"__all__": {"photos"}}}}}),
                   "created": created, "errors": errors,
                   "pridecoin_errors": pridecoin_errors},
                  f, ensure_ascii=False, indent=2)

    totals = {"count": len(created), "anticoins": sum(c["anticoins"] for c in created)}
    notify_problems = notify_round(
        round_in.date, notes, len(errors), totals, len(pridecoin_errors)
    ) if NOTIFY else []
    return {"ok": not errors and not pridecoin_errors,
            "created": created, "errors": errors,
            "pridecoin_errors": pridecoin_errors,
            "retry_round": not created and bool(errors),
            "notify_problems": notify_problems}


# ---------- Статистика ----------

@app.get("/api/stats")
def get_stats(request: Request, date_from: str = "", date_to: str = ""):
    check_auth(request)
    today = date_cls.today().isoformat()
    date_from, date_to = date_from or today, date_to or today
    f = BITRIX_IDS["fields"]
    items = bx.call_all("crm.item.list", {
        "entityTypeId": BITRIX_IDS["entityTypeId"],
        "filter": {f">={f['date']}": date_from, f"<={f['date']}": date_to + "T23:59:59"},
        "select": ["id", "stageId", f["date"], f["workshop"], f["employee"],
                   f["violation"], f["anticoins"], f["comment"], f["source"],
                   f["whole_shop"]],
    }, key="items")

    ws_by_enum = {v: k for k, v in BITRIX_IDS["workshop_enum"].items()}
    vi_by_enum = {v: k for k, v in BITRIX_IDS["violation_enum"].items()}
    ws_names = {w["code"]: w["name"] for w in CHECKLIST["workshops"]}
    vi_labels = {k: v["label"] for k, v in CHECKLIST["violations"].items()}
    users = {u["id"]: u["name"] for u in get_users()}
    cancelled_stage = BITRIX_IDS["stages"]["cancelled"]

    by_ws = {w["code"]: {"count": 0, "anticoins": 0} for w in CHECKLIST["workshops"]}
    by_type: dict = {}
    by_emp: dict = {}
    rows = []
    total = {"count": 0, "anticoins": 0}
    for it in items:
        if it.get("stageId") == cancelled_stage:
            continue  # отменённые не считаем
        ws = ws_by_enum.get(it.get(f["workshop"]))
        vt = vi_by_enum.get(it.get(f["violation"]))
        coins = int(it.get(f["anticoins"]) or 0)
        emp = it.get(f["employee"])
        total["count"] += 1
        total["anticoins"] += coins
        if ws in by_ws:
            by_ws[ws]["count"] += 1
            by_ws[ws]["anticoins"] += coins
        if vt:
            by_type.setdefault(vt, {"count": 0, "anticoins": 0})
            by_type[vt]["count"] += 1
            by_type[vt]["anticoins"] += coins
        if emp:
            by_emp.setdefault(emp, {"count": 0, "anticoins": 0})
            by_emp[emp]["count"] += 1
            by_emp[emp]["anticoins"] += coins
        whole = it.get(f["whole_shop"]) in ("Y", "1", 1, True)
        rows.append({
            "id": it["id"],
            "date": (it.get(f["date"]) or "")[:10],
            "workshop": ws_names.get(ws, ws or "?"),
            "violation": vi_labels.get(vt, vt or "?"),
            "employee": "весь цех" if whole else (users.get(emp, "") if emp else ""),
            "whole_shop": whole,
            "anticoins": coins,
            "stage": it.get("stageId"),
            "comment": it.get(f["comment"]) or "",
        })

    rows.sort(key=lambda r: (r["date"], r["id"]), reverse=True)
    return {
        "period": {"from": date_from, "to": date_to},
        "total": total,
        "clean_workshops": [ws_names[c] for c, v in by_ws.items() if v["count"] == 0],
        "by_workshop": [{"code": c, "name": ws_names[c], **v} for c, v in by_ws.items()],
        "by_type": [{"code": c, "label": vi_labels.get(c, c), **v}
                    for c, v in sorted(by_type.items(), key=lambda kv: -kv[1]["count"])],
        "by_employee": [{"id": e, "name": users.get(e, f"id {e}"), **v}
                        for e, v in sorted(by_emp.items(), key=lambda kv: -kv[1]["anticoins"])[:15]],
        "items": rows[:100],
    }


# ---------- Статика ----------

@app.get("/")
def index():
    return FileResponse(os.path.join(BASE, "frontend", "index.html"))


app.mount("/", StaticFiles(directory=os.path.join(BASE, "frontend")), name="static")
