import secrets, re, json, time
from flask import render_template, flash
from werkzeug.exceptions import HTTPException
from urllib.parse import urlsplit
import os, csv, io, hmac, hashlib, base64, random, requests, datetime as dt
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
from urllib.parse import urlencode
from flask import Flask, request, redirect, session, abort, jsonify, Response
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import create_engine, text
from cryptography.fernet import Fernet

APP_ID = os.getenv("IG_APP_ID")
APP_SECRET = os.getenv("IG_APP_SECRET")
VERIFY_TOKEN = os.getenv("VERIFY_TOKEN")
BASE_URL = os.getenv("BASE_URL", "").rstrip("/")
SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_hex(32)
G = os.getenv("GRAPH_API_BASE", "https://graph.instagram.com/v25.0").rstrip("/")
SCOPES = ",".join(
    [
        "instagram_business_basic",
        "instagram_business_manage_comments",
        "instagram_business_manage_messages",
        "instagram_business_content_publish",
    ]
)

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config.update(
    SESSION_COOKIE_SECURE=BASE_URL.startswith("https"),
    SESSION_COOKIE_HTTPONLY=True,
    PERMANENT_SESSION_LIFETIME=dt.timedelta(days=7),
    SESSION_COOKIE_SAMESITE="Lax",
)
# ---------- DB (SQLite in /tmp for Vercel, Postgres via DATABASE_URL) ----------
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
serverless = bool(os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME"))
URL = os.getenv("DATABASE_URL") or (
    "sqlite:////tmp/studio.db" if serverless else "sqlite:///studio.db"
)
URL = URL.replace("postgres://", "postgresql://")
# Block the legacy public credential even when inherited from the hosting project.
safe_secret = (
    bool(APP_SECRET)
    and hashlib.sha256(APP_SECRET.encode()).hexdigest()
    != "97277f9c8e5459142c080d56e22e87a6457a26c47dfb3bd2da6669a9c45b3b54"
)
ready = bool(
    APP_ID
    and safe_secret
    and VERIFY_TOKEN
    and BASE_URL.startswith("https://")
    and len(os.getenv("SECRET_KEY", "")) >= 32
    and (not serverless or (URL.startswith("postgresql") and os.getenv("CRON_SECRET")))
)
# Keep SQLAlchemy on the driver installed in requirements.txt.
if URL.startswith("postgresql://"):
    URL = URL.replace("postgresql://", "postgresql+psycopg2://", 1)
eng = create_engine(
    URL,
    connect_args={"check_same_thread": False} if URL.startswith("sqlite") else {},
    pool_pre_ping=True,
)
PK = (
    "serial primary key"
    if URL.startswith("postgresql")
    else "integer primary key autoincrement"
)


def q(sql, one=False, **a):
    with eng.begin() as c:
        r = c.execute(text(sql), a)
        if not r.returns_rows:
            return None
        rows = [dict(x._mapping) for x in r]
        return (rows[0] if rows else None) if one else rows


# ---------- helpers ----------
F = Fernet(base64.urlsafe_b64encode(hashlib.sha256(SECRET_KEY.encode()).digest()))
enc = lambda s: F.encrypt(s.encode()).decode()
dec = lambda s: F.decrypt(s.encode()).decode()
now = lambda: dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def init_db():
    for sql in [
        "create table if not exists accounts(ig_id text primary key, username text, token text, refreshed text, synced text)",
        f"create table if not exists flows(id {PK},ig_id text,keyword text,media_id text,comment_reply text,dm_text text,active integer default 1)",
        f"create table if not exists queue(id {PK},ig_id text,image_url text,caption text,run_at text,status text default 'pending',container text,started text,claimed text)",
        "create table if not exists feed(ig_id text,media_id text,caption text,image_url text,ts text,primary key(ig_id,media_id))",
        "create table if not exists inbox(ig_id text,ref text,username text,body text,ts text,status text,primary key(ig_id,ref))",
        f"create table if not exists activity(id {PK},ig_id text,ts text,kind text,keyword text,msg text)",
        "create table if not exists events(ig_id text,ref text,payload text,ts text,state text,claimed text,primary key(ig_id,ref))",
        "create table if not exists cooldown(ig_id text,uid text,ts text,primary key(ig_id,uid))",
    ]:
        q(sql)


@app.before_request
def guard():
    if request.endpoint in (None, "static", "home", "legal", "health") or (
        request.endpoint == "webhook" and request.method == "GET" and VERIFY_TOKEN
    ):
        return
    if not ready:
        if request.endpoint in ("login", "callback"):
            return render_template("home.html", pending=True, ready=False), 503
        abort(503, "Instagram connection is pending. Please try again later.")
    if request.method == "POST" and request.endpoint != "webhook":
        if not session.get("csrf") or request.form.get("csrf") != session["csrf"]:
            abort(403)
    if not app.config.get("INITIALIZED"):
        init_db()
        app.config["INITIALIZED"] = True


@app.after_request
def headers(r):
    r.headers.update(
        {
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'self'; img-src 'self' https:; style-src 'self' 'unsafe-inline'; base-uri 'none'; object-src 'none'",
        }
    )
    return r


@app.errorhandler(Exception)
def problem(e):
    if isinstance(e, HTTPException):
        return render_template("home.html", error=e.description, ready=ready), e.code
    app.logger.error("Request failed (%s)", type(e).__name__)
    return (
        render_template(
            "home.html",
            error="Service unavailable. Check your database and configuration.",
            ready=ready,
        ),
        500,
    )


def me():
    u = q("select * from accounts where ig_id=:i", one=True, i=session.get("ig"))
    if not u:
        session.clear()
        abort(401)
    return u


def graph(path, tok=None, method="GET", **kwargs):
    try:
        headers = {"Authorization": "Bearer " + tok} if tok else {}
        r = requests.request(
            method,
            path if path.startswith("https://") else G + "/" + path,
            headers=headers,
            timeout=10,
            **kwargs,
        )
        data = r.json()
        if r.ok and isinstance(data, dict) and "error" not in data:
            return data
        return {
            "error": "Instagram rejected the request (HTTP %s). Check permissions and inputs."
            % r.status_code
        }
    except (ValueError, requests.RequestException):
        return {
            "error": "No confirmation from Instagram. Check your account before retrying."
        }


@app.get("/health")
def health():
    database = "pending"
    if URL.startswith("postgresql"):
        try:
            q("select 1")
            database = "connected"
        except Exception:
            database = "unavailable"
    return jsonify(database=database, configured=ready, meta_secret_ready=safe_secret)


@app.get("/")
def home():
    if ready and session.get("ig"):
        return redirect("/dashboard")
    return render_template("home.html", ready=ready)


@app.get("/privacy")
@app.get("/data-deletion")
def legal():
    return render_template("home.html", legal=True)


@app.get("/login")
def login():
    session["state"] = secrets.token_urlsafe()
    session["login_started"] = int(time.time())
    return redirect(
        "https://www.instagram.com/oauth/authorize?"
        + urlencode(
            dict(
                client_id=APP_ID,
                redirect_uri=BASE_URL + "/callback",
                response_type="code",
                scope=SCOPES,
                state=session["state"],
                enable_fb_login=0,
                force_authentication=1 if request.args.get("switch") == "1" else 0,
            )
        )
    )


@app.get("/callback")
def callback():
    state = session.pop("state", None)
    started = session.pop("login_started", 0)
    if not state or state != request.args.get("state") or time.time() - started > 600:
        abort(400, "Sign-in expired. Start again in the same browser.")
    if request.args.get("error") or not request.args.get("code"):
        abort(400, "Login cancelled or expired. Connect again.")
    short = graph(
        "https://api.instagram.com/oauth/access_token",
        method="POST",
        data=dict(
            client_id=APP_ID,
            client_secret=APP_SECRET,
            grant_type="authorization_code",
            redirect_uri=BASE_URL + "/callback",
            code=request.args["code"],
        ),
    )
    if not short.get("access_token"):
        abort(400, "Instagram login failed. Check redirect URI and tester access.")
    tok = graph(
        "https://graph.instagram.com/access_token",
        params=dict(
            grant_type="ig_exchange_token",
            client_secret=APP_SECRET,
            access_token=short["access_token"],
        ),
    ).get("access_token")
    if not tok:
        abort(400, "Token exchange failed. Check Instagram app credentials.")
    p = graph("me", tok, params={"fields": "user_id,username"})
    if not p.get("user_id") or not p.get("username"):
        abort(400, "Check professional account permissions.")
    i = str(p["user_id"])
    if not graph(
        i + "/subscribed_apps",
        tok,
        "POST",
        data={"subscribed_fields": "comments,messages"},
    ).get("success"):
        abort(
            400, "Webhook subscription failed. Check comments and messages permissions."
        )
    q(
        """insert into accounts(ig_id,username,token,refreshed) values(:i,:u,:t,:n)
 on conflict(ig_id) do update set username=:u,token=:t,refreshed=:n""",
        i=i,
        u=p["username"],
        t=enc(tok),
        n=now(),
    )
    session.clear()
    session.update(ig=i, csrf=secrets.token_urlsafe())
    session.permanent = True
    return redirect("/dashboard")


@app.post("/logout")
def logout():
    session.clear()
    return redirect("/")


@app.post("/disconnect")
def disconnect():
    u = me()
    i = u["ig_id"]
    result = graph(i + "/subscribed_apps", dec(u["token"]), "DELETE")
    with eng.begin() as c:
        for table in "accounts flows queue feed inbox activity events cooldown".split():
            c.execute(text(f"delete from {table} where ig_id=:i"), {"i": i})
    session.clear()
    if not result.get("success"):
        flash(
            "Local data deleted. Remove the app in Instagram settings to revoke access."
        )
    return redirect("/")


def back(msg, tab="overview"):
    flash(msg)
    return redirect("/dashboard?tab=" + tab)


def record(i, kind, msg, k=""):
    q(
        "insert into activity(ig_id,ts,kind,keyword,msg) values(:i,:n,:kind,:k,:m)",
        i=i,
        n=now(),
        kind=kind,
        k=k,
        m=msg,
    )


@app.post("/api/sync")
def sync():
    u = me()
    i = u["ig_id"]
    data = graph(
        i + "/media",
        dec(u["token"]),
        params=dict(
            fields="id,caption,thumbnail_url,media_url,timestamp,comments.limit(25){id,from,text,timestamp}",
            limit=20,
        ),
    )
    if "data" not in data:
        return back(data.get("error", "Sync unavailable"), "inbox")
    count = 0
    for m in data["data"]:
        q(
            """insert into feed values(:i,:mid,:cap,:url,:ts) on conflict(ig_id,media_id) do update set caption=:cap,image_url=:url""",
            i=i,
            mid=m["id"],
            cap=m.get("caption", ""),
            url=m.get("thumbnail_url") or m.get("media_url", ""),
            ts=m["timestamp"][:19],
        )
        for c in m.get("comments", {}).get("data", []):
            q(
                """insert into inbox values(:i,:ref,:u,:b,:ts,'Imported') on conflict(ig_id,ref) do nothing""",
                i=i,
                ref=c["id"],
                u=(c.get("from") or {}).get("username", "visitor"),
                b=c.get("text", ""),
                ts=c["timestamp"][:19].replace("T", " "),
            )
            count += 1
    q("update accounts set synced=:n where ig_id=:i", n=now(), i=i)
    return back(f"Checked {len(data['data'])} posts and {count} comments.", "inbox")


def match(i, body, mid):
    for r in q(
        "select * from flows where ig_id=:i and active=1 and (media_id='' or media_id=:mid) order by media_id desc,id",
        i=i,
        mid=mid,
    ):
        for k in r["keyword"].split(","):
            if re.search(r"(?<!\w)" + re.escape(k.strip()) + r"(?!\w)", body, re.I):
                return r, k.strip()
    return None, ""


def fill(s, name):
    return (
        random.choice([x.strip() for x in s.splitlines() if x.strip()]).replace(
            "{username}", "@" + name if name else "there"
        )
        if s
        else ""
    )


@app.post("/rules")
def rule():
    i = me()["ig_id"]
    f = request.form
    k = ", ".join(
        dict.fromkeys(x.strip().lower() for x in f["keyword"].split(",") if x.strip())
    )
    c, d, m = [f[a].strip() for a in ("comment_reply", "dm_text", "media_id")]
    if (
        not k
        or len(k) > 200
        or not (c or d)
        or max(len(c), len(d)) > 900
        or (m and not m.isdigit())
    ):
        return back(
            "Enter keywords and at least one response within the limits.", "rules"
        )
    args = dict(i=i, k=k, c=c, d=d, m=m)
    if f.get("id"):
        q(
            "update flows set keyword=:k,comment_reply=:c,dm_text=:d,media_id=:m where id=:r and ig_id=:i",
            r=int(f["id"]),
            **args,
        )
    else:
        q(
            "insert into flows(ig_id,keyword,comment_reply,dm_text,media_id) values(:i,:k,:c,:d,:m)",
            **args,
        )
    return back("Rule saved.", "rules")


@app.post("/rules/<int:r>/<act>")
def change(r, act):
    if act not in ("delete", "toggle"):
        abort(404)
    q(
        ("delete from flows" if act == "delete" else "update flows set active=1-active")
        + " where id=:r and ig_id=:i",
        i=me()["ig_id"],
        r=r,
    )
    return back("Rule updated.", "rules")


@app.post("/api/simulate")
def preview():
    r, k = match(me()["ig_id"], request.form["body"], request.form.get("media_id", ""))
    return jsonify(
        keyword=k,
        reply=fill(r["comment_reply"], "visitor") if r else "",
        dm=fill(r["dm_text"], "visitor") if r else "",
    )


@app.post("/schedule")
def schedule():
    i = me()["ig_id"]
    f = request.form
    try:
        t = dt.datetime.fromisoformat(f["run_at"])
        url = urlsplit(f["image_url"])
        if (
            not t.tzinfo
            or url.scheme != "https"
            or not url.hostname
            or url.username
            or len(f["caption"]) > 2200
            or t <= dt.datetime.now(dt.timezone.utc)
        ):
            raise ValueError
    except ValueError:
        return back("Use a public HTTPS image and a future date.", "planner")
    q(
        "insert into queue(ig_id,image_url,caption,run_at) values(:i,:u,:c,:t)",
        i=i,
        u=f["image_url"],
        c=f["caption"],
        t=t.astimezone(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
    )
    return back("Post scheduled.", "planner")


@app.post("/posts/<int:p>/<act>")
def post(p, act):
    if act == "retry":
        sql = "update queue set status='pending',container=null where status='failed'"
    elif act == "delete":
        sql = "delete from queue where status in ('failed','pending','processing')"
    else:
        abort(404)
    q(sql + " and ig_id=:i and id=:p", i=me()["ig_id"], p=p)
    return back("Schedule refreshed.", "planner")


def ago(**kw):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(**kw)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


@app.route("/webhook", methods=["GET", "POST"])
def webhook():
    if request.method == "GET":
        if (
            request.args.get("hub.mode") == "subscribe"
            and request.args.get("hub.verify_token") == VERIFY_TOKEN
        ):
            return Response(
                request.args.get("hub.challenge", ""), mimetype="text/plain"
            )
        abort(403)
    expected = (
        "sha256="
        + hmac.new(APP_SECRET.encode(), request.get_data(), hashlib.sha256).hexdigest()
    )
    if not hmac.compare_digest(
        request.headers.get("X-Hub-Signature-256", ""), expected
    ):
        abort(403)
    for e in request.json.get("entry", []):
        i = str(e.get("id", ""))
        if not q("select 1 from accounts where ig_id=:i", i=i):
            continue
        items = [
            (True, c["value"])
            for c in e.get("changes", [])
            if c.get("field") == "comments"
        ]
        items.extend((False, m) for m in e.get("messaging", []))
        for public, v in items:
            sender = v.get("from" if public else "sender") or {}
            uid = str(sender.get("id") or "")
            msg = v if public else v.get("message") or {}
            ref = msg.get("id" if public else "mid")
            if (
                not uid
                or uid == i
                or msg.get("is_echo")
                or not ref
                or not msg.get("text")
            ):
                continue
            if (
                not public
                and v.get("timestamp")
                and float(v["timestamp"]) / 1000
                < dt.datetime.now(dt.timezone.utc).timestamp() - 86400
            ):
                continue
            payload = dict(
                public=public,
                uid=uid,
                name=sender.get("username", ""),
                body=msg["text"],
                mid=str((v.get("media") or {}).get("id", "")),
            )
            q(
                "insert into events(ig_id,ref,payload,ts,state) values(:i,:r,:p,:n,'new') on conflict(ig_id,ref) do nothing",
                i=i,
                r=str(ref),
                p=enc(json.dumps(payload)),
                n=now(),
            )
    if serverless:
        process_events()
    return "ok"


def respond(i, ref, tok, public, uid, name, body, mid):
    r, k = match(i, body, mid)
    outcomes = []
    if r and public and r["comment_reply"]:
        res = graph(
            ref + "/replies",
            tok,
            "POST",
            data={"message": fill(r["comment_reply"], name)},
        )
        ok = bool(res.get("id"))
        record(
            i,
            "Reply" if ok else "Error",
            "Reply to @" + name if ok else res.get("error", "Reply unconfirmed"),
            k,
        )
        outcomes.append("Replied" if ok else "Reply failed")
    if r and r["dm_text"]:
        claim = q(
            """insert into cooldown values(:i,:u,:n) on conflict(ig_id,uid)
   do update set ts=:n where cooldown.ts<=:cut returning uid""",
            i=i,
            u=uid,
            n=now(),
            cut=ago(hours=24),
        )
        if claim:
            res = graph(
                i + "/messages",
                tok,
                "POST",
                json={
                    "recipient": {"comment_id": ref} if public else {"id": uid},
                    "message": {"text": fill(r["dm_text"], name)},
                },
            )
            ok = bool(res.get("message_id"))
            record(
                i,
                "DM" if ok else "Error",
                "Private reply" if ok else res.get("error", "DM unconfirmed"),
                k,
            )
            outcomes.append("DM sent" if ok else "DM failed")
        else:
            outcomes.append("DM cooldown")
    if public:
        q(
            """insert into inbox values(:i,:r,:u,:b,:n,:s) on conflict(ig_id,ref) do update set status=:s""",
            i=i,
            r=ref,
            u=name or "visitor",
            b=body,
            n=now(),
            s=" · ".join(outcomes) or "Received",
        )


def publish(p, tok):
    i = p["ig_id"]
    cid = p["container"]
    if not cid:
        res = graph(
            i + "/media",
            tok,
            "POST",
            data={"image_url": p["image_url"], "caption": p["caption"]},
        )
        cid = res.get("id")
        if cid:
            q(
                "update queue set container=:c,started=:n where id=:p",
                c=cid,
                n=now(),
                p=p["id"],
            )
    if cid:
        res = graph(str(cid), tok, params={"fields": "status_code"})
        if res.get("status_code") == "IN_PROGRESS" and (
            not p["started"] or p["started"] > ago(minutes=30)
        ):
            return "processing"
        if res.get("status_code") == "FINISHED":
            res = graph(i + "/media_publish", tok, "POST", data={"creation_id": cid})
            if res.get("id"):
                record(i, "Post", "Published post " + str(res["id"]))
                return "published"
    record(i, "Error", res.get("error", "Image processing failed. Check the JPEG URL."))
    return "failed"


def work():
    init_db()
    for row in q(
        "update events set state='done',payload='' where state='running' and claimed<:cut returning ig_id",
        cut=ago(minutes=10),
    ):
        record(
            row["ig_id"],
            "Error",
            "Interrupted delivery. Check Instagram before replying.",
        )
    for row in q(
        "update queue set status='failed' where status='publishing' and claimed<:cut returning ig_id",
        cut=ago(minutes=10),
    ):
        record(
            row["ig_id"],
            "Error",
            "Interrupted publication. Check Instagram before retrying.",
        )
    process_events()
    process_posts()


def process_events():
    for e in q("select * from events where state='new' order by ts limit 20"):
        i, r = e["ig_id"], e["ref"]
        if not q(
            "update events set state='running',claimed=:stamp where ig_id=:i and ref=:r and state='new' returning ref",
            stamp=now(),
            i=i,
            r=r,
        ):
            continue
        try:
            u = q("select token from accounts where ig_id=:i", one=True, i=i)
            if u and e["ts"] > ago(hours=23):
                respond(i, r, dec(u["token"]), **json.loads(dec(e["payload"])))
        except Exception:
            record(
                i, "Error", "Event could not finish. Check Instagram before responding."
            )
        q(
            "update events set state='done',payload='' where ig_id=:i and ref=:r",
            i=i,
            r=r,
        )


def process_posts():
    for p in q(
        "select * from queue where status in ('pending','processing') and run_at<=:n order by run_at limit 5",
        n=now(),
    ):
        if not q(
            "update queue set status='publishing',claimed=:stamp where id=:p and status=:s returning id",
            stamp=now(),
            p=p["id"],
            s=p["status"],
        ):
            continue
        try:
            u = q("select token from accounts where ig_id=:i", one=True, i=p["ig_id"])
            status = publish(p, dec(u["token"]))
        except Exception:
            status = "failed"
        q("update queue set status=:s where id=:p", s=status, p=p["id"])
    for u in q("select * from accounts where refreshed<:cut limit 5", cut=ago(days=30)):
        i = u["ig_id"]
        try:
            token = graph(
                "https://graph.instagram.com/refresh_access_token",
                params={
                    "grant_type": "ig_refresh_token",
                    "access_token": dec(u["token"]),
                },
            )["access_token"]
            q(
                "update accounts set token=:t,refreshed=:n where ig_id=:i and token=:old",
                t=enc(token),
                n=now(),
                i=i,
                old=u["token"],
            )
        except Exception:
            record(i, "Error", "Token refresh failed. Reconnect Instagram.")
            q(
                "update accounts set refreshed=:n where ig_id=:i and token=:old",
                n=ago(days=29),
                i=i,
                old=u["token"],
            )
    q("delete from events where state='done' and ts<:cut", cut=ago(days=14))


@app.get("/jobs")
def jobs():
    secret = os.getenv("CRON_SECRET")
    if not secret or not hmac.compare_digest(
        request.headers.get("Authorization", ""), "Bearer " + secret
    ):
        abort(403)
    work()
    return jsonify(ok=True)


@app.get("/export.csv")
def export():
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["UTC", "Type", "Keyword", "Details"])
    for row in q(
        "select ts,kind,keyword,msg from activity where ig_id=:i order by id desc",
        i=me()["ig_id"],
    ):
        w.writerow(
            [
                "'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v
                for v in row.values()
            ]
        )
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=activity.csv"},
    )


@app.get("/dashboard")
def dashboard():
    u = me()
    i = u["ig_id"]

    def rows(sql):
        return q(sql, i=i)

    rules = rows("select * from flows where ig_id=:i order by id desc")
    days = [dt.date.fromisoformat(ago(days=n)[:10]) for n in reversed(range(7))]
    stats = q(
        """select substr(ts,1,10) day,kind,count(*) n from activity where ig_id=:i and ts>=:d group by substr(ts,1,10),kind""",
        i=i,
        d=str(days[0]),
    )
    chart = [
        (
            day.strftime("%a"),
            sum(
                x["n"]
                for x in stats
                if x["day"] == str(day) and x["kind"] in ("Reply", "DM")
            ),
        )
        for day in days
    ]
    return render_template(
        "dashboard.html",
        tab=request.args.get("tab", "overview"),
        user=u,
        rules=rules,
        edit=next((r for r in rules if str(r["id"]) == request.args.get("edit")), {}),
        chart=chart,
        peak=max(1, max(x[1] for x in chart)),
        counts=[
            sum(x["n"] for x in stats if x["kind"] == kind)
            for kind in ("Reply", "DM", "Error")
        ],
        comments=rows("select * from inbox where ig_id=:i order by ts desc limit 100"),
        feed=rows("select * from feed where ig_id=:i order by ts desc limit 50"),
        posts=rows("select * from queue where ig_id=:i order by run_at desc"),
        logs=rows("select * from activity where ig_id=:i order by id desc limit 80"),
        top=rows(
            "select keyword,count(*) n from activity where ig_id=:i and kind in ('Reply','DM') group by keyword order by n desc limit 5"
        ),
    )


if ready and not serverless and os.getenv("RUN_WORKER", "1") == "1":
    scheduler = BackgroundScheduler()
    scheduler.add_job(work, "interval", seconds=10, max_instances=1)
    scheduler.start()

if __name__ == "__main__":
    app.run(port=5000)
