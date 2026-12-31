"""Opt-in football notifications. One poll leader across all processes."""

import base64
import hashlib
import json
import logging
import re
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests
from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import APIRouter, Header, HTTPException
from py_vapid import Vapid
from pywebpush import webpush, WebPushException

from chat_jobs import authorize, connect

router = APIRouter(prefix="/match-push")
log = logging.getLogger("match-push")
stop = threading.Event()
leagues = {"ksa.1", "eng.1", "esp.1", "ita.1", "ger.1", "fra.1"}
hosts = {
    "fcm.googleapis.com",
    "updates.push.services.mozilla.com",
    "web.push.apple.com",
}
options = {"reminders", "goals", "highlights"}


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS fb_push_config (
        id integer PRIMARY KEY, pem bytea NOT NULL, checked bigint DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS fb_push_devices (
        device text PRIMARY KEY, sub jsonb NOT NULL, prefs jsonb NOT NULL,
        state jsonb DEFAULT '{}', changed timestamptz DEFAULT now())""")
    if not db.execute("SELECT 1 FROM fb_push_config WHERE id=1").fetchone():
        v = Vapid()
        v.generate_keys()
        db.execute(
            "INSERT INTO fb_push_config(id,pem) VALUES (1,%s) ON CONFLICT DO NOTHING",
            (v.private_pem(),),
        )


def signer(db):
    return Vapid.from_pem(
        bytes(db.execute("SELECT pem FROM fb_push_config WHERE id=1").fetchone()["pem"])
    )


def public(v):
    raw = v.public_key.public_bytes(
        ser.Encoding.X962, ser.PublicFormat.UncompressedPoint
    )
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def validate(sub):
    endpoint = sub["endpoint"]
    u = urlsplit(endpoint)
    if (
        u.scheme != "https"
        or u.netloc not in hosts
        or not u.path.startswith("/")
        or len(u.path) < 12
        or len(endpoint) > 2048
        or u.fragment
        or "\\" in endpoint
    ):
        raise ValueError()
    keys = sub["keys"]
    for name, length in (("p256dh", 87), ("auth", 22)):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{%d}" % length, keys[name]):
            raise ValueError()
    ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), base64.urlsafe_b64decode(keys["p256dh"] + "=")
    )
    return {"endpoint": endpoint, "keys": {k: keys[k] for k in ("auth", "p256dh")}}


def preferences(data):
    teams = data["teams"]
    if not isinstance(teams, list) or not 1 <= len(teams) <= 20:
        raise ValueError()
    selected = {}
    for team in teams:
        if team["league"] not in leagues or not re.fullmatch(r"[0-9]{1,9}", team["id"]):
            raise ValueError()
        selected[team["id"]] = team["league"]
    flags = {k: data.get(k) is True for k in options}
    if not any(flags.values()):
        raise ValueError()
    return dict(flags, teams=selected, en=data.get("language") == "en")


class NoRedirect(requests.Session):
    def post(self, url, **kw):
        kw["allow_redirects"] = False
        return super().post(url, **kw)


def send(sub, key, message):
    try:
        with NoRedirect() as session:
            response = webpush(
                sub,
                data=json.dumps(message),
                vapid_private_key=key,
                vapid_claims={"sub": "mailto:info@aifball.com"},
                requests_session=session,
                timeout=6,
                ttl=300,
            )
        return response.status_code
    except WebPushException as exc:
        return exc.response.status_code if exc.response is not None else 503
    except Exception:
        return 503


@router.post("/device")
def device(data: dict, authorization: str = Header(default="")):
    authorize(authorization)
    with connect() as db:
        setup(db)
        action = data.get("action")
        if action == "key":
            return {"key": public(signer(db))}
        try:
            sub = validate(data["subscription"])
            ident = hashlib.sha256(sub["endpoint"].encode()).hexdigest()
            prefs = preferences(data) if action == "save" else None
        except (ValueError, TypeError, KeyError, AttributeError):
            raise HTTPException(400, "Invalid subscription or preferences")
        if action == "remove":
            db.execute(
                "DELETE FROM fb_push_devices WHERE device=%s AND sub=%s::jsonb",
                (ident, json.dumps(sub)),
            )
        elif action == "save":
            row = db.execute(
                """INSERT INTO fb_push_devices(device,sub,prefs) VALUES(%s,%s::jsonb,%s::jsonb)
                ON CONFLICT(device) DO UPDATE SET prefs=excluded.prefs, changed=now()
                WHERE fb_push_devices.sub=excluded.sub RETURNING device""",
                (ident, json.dumps(sub), json.dumps(prefs)),
            ).fetchone()
            if not row:
                raise HTTPException(409, "Subscription mismatch")
        elif action == "status":
            row = db.execute(
                "SELECT prefs FROM fb_push_devices WHERE device=%s AND sub=%s::jsonb",
                (ident, json.dumps(sub)),
            ).fetchone()
            return {"active": bool(row)}
        else:
            raise HTTPException(400, "Unknown operation")
        return {"ok": True}


def matches(league, now):
    # The football scoreboard accepts a single date. Include both UTC
    # days when the alert window crosses midnight, without duplicate events.
    dates = sorted({
        datetime.fromtimestamp(now + offset, timezone.utc).strftime("%Y%m%d")
        for offset in (-14400, 900)
    })
    events = {}
    for day in dates:
        try:
            response = requests.get(
                f"https://site.api.espn.com/apis/site/v2/sports/soccer/{league}/scoreboard",
                params={"dates": day, "limit": 150},
                timeout=7,
            )
            response.raise_for_status()
            rows = response.json()["events"]
            if not isinstance(rows, list):
                raise ValueError()
            for row in rows:
                if isinstance(row, dict) and row.get("id"):
                    events[str(row["id"])] = row
        except (requests.RequestException, KeyError, TypeError, ValueError):
            log.warning("Scoreboard unavailable for %s on %s", league, day)
    for e in events.values():
        try:
            start = datetime.fromisoformat(e["date"].replace("Z", "+00:00")).timestamp()
            status = e["status"]["type"]
            phase = status["state"]
            if not -14400 <= start - now <= 900 or phase not in ("pre", "in", "post"):
                continue
            if phase == "pre" and status["name"] != "STATUS_SCHEDULED":
                continue
            if phase == "post" and not status.get("completed"):
                continue
            sides = {x["homeAway"]: x for x in e["competitions"][0]["competitors"]}
            pair = [sides["home"], sides["away"]]
            ids = [str(x["team"]["id"]) for x in pair]
            names = [x["team"]["displayName"] for x in pair]
            if any("israel" in name.lower() for name in names):
                continue
            score = [int(x["score"]) for x in pair] if phase != "pre" else [0, 0]
            yield str(e["id"]), ids, names, start, phase, score
        except (TypeError, IndexError, KeyError, ValueError):
            continue


def update(old, start, phase, score, prefs, now):
    # First sight of a match already underway establishes a baseline.
    state = dict(old, phase=phase, score=score, start=start)
    if old.get("phase") == "post" or (old.get("phase") == "in" and phase == "pre"):
        return old, None
    en = prefs["en"]

    def label(ar, english):
        return english if en else ar

    if (
        phase == "pre"
        and 0 < start - now <= 900
        and old.get("reminded") != start
        and prefs["reminders"]
    ):
        state["reminded"] = start
        mins = int((start - now + 59) // 60)
        return state, label(f"باقي على المباراة {mins} د", f"Kickoff in {mins} min")
    if phase == "in":
        if old and sum(score) > sum(old["score"]) and prefs["goals"]:
            return state, label("هدف!", "Goal!")
        if old.get("phase") == "pre" and prefs["reminders"]:
            return state, label("بدأت المباراة", "Kickoff")
    if phase == "post" and old.get("phase") == "in":
        if prefs["highlights"]:
            return state, label(
                "انتهت المباراة · ابحث عن الملخص في فوتبلاي",
                "Full time · Search highlights in AiFBall",
            )
        if prefs["goals"]:
            return state, label("نهاية المباراة", "Full time")
    return state, None


def poll():
    now = int(time.time())
    with connect() as db:
        db.autocommit = True
        if not db.execute("SELECT pg_try_advisory_lock(804721093) AS ok").fetchone()[
            "ok"
        ]:
            return
        setup(db)
        if not db.execute(
            "UPDATE fb_push_config SET checked=%s WHERE id=1 AND checked<%s RETURNING id",
            (now, now - 35),
        ).fetchone():
            return
        rows = db.execute("SELECT * FROM fb_push_devices").fetchall()
        if not rows:
            return
        key = signer(db)
        games = {}
        for league in {
            code for row in rows for code in row["prefs"]["teams"].values()
        } & leagues:
            try:
                games[league] = list(matches(league, now))
            except Exception:
                log.warning("Scoreboard unavailable for %s", league)
        for row in rows:
            prefs = row["prefs"]
            state = {k: v for k, v in row["state"].items() if now - v["start"] < 86400}
            for league in set(prefs["teams"].values()):
                for gid, ids, names, start, phase, score in games.get(league, []):
                    if not any(prefs["teams"].get(i) == league for i in ids):
                        continue
                    next_state, title = update(
                        state.get(gid, {}), start, phase, score, prefs, now
                    )
                    if (
                        title
                        and db.execute(
                            "SELECT 1 FROM fb_push_devices WHERE device=%s AND changed=%s",
                            (row["device"], row["changed"]),
                        ).fetchone()
                    ):
                        middle = (
                            " × " if phase == "pre" else f" {score[0]} – {score[1]} "
                        )
                        msg = {
                            "title": title,
                            "body": middle.join(names),
                            "tag": f"match-{gid}-{phase}-{score[0]}-{score[1]}",
                        }
                        status = send(row["sub"], key, msg)
                        if status in (404, 410):
                            db.execute(
                                "DELETE FROM fb_push_devices WHERE device=%s",
                                (row["device"],),
                            )
                            break
                        if not 200 <= status < 300:
                            log.warning("Push provider status %s", status)
                            continue
                    state[gid] = next_state
            if state != row["state"]:
                db.execute(
                    "UPDATE fb_push_devices SET state=%s::jsonb WHERE device=%s AND changed=%s",
                    (json.dumps(state), row["device"], row["changed"]),
                )


def worker():
    while not stop.is_set():
        try:
            poll()
        except Exception:
            log.warning("Match notifications temporarily unavailable")
        stop.wait(45)
