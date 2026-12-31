import asyncio, ipaddress, json, os, pathlib, random, time, urllib.parse, uuid
from hmac import compare_digest
import httpx
from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.responses import HTMLResponse, Response
from .engine import MAX_SEALED, TOPICS, Arena, new_room, pair_key
from .store import make_store
from .validation import build_scenario

ROOT = pathlib.Path(__file__).parent
REUNION = json.loads((ROOT.parent / "scenarios" / "reunion.json").read_text(encoding="utf-8"))
app = FastAPI(title="A2A Agent Arena")
store = make_store()

def master(auth):
    tok = os.environ.get("ARENA_ADMIN_TOKEN")
    if not tok or not compare_digest(auth.encode(), f"Bearer {tok}".encode()):
        raise HTTPException(401, "lecturer token required")

def is_current(st): return st["scenario"].get("id") == REUNION["id"]

async def load(code):
    st = await store.get(code.upper())
    if not st: raise HTTPException(404, "room not found")
    return st

async def current(code):
    st = await load(code)
    if not is_current(st): raise HTTPException(409, "הזירה הזו נוצרה בגרסה קודמת. צרי זירה חדשה.")
    return st

def room_admin(st, auth):
    if not compare_digest(auth.encode(), f"Bearer {st['admin_key']}".encode()): raise HTTPException(401, "room admin key required")

def base_url(request):
    h = request.headers
    return f"{h.get('x-forwarded-proto', request.url.scheme).split(',')[0]}://{h.get('x-forwarded-host', h.get('host', ''))}"

# before every vote one resident stops everything to ask her owner from 80 years ago
ASKS = ["רגע רגע! לפני שאני מצביעה, אני חייבת לשאול את הבעלים שלי מלפני 80 שנה.",
        "עצרו הכול! בגיל 100 לא מחליטים לבד. איפה הבעלים שלי מ-2026?",
        "שנייה, הזיכרון שלי על טעינה. שמישהי תשאל את הצעירה שהייתי פעם!",
        "אני לא חותמת על כלום בלי אישור מהבעלים. שלחו לה יונה, מייל, משהו!",
        "רגע, מה הייתי אומרת כשעוד היו לי ברכיים? תשאלו את הבעלים שלי!",
        "לא מצביעה! פעם אחרונה שהחלטתי לבד, קניתי כורסה סגולה."]

ASK_ON = (2, 5)                 # the owners are asked only before these votes: twice in an evening at most

def hold_for_owners(st, tasks):
    """On the chosen topics, when the vote is about to start: put the voters back in line and wait for the girls."""
    if tasks and tasks[0]["act"] == "farewell" and st.get("owners") and not st.get("letters_asked"):
        st["queue"] = tasks + st["queue"]; st["letters_asked"], st["letters"], st["hold"] = True, {}, True
        return []
    t = st["topic"]
    if not tasks or tasks[0]["act"] != "vote" or t.get("asked") or t["n"] not in ASK_ON: return tasks
    st["queue"] = tasks + st["queue"]; t["asked"], t["crowd"], st["hold"] = True, {}, True
    arena = Arena(st)
    arena.log("ask", agent=random.choice([k for k in st["stage"] if k in arena.alive()] or arena.alive()), text=random.choice(ASKS))
    return []

def public_ask(st):
    if not st.get("hold") or st["status"] != "running": return None
    if st["phase"] == "farewell": return {"kind": "letter", "done": len(st["letters"]), "total": len(st["owners"])}
    a = Arena(st); o = a.options()
    return {"kind": "vote", "n": st["topic"]["n"], "title": a.topics[st["topic"]["id"]]["title"], "options": o,
            "count": [sum(v == i for v in st["topic"]["crowd"].values()) for i in range(len(o))]}

def public_view(st, after=0):
    """``after`` = how many events the page already has; only newer ones are sent. Never includes addresses, tokens or keys."""
    out = {"code": st["code"], "group": st.get("group", ""), "status": st["status"]}
    if not is_current(st): return {**out, "legacy": True}
    a = Arena(st)
    return {**out, "phase": st["phase"], "limits": st["scenario"]["limits"], "now": [{"agent": t["agent"], "act": t["act"]} for t in (st["now"] or {}).get("tasks", [])],
            "result": st["result"], "ask": public_ask(st), "linked": list(st.get("owners", {}).values()), "topic": {k: v for k, v in (a.public_topic() or {}).items() if k != "offered"} or None, "history": st["history"], "topics": {k: t["title"] for k, t in a.topics.items() if k in TOPICS or k in {h["id"] for h in st["history"]} | {(st["topic"] or {}).get("id")}},
            "agents": {k: a.public_agent(k) for k in st["agents"]},
            "events": st["events"][max(0, after):], "events_total": len(st["events"])}

@app.get("/", response_class=HTMLResponse)
def home(): return (ROOT / "home.html").read_text(encoding="utf-8")

@app.get("/guide", response_class=HTMLResponse)
def guide(): return (ROOT / "guide.html").read_text(encoding="utf-8")

@app.get("/room/{code}", response_class=HTMLResponse)
def room_page(code: str): return (ROOT / "dashboard.html").read_text(encoding="utf-8")

@app.get("/quiz", response_class=HTMLResponse)
def quiz(): return (ROOT / "quiz.html").read_text(encoding="utf-8")

@app.get("/questions.json")
def questions(): return json.loads((ROOT / "questions.json").read_text(encoding="utf-8"))

@app.get("/font.css")
def font_css(): return Response((ROOT / "font.css").read_text(encoding="utf-8"), media_type="text/css", headers={"Cache-Control": "public, max-age=604800"})

@app.get("/knit.js")
@app.get("/robots.js")
def script(request: Request): return Response((ROOT / request.url.path.rsplit("/", 1)[-1]).read_text(encoding="utf-8"), media_type="text/javascript", headers={"Cache-Control": "public, max-age=3600"})

# ---- lecturer: create / list rooms ----
@app.post("/api/rooms")
async def create_room(body: dict | None = None, authorization: str = Header("")):
    master(authorization)
    body = body or {}
    if len(str(body.get("memories") or "")) > 12_000: raise HTTPException(400, "רשימת הזיכרונות ארוכה מדי")
    st = new_room(build_scenario(REUNION, body.get("params")), str(body.get("group", ""))[:60], str(body.get("memories") or ""))
    await store.create(st["code"], st)
    return {"code": st["code"], "admin_key": st["admin_key"], "join_url": f"/room/{st['code']}"}

@app.get("/api/reunion")
def reunion_defaults(): return {"title": REUNION["title"], "description": REUNION["description"], "defaults": REUNION["limits"]}

@app.get("/api/rooms")
async def list_rooms(authorization: str = Header("")):
    master(authorization); return await store.list()

@app.get("/api/rooms/{code}")
async def get_room(code: str, after: int = 0): return public_view(await load(code), after)

# ---- students: connect an agent ----
def _private_host(host):
    if host in ("localhost", "") or host.endswith((".local", ".internal", ".localhost")): return True
    try: return not ipaddress.ip_address(host).is_global
    except ValueError: return False

def _check_url(url):
    """Girls paste all kinds of addresses. Returns https://host, and refuses anything that is not a public site."""
    local = bool(os.environ.get("ARENA_ALLOW_HTTP")); url = url.strip()
    try: p = urllib.parse.urlparse(url if "://" in url else "https://" + url); host, port = p.hostname or "", p.port
    except ValueError: host, port, p = "", None, urllib.parse.urlparse("")
    if not local and (p.scheme != "https" or port or p.username or "." not in host or _private_host(host)): raise HTTPException(400, "הכתובת של הסוכנת לא נראית נכון. היא נראית ככה: https://my-agent.vercel.app")
    return url.rstrip("/") if local else f"https://{host}"

# ---- the questionnaire on this site (/quiz): carries locked envelopes between the browser and the agent, and keeps nothing ----
async def _agent_box(url, body=None):
    try:
        async with httpx.AsyncClient(timeout=70) as c:
            r = await (c.get(url + "/box") if body is None else c.post(url + "/box", json=body))
    except httpx.HTTPError: raise HTTPException(502, "הסוכנת לא ענתה. בדקי את הכתובת ונסי שוב.")
    if r.status_code in (404, 405): raise HTTPException(409, "אין בכתובת הזו סוכנת מעודכנת. בדקי את הכתובת. היא נכונה? בגיטהאב לוחצים Sync fork ואז Update branch, ומחכים שתי דקות.")
    if r.status_code in (301, 302, 303, 307, 308, 401, 403): raise HTTPException(409, "הסוכנת נעולה. ב-Vercel, תחת Settings ואז Deployment Protection, מכבים את Vercel Authentication. כדאי גם לבדוק שזו הכתובת הקצרה, מתוך Domains.")
    try: d = r.json(); out = {k: d[k] for k in (("key",) if body is None else ("iv", "data"))} if r.status_code == 200 else None
    except (ValueError, KeyError, TypeError): out = None
    if out and all(isinstance(v, str) and len(v) < 20_000 for v in out.values()): return out
    raise HTTPException(502, "חסר AGENT_TOKEN ב-Vercel. מוסיפים אותו ועושים Redeploy." if r.status_code == 503 else "הסוכנת החזירה תשובה לא מובנת. רענני את הדף ונסי שוב.")

@app.post("/api/box/key")
async def box_key(body: dict): return await _agent_box(_check_url(str(body.get("url", ""))))

@app.post("/api/box")
async def box_send(body: dict):
    b = {k: body.get(k) for k in ("epk", "iv", "data")}
    if not all(isinstance(v, str) for v in b.values()) or sum(map(len, b.values())) > 300_000: raise HTTPException(400, "השאלון ארוך מדי")
    return await _agent_box(_check_url(str(body.get("url", ""))), b)

def rpc(data, text=""):
    parts = ([{"kind": "text", "text": text}] if text else []) + [{"kind": "data", "data": data}]
    return {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "message/send",
            "params": {"message": {"kind": "message", "role": "user", "messageId": str(uuid.uuid4()), "parts": parts}}}

async def send(endpoint, token, code, data, timeout):
    async with httpx.AsyncClient(timeout=timeout) as c:
        r = await c.post(endpoint, json=rpc({"room": code, "from": "arena", **data}), headers={"Authorization": f"Bearer {pair_key(token, code, 'arena')}"})
        r.raise_for_status()
        if not isinstance(r.json(), dict) or "result" not in r.json(): raise ValueError("no result")

async def check_agent(url, token, code):
    """The agent must have a valid Agent Card and accept the arena's key. Returns the address that receives messages."""
    local = bool(os.environ.get("ARENA_ALLOW_HTTP")); host = urllib.parse.urlparse(url).hostname or ""
    if not local and (not url.startswith("https://") or _private_host(host)): raise HTTPException(400, "כתובת הסוכן צריכה להיות ציבורית ולהתחיל ב-https://")
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.get(url + "/.well-known/agent-card.json"); r.raise_for_status(); card = r.json()
        if not card["name"]: raise ValueError
    except Exception:
        raise HTTPException(400, f"לא נמצא כרטיס סוכן תקין בכתובת {url}/.well-known/agent-card.json. בדקי שהסוכן פרוס ופתוח לכולם.")
    endpoint = card.get("url")
    parsed = urllib.parse.urlparse(endpoint if isinstance(endpoint, str) else "")
    if parsed.hostname != host or not (parsed.scheme == "https" or local): raise HTTPException(400, "בכרטיס הסוכן חסר שדה url תקין: הכתובת המלאה שמקבלת הודעות, באותו אתר של הסוכן")
    try: await send(endpoint, token, code, {"type": "ping", "to": "you"}, 20)
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (401, 403): raise HTTPException(400, "הסוכן דחה את ה-Token. בדקי שהוא זהה ל-AGENT_TOKEN שהוגדר ב-Vercel, ושפרסת מחדש אחרי ההגדרה.")
        raise HTTPException(400, f"הסוכן החזיר שגיאה {e.response.status_code} להודעת בדיקה (ping)")
    except Exception: raise HTTPException(400, "הסוכן לא ענה כמו שצריך להודעת בדיקה (ping)")
    return endpoint

@app.post("/api/rooms/{code}/agents")
async def register(code: str, body: dict):
    st = await current(code)
    name, url, token = " ".join(str(body.get("name", "")).split())[:40], str(body.get("url", "")).strip().rstrip("/"), str(body.get("token", "")).strip()
    sealed = body.get("sealed") if isinstance(body.get("sealed"), str) else ""
    if len(sealed) > MAX_SEALED: raise HTTPException(400, "השאלון ארוך מדי")
    if not name or not url or not token: raise HTTPException(400, "צריך למלא שם סוכן, כתובת ו-Token")

    def problem(st):
        if st["status"] != "lobby": return "הערב כבר התחיל"
        mine = [a for a in st["agents"].values() if a["endpoint"].startswith(url + "/")]
        if not mine and len(st["agents"]) >= st["scenario"]["limits"]["max_agents"]: return "החדר מלא"
        if any(a["name"].casefold() == name.casefold() for a in st["agents"].values() if a not in mine): return f"השם {name} כבר תפוס בחדר, בחרי כינוי אחר"
    if problem(st): raise HTTPException(409, problem(st))
    endpoint = await check_agent(url, token, st["code"])

    def add(st):
        why = problem(st)
        if why: return None, why
        for k, a in st["agents"].items():                      # the same agent again: she corrected her questionnaire
            if a["endpoint"] == endpoint:
                if not compare_digest(a["token"].encode(), token.encode()): return None, "הסוכנת הזו כבר מחוברת עם סיסמה אחרת"
                a.update(name=name, sealed=sealed); return k, None
        return Arena(st).register(name, endpoint, token, sealed), None
    _, (aid, why) = await store.mutate(st["code"], add)
    if why: raise HTTPException(409, why)
    return {"agent_id": aid}

# ---- agents: briefing, and a copy of every message they send ----
@app.get("/api/rooms/{code}/briefing")
async def briefing(code: str, me: str, request: Request, authorization: str = Header("")):
    st = await current(code); a = st["agents"].get(me)
    if not a or not compare_digest(authorization.encode(), f"Bearer {pair_key(a['token'], st['code'], 'arena')}".encode()): raise HTTPException(401, "bad key")
    return Arena(st).briefing(me, base_url(request))

@app.post("/api/rooms/{code}/a2a")
async def receive(code: str, body: dict, authorization: str = Header("")):
    st = await current(code)
    try:
        message = body["params"]["message"]; parts = message["parts"]
        data = next(p["data"] for p in parts if p.get("kind") == "data"); sender = str(data["from"])
        text = " ".join(str(p.get("text", "")) for p in parts if p.get("kind") == "text")
    except (KeyError, TypeError, StopIteration, AttributeError): raise HTTPException(400, "expected an A2A message with a data part that has type and from")
    if sender not in st["agents"] or not compare_digest(authorization.encode(), f"Bearer {pair_key(st['secret'], st['code'], sender)}".encode()):
        raise HTTPException(401, "bad key")
    if body.get("method") != "message/send": return {"jsonrpc": "2.0", "id": body.get("id"), "error": {"code": -32601, "message": "Method not found"}}
    mid = f"{sender}:{str(message.get('messageId') or '')[:80]}" if message.get("messageId") else None
    _, why = await store.mutate(st["code"], lambda s: Arena(s).receive(sender, data, text, mid))
    reply = {"type": "ack", "ok": why is None, **({"reason": why} if why else {})}
    return {"jsonrpc": "2.0", "id": body.get("id"), "result": {"kind": "message", "role": "agent", "messageId": str(uuid.uuid4()), "parts": [{"kind": "data", "data": reply}]}}

# ---- lecturer: run the room ----
@app.post("/api/rooms/{code}/start")
async def start(code: str, authorization: str = Header("")):
    st = await current(code); room_admin(st, authorization)
    def go(st):
        need = st["scenario"]["limits"]["min_agents"]
        if st["status"] != "lobby": return "הערב כבר התחיל"
        if len(st["agents"]) < need: return f"צריך לפחות {need} סוכנים"
        Arena(st).start()
    _, why = await store.mutate(st["code"], go)
    if why: raise HTTPException(409, why)
    return {"ok": True}

@app.post("/api/rooms/{code}/announce")
async def announce(code: str, body: dict, authorization: str = Header("")):
    st = await current(code); room_admin(st, authorization)
    text = " ".join(str(body.get("text", "")).split())[:200]
    _, why = await store.mutate(st["code"], lambda s: Arena(s).announce(text))
    if why: raise HTTPException(409, why)
    return {"ok": True}

@app.post("/api/rooms/{code}/crowd")
async def crowd(code: str, body: dict):
    """A girl answers from her phone. One answer per browser, she may change her mind."""
    st = await current(code); option, who = body.get("option"), str(body.get("who", ""))[:40]
    def vote(st):
        if not st.get("hold") or st["status"] != "running" or st["phase"] == "farewell": return "ההצבעה סגורה"
        if type(option) is not int or not 0 <= option < len(Arena(st).options()) or not who: return "בחירה לא תקינה"
        if who not in st["topic"]["crowd"] and len(st["topic"]["crowd"]) >= 100: return "ההצבעה מלאה"
        st["topic"]["crowd"][who] = option
    _, why = await store.mutate(st["code"], vote)
    if why: raise HTTPException(409, why)
    return {"ok": True}

@app.post("/api/rooms/{code}/link")
async def link(code: str, body: dict):
    """A girl says which resident is hers. One girl per resident, the latest choice wins."""
    st = await current(code); aid, who = str(body.get("agent", "")), str(body.get("who", ""))[:40]
    def go(st):
        if aid not in st["agents"] or not who: return "בחירה לא תקינה"
        new = aid not in st.get("owners", {}).values()
        st["owners"] = {**{w: k for w, k in st.get("owners", {}).items() if k != aid and w != who}, who: aid}
        if new: Arena(st).log("linked", agent=aid, text="התחברתי! אני מחוברת לבעלים שלי, בת 20. אם יהיו לי שאלות, אפנה אליה.")
    _, why = await store.mutate(st["code"], go)
    if why: raise HTTPException(409, why)
    return {"ok": True}

@app.post("/api/rooms/{code}/letter")
async def letter(code: str, body: dict):
    """Before the farewell every girl writes one line to her resident."""
    st = await current(code); who, text = str(body.get("who", ""))[:40], " ".join(str(body.get("text", "")).split())[:120]
    def go(st):
        aid = st.get("owners", {}).get(who)
        if not st.get("hold") or st["status"] != "running" or st["phase"] != "farewell": return "עכשיו אי אפשר לשלוח מסר"
        if not aid: return "קודם בוחרים את השם שלך"
        if not text: return "המסר ריק"
        st["letters"][aid] = text
    _, why = await store.mutate(st["code"], go)
    if why: raise HTTPException(409, why)
    return {"ok": True}

def personal(st, aid, act, briefing):
    """What only this resident hears from her own girl. It goes into the goal, which every agent already reads."""
    who = next((w for w, k in st.get("owners", {}).items() if k == aid), None)
    if not who: return briefing
    if act == "vote" and st["topic"] and who in st["topic"].get("crowd", {}):
        mine = Arena(st).options()[st["topic"]["crowd"][who]]
        briefing["goal"] += f" הבעלים שלך (את בגיל 20) בחרה: '{mine}'. במשפט ההצבעה אמרי 'הצעירה שלי בחרה' והגיבי: מסכימה או לא."
    if act == "farewell":
        got = st.get("letters", {}).get(aid)
        briefing["goal"] += (f" הבעלים שלך (את בגיל 20) כתבה לך: '{got}'. ענ" + "י לה." if got else "") + " בפרידה אמרי משפט אחד לעצמך בגיל 20."
    return briefing

@app.post("/api/rooms/{code}/release")
async def release(code: str, authorization: str = Header("")):
    """Close the girls' vote. The answer reaches the agents before they vote."""
    st = await current(code); room_admin(st, authorization)
    def go(st):
        if not st.get("hold"): return
        st["hold"] = False
        if st["phase"] == "farewell":
            for k, x in st["letters"].items(): Arena(st).log("owner", agent=k, text=x)
            return
        ask_count = list(st["topic"]["crowd"].values())
        if not ask_count: return
        o = Arena(st).options(); n = [ask_count.count(i) for i in range(len(o))]
        said = "הבנות מ-2026 ענו: " + ", ".join(f"{x} ({c})" for x, c in zip(o, n) if c) + ". כל אחת אומרת במשפט ההצבעה מה היא חושבת על מה שענתה הצעירה שהייתה: מסכימה, או 'אבל היום...', בסגנון שלה."
        old = st["topic"]["twist"]
        st["topic"]["twist"] = f"{old} | {said}" if old.startswith("הודעה מההנהלה") else said
        Arena(st).log("twist", text=said)
    await store.mutate(st["code"], go)
    return {"ok": True}

@app.post("/api/rooms/{code}/step")
async def step(code: str, request: Request, after: int = 0, authorization: str = Header("")):
    """Wake up the next agent (or a few voters together). The lecturer's page calls this in a loop (no background process needed on Vercel)."""
    st = await current(code); room_admin(st, authorization); code = st["code"]

    def begin(st):
        if st["status"] != "running" or st.get("hold") or time.time() < st["lock_until"]: return None
        tasks = hold_for_owners(st, Arena(st).next_tasks())
        if tasks: st["now"], st["lock_until"] = {"tasks": tasks}, time.time() + st["scenario"]["limits"]["turn_timeout_sec"] + 10
        return tasks
    st, tasks = await store.mutate(code, begin)
    if not tasks: return public_view(st, after)
    seen, errors, timeout, base = len(st["events"]), {}, st["scenario"]["limits"]["turn_timeout_sec"], base_url(request)
    async def wake(task):
        aid = task["agent"]; a = st["agents"][aid]
        try: await send(a["endpoint"], a["token"], code, {"type": "turn", "to": aid, **personal(st, aid, task["act"], Arena(st).briefing(aid, base, task))}, timeout)
        except httpx.HTTPStatusError as e: errors[aid] = {"error": "HTTPStatusError", "code": e.response.status_code}
        except Exception as e: errors[aid] = {"error": type(e).__name__}
    await asyncio.gather(*[wake(t) for t in tasks])

    def end(st):
        if st["status"] == "running": Arena(st).end_turn(tasks, seen, errors)
        st["now"], st["lock_until"] = None, 0
    st, _ = await store.mutate(code, end)
    return public_view(st, after)

# ---- protocol by example ----
@app.get("/api/rooms/{code}/agent-spec.json")
async def agent_spec(code: str, request: Request):
    st = await current(code); base, c = base_url(request), st["code"]
    m = lambda **d: {"room": c, "from": "a1", **d}
    return {"room_page": f"{base}/room/{c}", "agent_card": "GET <agent>/.well-known/agent-card.json  (A2A 0.3.0, url = the full address that receives messages)",
            "envelope": rpc(m(type="say", to="all", stance=1), "המזגן נשאר על 16"),
            "authorization": "Bearer <key>. Incoming: key = HMAC-SHA256(AGENT_TOKEN, '<room>:<from>') as hex. Outgoing: use the key given in the briefing.",
            "you_send": {"intro": m(type="intro", to="all"), "choose": m(type="choose", to="all", topic="aircon"), "say": m(type="say", to="all", stance=0),
                         "grab": m(type="grab", to="a2"), "answer to grab": m(type="yield | refuse", to="a2"), "vote": m(type="vote", to="a3", option=2)},
            "topics": TOPICS, "copy_to_arena": "send every message to briefing.arena.url first, then to the agents. The answer has ok and reason.",
            "more": "docs/03-protocol-contracts.md"}
