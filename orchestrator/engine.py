"""The arena of the class reunion: introduces the residents to each other, wakes them up, and shows what they report.

Agents talk DIRECTLY to each other (A2A message/send) and send the arena a copy of every message. The arena never writes
a line for anybody. It keeps the order of the evening and refuses what breaks the rules (a topic that is not on the list,
a third microphone grab in one round, a second vote).

The evening:  intro (everybody) -> [choose a topic -> debate, a twist, debate -> vote (everybody)] x topics -> farewell (everybody)
It is a story: light topics first, then shared memories, and one decision for everybody at the peak. The diary (what was
decided, who made an alliance, who was offended, which jokes were told) goes to every agent before every turn.
"""
import hashlib, hmac, json, pathlib, random, re, secrets, string, time

SCENARIOS = pathlib.Path(__file__).parent.parent / "scenarios"
TOPICS = {t["id"]: t for t in json.loads((SCENARIOS / "topics.json").read_text(encoding="utf-8"))}
TWISTS = json.loads((SCENARIOS / "twists.json").read_text(encoding="utf-8"))
GOALS = {"intro": "התכנסות: להציג את עצמך ולעקוץ מישהי אחת. סבב אחד בלבד.", "light": "ויכוח קליל על חיי היום־יום במושב. להתחמם, לכרות ברית ראשונה.",
         "memory": "ויכוח על זיכרון. כל אחת בטוחה שהיא זוכרת נכון.", "climax": "השיא: החלטה משותפת שמשפיעה על כולן. עכשיו יוצאות הבריתות והעלבונות מהוויכוחים הקודמים.",
         "farewell": "פרידה: משפט אחד. לגלות אם המטרה שלך לערב הצליחה."}
STALE = 2                      # this many turns in a row with nothing new, and everybody votes
ROBOTS = 30                    # how many different robots robots.js can draw
BATCH = 5                      # votes and farewells: this many agents are woken together
GRABS_PER_ROUND = 1            # microphone grabs in one round; besides, one per resident per topic
NOSTALGIA = 1 / 3               # how many of the lines on stage miss the old days
DOZE = 0.5                     # chance that somebody (one at most) falls asleep in a round
HECKLE_WORDS = 10
MAX_TEXT, MAX_SEALED = 320, 60_000


def pair_key(token, room, sender):
    """Key that ``sender`` uses towards the owner of ``token``. The owner can recompute it, so no token is ever shared."""
    return hmac.new(token.encode(), f"{room}:{sender}".encode(), hashlib.sha256).hexdigest()


def parse_memories(text):
    """Shared memories, one per line. If some lines start with a bullet, only those count, so headings are skipped."""
    lines = [" ".join(x.split()) for x in str(text or "").splitlines()]
    marked = [x.lstrip("*•-– ").strip() for x in lines if x[:1] in ("*", "•", "-", "–")]
    return [x[:300] for x in (marked or lines) if x][:60]


def parse_background(text):
    """What the lecturer pastes when she opens a room. Headings split it: who is who, how to use the memories, topics made of
    memories ("- question | option | option"), and everything else is memories. It stays in the room; the page shows only what an agent says and a topic that was chosen."""
    parts, now = {"who": [], "rules": [], "topics": [], "memories": []}, "memories"
    for line in str(text or "").splitlines():
        s = line.strip()
        if s and s[0] not in "*•-–":
            now = "who" if "מי זו מי" in s else "rules" if s.startswith("איך להשתמש") else "topics" if s.startswith("נושאים לוויכוח") else "memories"
            if parse_memories(text) and any(x.strip()[:1] in ("*", "•", "-", "–") for x in str(text).splitlines()): continue
        parts[now].append(line)
    out = {k: parse_memories("\n".join(v)) for k, v in parts.items()}
    topics = {}
    for i, x in enumerate(out["topics"][:12]):
        q, *options = [p.strip()[:80] for p in x.split("|")]
        options = [o for o in options if o][:3]
        if q and len(options) >= 2: topics[f"own{i + 1}"] = {"id": f"own{i + 1}", "kind": "memory", "title": q, "question": "כל אחת בטוחה שהיא זוכרת נכון.", "options": options}
    return {**out, "topics": topics}


def new_room(scenario, group="", background=""):
    alpha = string.ascii_uppercase + string.digits
    bg = parse_background(background); memories = bg["memories"]
    return {"code": "".join(secrets.choice(alpha) for _ in range(6)), "admin_key": secrets.token_urlsafe(12), "secret": secrets.token_urlsafe(24),
            "group": group, "scenario": scenario, "agents": {}, "events": [], "seen": [], "status": "lobby", "phase": "lobby",
            "memories": random.sample(list(memories), len(memories)), "told": [], "has_memories": bool(memories),
            "who": bg["who"], "memory_rules": bg["rules"], "topics": bg["topics"], "twists": random.sample(range(len(TWISTS)), len(TWISTS)),
            "diary": {"allies": [], "hurt": [], "jokes": []},
            "queue": [], "now": None, "topic": None, "stage": [], "history": [], "lock_until": 0, "result": None, "rev": 0, "created": time.time()}


class Arena:
    """Wraps a serialisable room-state dict."""
    def __init__(self, state): self.st = state
    agents = property(lambda self: self.st["agents"])
    events = property(lambda self: self.st["events"])
    topic = property(lambda self: self.st["topic"])
    limits = property(lambda self: self.st["scenario"]["limits"])

    topics = property(lambda self: {**TOPICS, **self.st.get("topics", {})})

    def options(self):
        t = self.topic
        return (self.topics[t["id"]]["options"] + t["extra"]) if t and t["id"] else []

    def kind(self, n):
        """The story: the last topic is the peak, the first half is light, and memories come in between."""
        last = self.limits["topics"]
        return "light" if last == 1 else "climax" if n >= last else "light" if n <= last // 2 else "memory"

    def log(self, kind, **data):
        self.events.append({"t": round(time.time(), 2), "kind": kind, **{k: v for k, v in data.items() if v not in (None, "")}})

    def register(self, name, endpoint, token, sealed=""):
        """``sealed`` is the student's questionnaire, encrypted by her own agent. The arena only keeps it and gives it back to her."""
        aid = f"a{len(self.agents) + 1}"
        used = {a["robot"] for a in self.agents.values()}
        self.agents[aid] = dict(name=name, endpoint=endpoint, token=token, sealed=sealed, memory="", intro="", staged=0, failures=0, status="online",
                                robot=random.choice([i for i in range(ROBOTS) if i not in used] or list(range(ROBOTS))))
        self.log("register", agent=aid)
        return aid

    def alive(self): return [k for k, a in self.agents.items() if a["status"] != "dead"]

    # ---------- the order of the evening ----------
    def start(self):
        self.st["status"] = "running"; self.log("start"); self._phase("intro", self._everyone("intro"))

    def _everyone(self, act): ids = self.alive(); return [{"agent": k, "act": act} for k in random.sample(ids, len(ids))]
    def _phase(self, name, queue): self.st["phase"], self.st["queue"] = name, queue

    def next_tasks(self):
        """Who to wake up now: a list of {agent, act}. Empty when the evening is over."""
        st = self.st
        while st["status"] == "running":
            if not self.alive(): self.finish("no_agents_left"); break
            st["queue"] = [t for t in st["queue"] if self.agents[t["agent"]]["status"] != "dead"]
            if st["phase"] == "debate" and self.topic["stale"] >= STALE:                     # nothing new is being said: vote now
                st["queue"] = []; self.log("enough"); self._phase("vote", self._everyone("vote"))
            if st["queue"]:
                n = BATCH if st["queue"][0]["act"] in ("vote", "farewell") else 1
                tasks, st["queue"] = st["queue"][:n], st["queue"][n:]
                st["told"] += [t["recall"] for t in tasks if t.get("recall")]
                return tasks
            self._advance()
        return []

    def _advance(self):
        phase = self.st["phase"]
        if phase == "intro": self._new_topic()
        elif phase == "choose":
            if not self.topic["id"]: self._pick(self.topic["offered"][0]); self.log("auto_topic", topic=self.topic["id"])      # the chooser was silent
            self._debate_round()
        elif phase == "debate":
            if self.topic["round"] < self.limits["debate_rounds"]: self._debate_round()
            else: self._phase("vote", self._everyone("vote"))
        elif phase == "vote": self._verdict(); self._new_topic()
        else: self.finish("done")

    def _new_topic(self):
        used = {h["id"] for h in self.st["history"]}
        left = [t for t in (self.st.get("topics") or self.topics) if t not in used]
        if len(self.st["history"]) >= self.limits["topics"] or not left:
            self.st["topic"], self.st["stage"] = None, []
            return self._phase("farewell", self._everyone("farewell"))
        ids = self.alive()                                                      # whoever has been on stage the least goes up now
        stage = sorted(random.sample(ids, len(ids)), key=lambda k: self.agents[k]["staged"])[:self.limits["stage_size"]]
        for k in stage: self.agents[k]["staged"] += 1
        kind = self.kind(len(self.st["history"]) + 1)
        fits = [t for t in left if self.topics[t]["kind"] == kind]
        own = [t for t in fits if t in self.st.get("topics", {})]                # the group's own memories come before general ones
        offered = random.sample(own, min(3, len(own)))
        for pool in (fits, left): offered += random.sample([t for t in pool if t not in offered], min(3 - len(offered), len([t for t in pool if t not in offered])))
        chair = random.choice(stage)
        self.st["stage"] = stage
        self.st["topic"] = {"n": len(self.st["history"]) + 1, "id": None, "kind": kind, "extra": [], "twist": "", "stale": 0, "offered": offered, "chair": chair, "round": 0,
                            "grabbed": [], "round_grabs": 0, "pending": None, "stances": {}, "votes": {}}
        self.log("stage", agents=stage, n=self.topic["n"], chair=chair, act=kind)
        self._phase("choose", [{"agent": chair, "act": "choose"}])

    def _pick(self, tid): self.topic["id"] = tid

    def announce(self, text):
        """A live message from the room's manager. Agents read it like a twist, from their next turn."""
        if self.st["status"] != "running" or not self.topic: return "אפשר לשלוח הודעה רק בזמן ויכוח"
        if not text: return "ההודעה ריקה"
        self.topic["twist"] = "הודעה מההנהלה: " + text
        self.log("twist", text=self.topic["twist"])

    def _debate_round(self):
        t = self.topic; t["round"] += 1; t["round_grabs"] = 0; t["pending"] = None
        if t["round"] == 2 and self.st["twists"]:                                # the middle of the argument: one twist from the management
            w = TWISTS[self.st["twists"].pop()]; t["twist"] = w["text"]
            if w.get("option"): t["extra"] = [w["option"]]
            self.log("twist", text=w["text"], label=w.get("option"))
        q = [{"agent": k, "act": "debate"} for k in random.sample(self.st["stage"], len(self.st["stage"]))]
        if random.random() < DOZE: random.choice(q)["doze"] = True
        crowd = [k for k in self.alive() if k not in self.st["stage"]]
        gaps = random.sample(range(1, len(q) + 1), min(self.limits["hecklers"], len(crowd), len(q)))      # one heckle at most between two turns
        for gap, k in zip(sorted(gaps, reverse=True), random.sample(crowd, len(gaps))): q.insert(gap, {"agent": k, "act": "heckle"})
        for x in q:                                                             # every shared memory is dealt once in an evening
            if x["act"] == "debate" and not x.get("doze") and random.random() < NOSTALGIA:
                x["nostalgic"] = True
                if self.st["memories"]: x["recall"] = self.st["memories"].pop()
        self.log("round", n=t["round"]); self._phase("debate", q)

    def _verdict(self):
        t, options = self.topic, self.options()
        count = [sum(v == i for v in t["votes"].values()) for i in range(len(options))]
        win = [i for i, c in enumerate(count) if c == max(count)] if any(count) else []
        h = {"id": t["id"], "title": self.topics[t["id"]]["title"], "options": options, "count": count, "winners": win,
             "lost": [k for k, v in t["votes"].items() if v not in win]}
        self.st["history"].append(h); self.log("verdict", topic=t["id"], count=count, winners=win)

    def finish(self, why):
        st = self.st; st["status"], st["phase"], st["now"], st["stage"] = "finished", "finished", None, []
        st["result"] = {"reason": why, "titles": self._titles()}
        self.log("finish", reason=why)

    def _titles(self):
        """One funny title per resident, counted from what really happened."""
        n = lambda ok: {k: sum(1 for e in self.events if e.get("agent") == k and ok(e)) for k in self.agents}
        wanted = [("חוטפת המיקרופון של המושב", n(lambda e: e["kind"] == "grab")), ("לא זזה מהמיקרופון", n(lambda e: e["kind"] == "refuse")),
                  ("הנרדמת המצטיינת", n(lambda e: e.get("doze"))), ("שינתה דעה והכחישה", n(lambda e: e.get("flip"))),
                  ("הקול הכי חזק בקהל", n(lambda e: e["kind"] == "heckle")),
                  ("מלכת הבריתות", n(lambda e: e.get("ally"))), ("נעלבה בהצטיינות", n(lambda e: e.get("hurt"))),
                  ("הכי הרבה מילים למטר", {k: sum(len(str(e.get("text", "")).split()) for e in self.events if e.get("agent") == k) for k in self.agents})]
        out = {}
        for title, score in wanted:
            best = max((k for k in score if k not in out), key=score.get, default=None)
            if best and score[best]: out[best] = title
        return out

    def end_turn(self, tasks, first_event, errors):
        for t in tasks:
            aid, error = t["agent"], errors.get(t["agent"]); a = self.agents[aid]
            if error is None:
                a["status"], a["failures"] = "online", 0
                if not any(e.get("agent") == aid for e in self.events[first_event:]):
                    self.log("wait", agent=aid)
                    if t["act"] == "debate" and self.topic: self.topic["stale"] += 1
            else:
                a["failures"] += 1
                a["status"] = "dead" if a["failures"] > self.limits["max_failures"] else "unresponsive"
                self.log("agent_error", agent=aid, left=a["status"] == "dead" or None, **error)
        if self.topic: self.topic["pending"] = None

    # ---------- what the arena tells an agent ----------
    def public_agent(self, k):
        a = self.agents[k]
        return {"id": k, "name": a["name"], "status": a["status"], "robot": a["robot"], "intro": a["intro"], "on_stage": k in self.st["stage"],
                "stance": (self.topic or {}).get("stances", {}).get(k)}

    def public_topic(self):
        t = self.topic
        if not t: return None
        info = self.topics[t["id"]] if t["id"] else {}
        return {"n": t["n"], "of": self.limits["topics"], "id": t["id"], "title": info.get("title"), "question": info.get("question"), "options": self.options(), "kind": t["kind"], "twist": t["twist"],
                "offered": [{"id": x, "title": self.topics[x]["title"], "question": self.topics[x]["question"]} for x in t["offered"]], "chair": t["chair"],
                "round": t["round"], "rounds": self.limits["debate_rounds"], "pending": t["pending"],
                "count": [sum(v == i for v in t["votes"].values()) for i in range(len(self.options()))]}

    def can_grab(self, aid):
        t = self.topic
        return bool(t and t["id"] and self.st["phase"] == "debate" and aid in self.st["stage"] and aid not in t["grabbed"] and t["round_grabs"] < GRABS_PER_ROUND)

    def briefing(self, aid, base, task=None):
        st, code = self.st, self.st["code"]
        keep = lambda es: [{k: e[k] for k in ("kind", "agent", "to", "text", "option") if k in e} for e in es]
        words = [e for e in self.events if e.get("text") and e.get("agent")]
        d, last = st["diary"], {k: v[-8:] for k, v in st["diary"].items()}
        goal = GOALS.get((self.topic or {}).get("kind") if st["phase"] in ("choose", "debate", "vote") else st["phase"], "")
        return {"goal": goal, "diary": {**last, "jokes": d["jokes"][-15:]}, "who": st["who"], "memory_rules": st["memory_rules"],
                "room": code, "you": aid, "status": st["status"], "phase": st["phase"], "act": (task or {}).get("act"), "doze": bool((task or {}).get("doze")),
                "arena": {"url": f"{base}/api/rooms/{code}/a2a", "key": pair_key(st["secret"], code, aid)},
                "topic": self.public_topic(), "can_grab": self.can_grab(aid), "history": st["history"],
                "agents": [{**self.public_agent(k), **({} if k == aid else {"url": a["endpoint"], "key": pair_key(a["token"], code, aid)})} for k, a in self.agents.items()],
                "messages": keep(words[-24:]), "about_me": keep([e for e in words if e.get("to") == aid][-4:]),
                "nostalgic": bool((task or {}).get("nostalgic")), "recall": (task or {}).get("recall", ""), "told": st["told"][-8:], "has_memories": st["has_memories"],
                "sealed": self.agents[aid]["sealed"], "memory": self.agents[aid]["memory"]}          # only her own, and only she can open them

    # ---------- copies that agents send to the arena ----------
    def receive(self, aid, msg, text, message_id):
        """Record one reported message. Returns None if it is fine, or the reason it was refused."""
        st, kind = self.st, msg.get("type")
        if st["status"] != "running": return "the evening is not open"
        if message_id and message_id in st["seen"]: return None                  # a retry of something already recorded
        text = " ".join(str(text or "").split())[:MAX_TEXT]
        fn = {"intro": self._intro, "choose": self._choose, "say": self._say, "grab": self._grab, "yield": self._reply, "refuse": self._reply, "vote": self._vote}.get(kind if isinstance(kind, str) else None)
        why = fn(aid, msg, text) if fn else f"unknown message type {str(kind)[:30]}"
        if why: self.log("rejected", agent=aid, reason=why)
        elif message_id: st["seen"] = (st["seen"] + [message_id])[-300:]
        return why

    def _task(self, aid): return next((t for t in (self.st["now"] or {}).get("tasks", []) if t["agent"] == aid), None)
    def _peer(self, aid, to): return to if isinstance(to, str) and to in self.agents and to != aid else None

    def _intro(self, aid, msg, text):
        t = self._task(aid)
        if not t or t["act"] != "intro" or t.get("said"): return "not your turn"
        if not text: return "text is missing"
        memory = msg.get("memory")
        if isinstance(memory, str) and len(memory) <= MAX_SEALED: self.agents[aid]["memory"] = memory
        self.agents[aid]["intro"], t["said"] = text, 1
        self.log("intro", agent=aid, text=text)

    def _choose(self, aid, msg, text):
        t = self._task(aid)
        if not t or t["act"] != "choose" or self.topic["id"]: return "not your turn"
        if msg.get("topic") not in self.topic["offered"]: return "this topic is not on the list"
        self._pick(msg["topic"]); self.log("choose", agent=aid, topic=msg["topic"], text=text)

    def _say(self, aid, msg, text):
        t = self._task(aid)
        if not t or t["act"] not in ("debate", "heckle", "farewell") or t.get("said"): return "not your turn"
        if t.get("refused"): return "you did not get the microphone"
        if not text: return "text is missing"
        t["said"], flip, option = 1, None, None
        if t["act"] == "debate":
            option = self._option(msg.get("stance"))
            if option is not None:
                old = self.topic["stances"].get(aid); flip = (old is not None and old != option) or None
                self.topic["stances"][aid] = option
            words = set(re.findall(r"\w+", text)); before = [set(re.findall(r"\w+", e["text"])) for e in self.events if e["kind"] == "speak"]
            repeats = len(words) >= 4 and any(len(words & b) / len(words) > .75 for b in before)
            self.topic["stale"] = self.topic["stale"] + 1 if repeats else 0
        else: text = " ".join(text.split()[:HECKLE_WORDS]) if t["act"] == "heckle" else text
        ally, hurt = (self._peer(aid, msg.get(k)) if t["act"] == "debate" else None for k in ("ally", "hurt"))
        d = self.st["diary"]
        if ally and [aid, ally] not in d["allies"]: d["allies"].append([aid, ally])
        if hurt: d["hurt"].append([aid, hurt])
        if isinstance(msg.get("joke"), str) and msg["joke"].strip() and t["act"] == "debate": d["jokes"].append(" ".join(msg["joke"].split())[:60])
        self._answer_first(aid, text)
        self.log({"debate": "speak", "heckle": "heckle", "farewell": "farewell"}[t["act"]], agent=aid, to=self._peer(aid, msg.get("to")), text=text,
                 option=option, flip=flip, doze=t.get("doze"), ally=ally, hurt=hurt)

    def _answer_first(self, aid, text):
        """Whoever was called by her name and has not spoken yet in this round, speaks next."""
        q = self.st["queue"]
        i = next((i for i, x in enumerate(q) if x["act"] == "debate" and x["agent"] != aid and re.search(rf"(?<!\w)[ולבשה]?{re.escape(self.agents[x['agent']]['name'])}(?!\w)", text)), None)
        if i: q.insert(0, q.pop(i))

    def _option(self, v): return v if type(v) is int and 0 <= v < len(self.options()) else None

    def _grab(self, aid, msg, text):
        t, to = self._task(aid), self._peer(aid, msg.get("to"))
        if not t or t["act"] != "debate" or t.get("said"): return "not your turn"
        if not self.can_grab(aid): return "no more microphone grabs"
        if to not in self.st["stage"]: return "the microphone can only be grabbed from someone on stage"
        self.topic["grabbed"].append(aid); self.topic["round_grabs"] += 1; self.topic["pending"] = {"by": aid, "to": to}
        self.log("grab", agent=aid, to=to, text=text)

    def _reply(self, aid, msg, text):
        p = (self.topic or {}).get("pending")
        if not p or p["to"] != aid: return "nobody asked for your microphone"
        self.topic["pending"] = None
        if msg["type"] == "refuse" and self._task(p["by"]): self._task(p["by"])["refused"] = 1
        if msg["type"] == "yield": self.st["diary"]["hurt"].append([aid, p["by"]])
        self.log(msg["type"], agent=aid, to=p["by"], text=text)

    def _vote(self, aid, msg, text):
        t = self._task(aid)
        if not t or t["act"] != "vote" or aid in self.topic["votes"]: return "not your turn"
        option = self._option(msg.get("option"))
        if option is None: return "option must be one of the options"
        self.topic["votes"][aid] = option
        old = self.topic["stances"].get(aid)
        self.log("vote", agent=aid, option=option, label=self.options()[option], text=text, flip=(old is not None and old != option) or None)
