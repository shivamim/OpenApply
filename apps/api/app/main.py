"""OpenApply single-service web application and API."""
import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from . import db as storage
from . import engine, agent
from .security import RequestLimit
from .links import clean_link, canonical_key
from .intelligence import extract_skills, match, resume_text, ai_skills
from .sources import configured_sources
from .geography import FRESHNESS_SQL, country as country_code, job_meta, read_list, active, timestamp
from .countries import COUNTRIES

ROOT=Path(__file__).resolve().parents[2]
WEB=ROOT/"web"/"static"
COOKIE="openapply_session"
PRODUCTION=os.getenv("ENVIRONMENT","development")=="production"
SESSION_TTL=7*86400
STATUSES={"saved","drafted","ready","applied","interview","offer","rejected","withdrawn","needs_review","submitting"}

@asynccontextmanager
async def lifespan(app):
    if PRODUCTION:
        from urllib.parse import urlsplit
        origin=os.getenv("PUBLIC_ORIGIN","")
        parsed=urlsplit(origin)
        if parsed.scheme!="https" or not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
            raise RuntimeError("Production requires an exact HTTPS PUBLIC_ORIGIN without path/query")
    if registration_mode()=="invite" and len(os.getenv("REGISTRATION_INVITE",""))<20:
        raise RuntimeError("Invite registration requires REGISTRATION_INVITE of at least 20 characters")
    storage.init()
    tasks=[asyncio.create_task(engine.worker()),asyncio.create_task(agent.worker())] if os.getenv("ENABLE_WORKER","true")=="true" else []
    try:yield
    finally:
        for task in tasks:task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):await task

app=FastAPI(title="OpenApply",version="4.0.0",lifespan=lifespan,docs_url="/api/docs" if not PRODUCTION else None,redoc_url=None)
app.mount("/static",StaticFiles(directory=WEB),name="static")
app.add_middleware(RequestLimit)

@app.middleware("http")
async def security_headers(request,call_next):
    if request.method not in {"GET","HEAD","OPTIONS"}:
        origin=request.headers.get("origin")
        expected=os.getenv("PUBLIC_ORIGIN","") or str(request.base_url).rstrip("/")
        if origin and origin!=expected:
            return JSONResponse({"detail":"Cross-origin request rejected"},403)
        # Enforce limits before multipart parsing.
        try:
            if int(request.headers.get("content-length","0"))>6_000_000:
                return JSONResponse({"detail":"Request too large"},413)
        except ValueError:return JSONResponse({"detail":"Invalid Content-Length"},400)
    response=await call_next(request)
    response.headers["X-Content-Type-Options"]="nosniff"
    response.headers["X-Frame-Options"]="DENY"
    response.headers["Referrer-Policy"]="no-referrer"
    response.headers["Content-Security-Policy"]="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    response.headers["Permissions-Policy"]="camera=(), microphone=(), geolocation=()"
    if PRODUCTION:response.headers["Strict-Transport-Security"]="max-age=31536000"
    if request.url.path.startswith("/api/"):response.headers["Cache-Control"]="no-store"
    return response

@app.get("/",include_in_schema=False)
def home():return FileResponse(WEB/"index.html")
@app.get("/api/health")
def health():
    try:
        with storage.db() as con:con.execute("SELECT COUNT(*) FROM users").fetchone()
    except sqlite3.Error:raise HTTPException(503,"Database unavailable") from None
    return {"status":"ok","version":"4.0.0"}

def password_hash(password,salt=None):
    salt=salt or secrets.token_bytes(16)
    digest=hashlib.scrypt(password.encode(),salt=salt,n=2**14,r=8,p=1,dklen=32)
    return salt.hex()+":"+digest.hex()
def valid_password(password,stored):
    try:return hmac.compare_digest(password_hash(password,bytes.fromhex(stored.split(":")[0])),stored)
    except (ValueError,TypeError):return False
def token_hash(token):return hashlib.sha256(token.encode()).hexdigest()

def limit(key,max_hits,seconds):
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        stamp=storage.now()
        row=con.execute("SELECT hits,expires FROM auth_attempts WHERE key=?",(key,)).fetchone()
        if row and row["expires"]>stamp:
            if row["hits"]>=max_hits:raise HTTPException(429,"Too many requests; try again later")
            con.execute("UPDATE auth_attempts SET hits=hits+1 WHERE key=?",(key,))
        else:con.execute("INSERT INTO auth_attempts(key,hits,expires) VALUES(?,1,?) ON CONFLICT(key) DO UPDATE SET hits=1,expires=excluded.expires",(key,stamp+seconds))

def session(request:Request):
    token=request.cookies.get(COOKIE,"")
    if not token:raise HTTPException(401,"Sign in required")
    with storage.db() as con:
        row=con.execute("SELECT s.token_hash,s.csrf,u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires>?",(token_hash(token),storage.now())).fetchone()
    if not row:raise HTTPException(401,"Session expired")
    if request.method not in {"GET","HEAD","OPTIONS"} and not hmac.compare_digest(request.headers.get("X-OpenApply-CSRF",""),row["csrf"]):
        raise HTTPException(403,"Invalid request token")
    return row

def issue_session(response,user_id):
    token=secrets.token_urlsafe(40);csrf=secrets.token_urlsafe(32)
    with storage.db() as con:
        con.execute("DELETE FROM sessions WHERE expires<=?",(storage.now(),))
        con.execute("INSERT INTO sessions(token_hash,user_id,csrf,expires) VALUES(?,?,?,?)",(token_hash(token),user_id,csrf,storage.now()+SESSION_TTL))
    response.set_cookie(COOKIE,token,max_age=SESSION_TTL,httponly=True,secure=PRODUCTION,samesite="strict",path="/")
    return {"csrf":csrf}

def registration_mode():
    value=os.getenv("REGISTRATION_MODE","closed" if PRODUCTION else "open").lower()
    return value if value in {"open","invite","closed"} else "closed"

@app.get("/api/auth/config")
def auth_config():return {"registration":registration_mode()}

class Auth(BaseModel):
    email:str=Field(min_length=5,max_length=254)
    password:str=Field(min_length=10,max_length=128)
    name:str=Field("",max_length=120)
    invite:str=Field("",max_length=200)
    @field_validator("email")
    @classmethod
    def email_format(cls,v):
        v=v.strip().lower()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",v):raise ValueError("Enter a valid email")
        return v

@app.post("/api/auth/signup")
def signup(body:Auth,request:Request,response:Response):
    limit("signup:"+str(request.client.host if request.client else "unknown"),8,3600)
    mode=registration_mode()
    if mode=="closed":raise HTTPException(403,"Registration is closed")
    if mode=="invite" and (len(os.getenv("REGISTRATION_INVITE",""))<20 or not hmac.compare_digest(body.invite.encode(),os.getenv("REGISTRATION_INVITE","").encode())):
        raise HTTPException(403,"Valid registration invitation required")
    if not body.name.strip():raise HTTPException(422,"Full name is required")
    try:
        with storage.db() as con:
            cur=con.execute("INSERT INTO users(email,password,name,profile,preferences,created) VALUES(?,?,?,?,?,?)",
                (body.email,password_hash(body.password),body.name.strip(),json.dumps(engine.DEFAULT_PROFILE),json.dumps(engine.DEFAULT_PREFS),storage.now()))
            uid=cur.lastrowid
            storage.event(con,uid,"account","Workspace created")
    except sqlite3.IntegrityError:raise HTTPException(409,"Unable to create account with this email")
    return issue_session(response,uid)

@app.post("/api/auth/login")
def login(body:Auth,request:Request,response:Response):
    limit("login-ip:"+str(request.client.host if request.client else "unknown"),30,900)
    limit("login-email:"+token_hash(body.email),10,900)
    with storage.db() as con:user=con.execute("SELECT * FROM users WHERE email=?",(body.email,)).fetchone()
    if not user or not valid_password(body.password,user["password"]):
        if not user:password_hash(body.password,b"\0"*16)
        raise HTTPException(401,"Invalid email or password")
    return issue_session(response,user["id"])

@app.post("/api/auth/logout")
def logout(response:Response,user=Depends(session)):
    with storage.db() as con:con.execute("DELETE FROM sessions WHERE token_hash=?",(user["token_hash"],))
    response.delete_cookie(COOKIE,path="/",secure=PRODUCTION,samesite="strict")
    return {"ok":True}

@app.get("/api/me")
def me(user=Depends(session)):
    profile,prefs=engine.user_data(user)
    return {"name":user["name"],"email":user["email"],"profile":profile,"preferences":prefs,"resume_filename":user["resume_name"],"csrf":user["csrf"],
            "last_run":user["last_run"],"next_run":user["next_run"],"sources":configured_sources(),"countries":COUNTRIES,"ai_available":bool(os.getenv("GROQ_API_KEY")),"authorized_boards":list(engine.authorized_boards())}

class Profile(BaseModel):
    name:str=Field(min_length=1,max_length=120)
    phone:str=Field("",max_length=40)
    skills:list[str]=Field(default_factory=list,max_length=100)
    verified:bool=False
    answers:dict[str,str]=Field(default_factory=dict,max_length=25)
    @field_validator("skills")
    @classmethod
    def skill_limit(cls,v):return list(dict.fromkeys(s.strip().lower()[:80] for s in v if s.strip()))
    @field_validator("answers")
    @classmethod
    def answer_limit(cls,v):
        if any(len(k)>80 or len(val)>500 for k,val in v.items()):raise ValueError("Screening answers too long")
        return v

@app.put("/api/profile")
def update_profile(body:Profile,user=Depends(session)):
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        latest=con.execute("SELECT * FROM users WHERE id=?",(user["id"],)).fetchone()
        if not latest:raise HTTPException(401,"Account removed")
        if not body.name.strip():raise HTTPException(422,"Enter your name")
        if body.verified and (not latest["resume"] or latest["resume"]!=user["resume"] or not re.fullmatch(r"[+()0-9 .-]{7,40}",body.phone.strip()) or not 7<=len(re.sub(r"\D","",body.phone))<=18):
            raise HTTPException(422,"Upload or re-confirm your current resume and enter a valid contact phone number")
        con.execute("UPDATE users SET name=?,profile=? WHERE id=?",(body.name.strip(),json.dumps(body.model_dump(exclude={"name"})),user["id"]))
        storage.event(con,user["id"],"profile","Career profile updated")
    return {"ok":True}

class Preferences(BaseModel):
    roles:list[str]=Field(min_length=1,max_length=10)
    locations:list[str]=Field(min_length=1,max_length=10)
    remote_only:bool=False
    experience_level:Literal["intern","junior","mid","senior"]="junior"
    min_match:int=Field(65,ge=0,le=100)
    schedule:bool=False
    interval_hours:int=Field(12,ge=6,le=48)
    mode:Literal["discover","review","auto"]="discover"
    daily_limit:int=Field(3,ge=1,le=10)
    ai_consent:bool=False
    auto_boards:list[str]=Field(default_factory=list,max_length=30)
    agentic_enabled:bool=False
    agent_paused:bool=False
    preparation_limit:int=Field(12,ge=1,le=30)
    ai_budget:int=Field(24,ge=0,le=60)
    market_scope:Literal["local","global","remote"]="global"
    home_country:str=Field("",max_length=100)
    target_countries:list[str]=Field(default_factory=list,max_length=12)
    include_relocation:bool=False
    utc_offset:float|None=Field(None,ge=-12,le=14)
    @field_validator("home_country")
    @classmethod
    def valid_home(cls,v):
        if not v.strip():return ""
        code=country_code(v)
        if not code:raise ValueError("Use a valid residence country")
        return code
    @field_validator("target_countries")
    @classmethod
    def valid_targets(cls,v):
        values=[country_code(x) for x in v if x.strip()]
        if any(not c for c in values):raise ValueError("Use valid ISO country codes for target markets")
        return list(dict.fromkeys(values))
    @field_validator("roles","locations")
    @classmethod
    def clean(cls,v):
        values=list(dict.fromkeys(s.strip()[:100] for s in v if s.strip()))
        if not values:raise ValueError("At least one value required")
        return values

@app.put("/api/preferences")
def update_prefs(body:Preferences,user=Depends(session)):
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        latest=con.execute("SELECT * FROM users WHERE id=?",(user["id"],)).fetchone()
        if not latest:raise HTTPException(401,"Account removed")
        if body.mode=="auto":
            if not body.agentic_enabled:raise HTTPException(422,"Enable specialist agents for automatic submission")
            if not body.auto_boards or not set(body.auto_boards)<=set(engine.authorized_boards()):
                raise HTTPException(422,"Select explicitly authorized employer boards for autopilot")
            profile,_=engine.user_data(latest)
            if not profile["verified"]:raise HTTPException(422,"Confirm your career profile before enabling autopilot")
        con.execute("UPDATE users SET preferences=?,next_run=? WHERE id=?",(body.model_dump_json(),storage.now()+60 if body.schedule else 0,user["id"]))
        storage.event(con,user["id"],"settings","Preferences updated; mode="+body.mode)
    return {"ok":True}

def invalidate_packets(con,uid,requeue):
    # Clear all old evidence while retaining audit/receipt history. Release old leases.
    con.execute("UPDATE agent_tasks SET assessment='{}',packet='{}',snapshot='',updated=?,lease_token='',lease_until=0,state=CASE WHEN state='running' THEN 'queued' ELSE state END WHERE user_id=?",(storage.now(),uid))
    con.execute("""UPDATE agent_tasks SET stage=?,state=?,reason=?,attempts=0,lease_token='',lease_until=0,next_at=?
        WHERE user_id=? AND state<>'cancelled' AND application_id IN
        (SELECT id FROM applications WHERE user_id=? AND attempt_at=0 AND status IN ('saved','ready','drafted'))""",
        ("evaluate" if requeue else "done","queued" if requeue else "needs_input","Resume replaced; reevaluating" if requeue else "Resume removed; upload to continue",storage.now(),uid,uid))

@app.post("/api/resume")
async def upload_resume(file:UploadFile=File(...),user=Depends(session)):
    limit(f"resume:{user['id']}",12,3600)
    filename=Path(file.filename or "resume").name[:180]
    raw=await file.read(5_000_001)
    try:text=await asyncio.to_thread(resume_text,filename,raw)
    except ValueError as exc:raise HTTPException(422,str(exc)) from None
    except Exception:raise HTTPException(422,"Resume could not be parsed") from None
    profile,prefs=engine.user_data(user)
    skills=extract_skills(text)
    if prefs["ai_consent"] and agent.reserve_ai(user["id"],require_agent=False):
        try:skills=list(dict.fromkeys(skills+await ai_skills(text)))[:100]
        except Exception:pass  # deterministic fallback on provider failure
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        latest=con.execute("SELECT * FROM users WHERE id=?",(user["id"],)).fetchone()
        if not latest:raise HTTPException(401,"Account removed")
        if latest["resume"]!=user["resume"]:raise HTTPException(409,"Resume changed in another request; upload again")
        profile,prefs=engine.user_data(latest)
        profile["skills"]=skills if prefs["ai_consent"] else extract_skills(text);profile["verified"]=False
        con.execute("UPDATE users SET resume=?,resume_name=?,resume_text=?,profile=? WHERE id=?",(raw,filename,text,json.dumps(profile),user["id"]))
        con.execute("UPDATE applications SET draft='{}',status=CASE WHEN status='drafted' THEN 'ready' ELSE status END WHERE user_id=?",(user["id"],))
        invalidate_packets(con,user["id"],True)
        storage.event(con,user["id"],"resume","Resume uploaded; verify profile before submission")
    return {"filename":filename,"skills":profile["skills"]}

@app.delete("/api/resume")
def remove_resume(user=Depends(session)):
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        latest=con.execute("SELECT * FROM users WHERE id=?",(user["id"],)).fetchone()
        if not latest:raise HTTPException(401,"Account removed")
        profile,_=engine.user_data(latest);profile["verified"]=False;profile["skills"]=[]
        con.execute("UPDATE users SET resume=NULL,resume_name='',resume_text='',profile=? WHERE id=?",(json.dumps(profile),user["id"]))
        invalidate_packets(con,user["id"],False)
        con.execute("UPDATE applications SET draft='{}',status=CASE WHEN status='drafted' THEN 'ready' ELSE status END WHERE user_id=?",(user["id"],))
    return {"ok":True}

@app.get("/api/jobs")
def jobs(user=Depends(session),q:str=Query("",max_length=100),minimum:int=Query(0,ge=0,le=100),
         limit_:int=Query(100,alias="limit",ge=1,le=200),offset:int=Query(0,ge=0,le=10000),
         work_mode:Literal["all","remote","hybrid","onsite","unknown"]="all",
         geography:Literal["all","match","worldwide","review","relocation","restricted"]="all",
         country:str=Query("",max_length=100),source:str=Query("",max_length=100),
         salary_only:bool=False,visa_only:bool=False,sort:Literal["best","recent"]="best"):
    profile,prefs=engine.user_data(user)
    code=country_code(country)
    if country and not code:raise HTTPException(422,"Invalid country filter")
    stamp=storage.now()
    # Filter the public/private visible inventory before scoring. A bounded recent
    # candidate window keeps matching costs predictable on small servers.
    with storage.db() as con:
        rows=con.execute("""SELECT j.*,a.status AS application_status,a.id AS application_id FROM jobs j
            LEFT JOIN applications a ON a.id=(SELECT aa.id FROM applications aa JOIN jobs jj ON jj.id=aa.job_id
            WHERE aa.user_id=? AND (jj.id=j.id OR (j.canonical_key<>'' AND jj.canonical_key=j.canonical_key))
            ORDER BY (aa.attempt_at>0) DESC,aa.id LIMIT 1)
            WHERE """+FRESHNESS_SQL+""" AND (j.owner_id IS NULL OR j.owner_id=?)
            AND (?='' OR j.source=?) AND (?='' OR instr(lower(j.title||' '||j.company||' '||j.location),lower(?))>0)
            ORDER BY j.updated DESC,j.id DESC LIMIT 5000""",
            (user["id"],stamp-14*86400,stamp,stamp-86400,user["id"],source,source,q,q)).fetchall()
    ranked=[]
    for row in rows:
        job=dict(row);job.update(job_meta(job));job["source_date"]=timestamp(job.get("published"))
        wm=job["work_mode"]
        if (prefs["remote_only"] or prefs.get("market_scope")=="remote") and wm!="remote":continue
        if work_mode!="all" and wm!=work_mode:continue
        if code and not (job["country_code"]==code or code in read_list(job["eligible_countries"]) or job["remote_scope"]=="worldwide"):continue
        if salary_only and (not (job["salary_min"] or job["salary_max"]) or not job["salary_currency"] or job["salary_estimated"]):continue
        if visa_only and job["visa"]!="sponsored":continue
        job["match"]=match(job,profile,prefs);job["authorized"]=engine.supported(job)
        if geography=="worldwide" and job["remote_scope"]!="worldwide":continue
        if geography not in {"all","worldwide"} and job["match"]["geo_status"]!=geography:continue
        if job["match"]["score"]>=minimum:ranked.append(job)
    unique={}
    priority={"match":3,"review":2,"relocation":1,"restricted":0}
    def rank(j):return priority.get(j["match"]["geo_status"],0),j["match"]["score"],j["updated"],j["id"]
    for j in sorted(ranked,key=lambda j:(priority.get(j["match"]["geo_status"],0),bool(j["authorized"]),j["match"]["score"],j["updated"],j["id"]),reverse=True):
        unique.setdefault(j["canonical_key"] or str(j["id"]),j)
    order=(lambda j:(j["source_date"] or j["updated"],j["updated"],j["id"])) if sort=="recent" else rank
    return sorted(unique.values(),key=order,reverse=True)[offset:offset+limit_]

@app.post("/api/discover")
async def scan(q:str=Query("",max_length=100),user=Depends(session)):
    return await engine.run_cycle(user["id"],q.strip() or None,manual=True)

@app.post("/api/applications/{job_id}")
def save(job_id:int,user=Depends(session)):
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        if not con.execute("SELECT 1 FROM jobs WHERE id=? AND (owner_id IS NULL OR owner_id=?)",(job_id,user["id"])).fetchone():raise HTTPException(404,"Job not found")
        item=engine.ensure_application(con,user["id"],job_id)
    return {"id":item["id"],"status":item["status"]}

@app.get("/api/applications")
def applications(user=Depends(session)):
    profile,prefs=engine.user_data(user)
    with storage.db() as con:
        rows=con.execute("SELECT * FROM applications WHERE user_id=? ORDER BY updated DESC LIMIT 500",(user["id"],)).fetchall()
        result=[]
        for row in rows:
            j=dict(con.execute("SELECT * FROM jobs WHERE id=?",(row["job_id"],)).fetchone())
            j.update(job_meta(j));j["match"]=match(j,profile,prefs);j["authorized"]=engine.supported(j)
            item=dict(row);item["draft"]=json.loads(item["draft"]);item["job"]=j;result.append(item)
    return result

def reconcile_agent_status(con,uid,app_id,status):
    # A manually progressed tracker should stop showing a pending agent decision.
    # Preserve prepared material and provider receipts but revoke active task leases.
    if status not in {"applied","interview","offer","rejected","withdrawn"}:return
    task=con.execute("SELECT * FROM agent_tasks WHERE user_id=? AND application_id=?",(uid,app_id)).fetchone()
    if not task or task["state"] in {"submitted","skipped","cancelled"}:return
    item=con.execute("SELECT receipt FROM applications WHERE id=? AND user_id=?",(app_id,uid)).fetchone()
    state="submitted" if item and item["receipt"] else "skipped"
    reason="Employer receipt recorded" if state=="submitted" else "Application status updated by you; no employer receipt recorded"
    con.execute("UPDATE agent_tasks SET stage='done',state=?,reason=?,lease_token='',lease_until=0,updated=? WHERE id=?",(state,reason,storage.now(),task["id"]))
    agent.event(con,task,"done",state,reason)

class Status(BaseModel):
    status:Literal["saved","ready","applied","interview","offer","rejected","withdrawn"]
    notes:str=Field("",max_length=4000)

@app.patch("/api/applications/{app_id}")
def status(app_id:int,body:Status,user=Depends(session)):
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        item,_=engine.application_job(con,user["id"],app_id)
        if not item:raise HTTPException(404,"Application not found")
        if item["status"]=="submitting":raise HTTPException(409,"Submission in progress")
        due=item["follow_up_at"]
        if body.status=="applied" and item["status"]!="applied":due=storage.now()+7*86400
        elif body.status in {"rejected","withdrawn","offer","interview","saved","ready"}:due=0
        con.execute("UPDATE applications SET status=?,notes=?,updated=?,follow_up_at=? WHERE id=? AND user_id=?",(body.status,body.notes,storage.now(),due,app_id,user["id"]))
        reconcile_agent_status(con,user["id"],app_id,body.status)
        storage.event(con,user["id"],"application","Status manually updated to "+body.status)
    return {"ok":True}

@app.post("/api/applications/{app_id}/draft")
async def draft(app_id:int,user=Depends(session)):
    limit(f"draft:{user['id']}",15,3600)
    try:return await engine.prepare(user["id"],app_id)
    except ValueError as exc:raise HTTPException(422,str(exc)) from None
    except Exception:raise HTTPException(503,"Groq draft generation unavailable; check backend configuration") from None

class Submit(BaseModel):
    confirmed:Literal[True]
@app.post("/api/applications/{app_id}/submit")
async def submit(app_id:int,body:Submit,user=Depends(session)):
    try:return await engine.submit(user["id"],app_id)
    except ValueError as exc:raise HTTPException(422,str(exc)) from None

@app.get("/api/activity")
def activity(user=Depends(session)):
    with storage.db() as con:return [dict(r) for r in con.execute("SELECT kind,detail,created FROM events WHERE user_id=? ORDER BY id DESC LIMIT 80",(user["id"],))]

@app.get("/api/stats")
def stats(user=Depends(session)):
    with storage.db() as con:
        counts={r["status"]:r["n"] for r in con.execute("SELECT status,COUNT(*) AS n FROM applications WHERE user_id=? GROUP BY status",(user["id"],))}
        stamp=storage.now()
        return {"jobs":con.execute("SELECT COUNT(DISTINCT CASE WHEN canonical_key<>'' THEN canonical_key ELSE CAST(id AS TEXT) END) FROM jobs j WHERE "+FRESHNESS_SQL+" AND (owner_id IS NULL OR owner_id=?)",(stamp-14*86400,stamp,stamp-86400,user["id"])).fetchone()[0],"tracked":sum(counts.values()),"statuses":counts}

class DeleteAccount(BaseModel):
    password:str=Field(min_length=10,max_length=128)
@app.delete("/api/account")
def delete_account(body:DeleteAccount,response:Response,user=Depends(session)):
    limit(f"delete:{user['id']}",5,900)
    if not valid_password(body.password,user["password"]):raise HTTPException(403,"Incorrect password")
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM applications WHERE user_id=? AND status='submitting'",(user["id"],)).fetchone():
            raise HTTPException(409,"Wait until the active submission has completed")
        con.execute("DELETE FROM applications WHERE user_id=?",(user["id"],))
        con.execute("DELETE FROM jobs WHERE owner_id=?",(user["id"],))
        con.execute("DELETE FROM users WHERE id=?",(user["id"],))
    response.delete_cookie(COOKIE,path="/",secure=PRODUCTION,samesite="strict")
    return {"ok":True}

# Agent mission control and private integration intake.
@app.get("/api/agents")
def agents(user=Depends(session)):
    uid=user["id"];_,prefs=engine.user_data(user)
    with storage.db() as con:
        rows=con.execute("""SELECT t.*,a.status AS application_status,a.receipt,j.title,j.company,j.url,j.id AS job_id
          FROM agent_tasks t JOIN applications a ON a.id=t.application_id JOIN jobs j ON j.id=a.job_id
          WHERE t.user_id=? ORDER BY CASE t.state WHEN 'needs_input' THEN 0 WHEN 'ready' THEN 1 WHEN 'running' THEN 2 WHEN 'retry' THEN 3 WHEN 'queued' THEN 4 ELSE 5 END,t.updated DESC LIMIT 150""",(uid,)).fetchall()
        tasks=[]
        for row in rows:
            data={k:row[k] for k in row.keys() if k not in {"lease_token","snapshot","assessment","packet"}}
            data["assessment"]=json.loads(row["assessment"])
            data["packet"]=json.loads(row["packet"])
            data["has_packet"]=bool(data["packet"])
            _,j=engine.application_job(con,uid,row["application_id"])
            data["stale"]=bool(row["snapshot"] and row["state"] not in {"submitted","cancelled","skipped"} and agent.snapshot(user,j)!=row["snapshot"])
            if data["stale"]:
                # Do not expose old applicant evidence as current after profile/resume/policy changes.
                data["assessment"]={};data["packet"]={};data["has_packet"]=False
            tasks.append(data)
        counts={r["state"]:r["n"] for r in con.execute("SELECT state,COUNT(*) AS n FROM agent_tasks WHERE user_id=? GROUP BY state",(uid,))}
        signals=[dict(r) for r in con.execute("""SELECT s.*,j.title,j.company FROM response_signals s JOIN applications a ON a.id=s.application_id JOIN jobs j ON j.id=a.job_id WHERE s.user_id=? AND s.state='pending' ORDER BY s.created DESC LIMIT 80""",(uid,))]
        return {"tasks":tasks,"counts":counts,"ai_used":agent.usage(con,uid),"ai_budget":prefs["ai_budget"],
                "prepared_today":con.execute("SELECT COUNT(*) FROM agent_tasks WHERE user_id=? AND created>=?",(uid,storage.now()-86400)).fetchone()[0],
                "preparation_limit":prefs["preparation_limit"],"intake_configured":bool(con.execute("SELECT 1 FROM intake_keys WHERE user_id=?",(uid,)).fetchone()),"signals":signals}

@app.get("/api/agents/{task_id}/timeline")
def timeline(task_id:int,user=Depends(session)):
    with storage.db() as con:
        if not con.execute("SELECT 1 FROM agent_tasks WHERE user_id=? AND id=?",(user["id"],task_id)).fetchone():raise HTTPException(404,"Task not found")
        return [dict(r) for r in con.execute("SELECT stage,state,detail,created FROM agent_events WHERE user_id=? AND task_id=? ORDER BY id DESC LIMIT 100",(user["id"],task_id))]

@app.post("/api/agents/queue/{app_id}")
def agent_queue(app_id:int,user=Depends(session)):
    limit(f"queue:{user['id']}",60,3600)
    _,prefs=engine.user_data(user)
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        item,_=engine.application_job(con,user["id"],app_id)
        if not item:raise HTTPException(404,"Application not found")
        if not agent.enqueue(con,user["id"],app_id,prefs):raise HTTPException(422,"Enable agents, check your preparation budget, or rerun an existing task")
    return {"queued":True}

@app.post("/api/agents/{task_id}/rerun")
def agent_rerun(task_id:int,user=Depends(session)):
    limit(f"rerun:{user['id']}",30,3600)
    _,prefs=engine.user_data(user)
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        try:agent.requeue(con,user["id"],task_id,prefs)
        except ValueError as exc:raise HTTPException(422,str(exc)) from None
    return {"queued":True}

class Pause(BaseModel):
    paused:bool
@app.post("/api/agents/pause")
def agent_pause(body:Pause,user=Depends(session)):
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        latest=con.execute("SELECT * FROM users WHERE id=?",(user["id"],)).fetchone()
        _,prefs=engine.user_data(latest)
        prefs["agent_paused"]=body.paused
        con.execute("UPDATE users SET preferences=? WHERE id=?",(json.dumps(prefs),user["id"]))
        storage.event(con,user["id"],"agent","Agent queue paused" if body.paused else "Agent queue resumed")
    return {"paused":body.paused}

@app.post("/api/agents/{task_id}/cancel")
def agent_cancel(task_id:int,user=Depends(session)):
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        task=con.execute("SELECT * FROM agent_tasks WHERE id=? AND user_id=?",(task_id,user["id"])).fetchone()
        if not task:raise HTTPException(404,"Task not found")
        if task["state"] not in {"queued","retry"}:raise HTTPException(409,"Only waiting tasks can be cancelled; pause to prevent later stages")
        con.execute("UPDATE agent_tasks SET state='cancelled',reason='Cancelled by user',lease_token='',lease_until=0,updated=? WHERE id=?",(storage.now(),task_id))
        agent.event(con,task,task["stage"],"cancelled","Cancelled by user")
    return {"cancelled":True}

@app.get("/api/agents/{task_id}/packet")
def agent_download(task_id:int,user=Depends(session)):
    from .packet import archive
    with storage.db() as con:
        task=con.execute("SELECT * FROM agent_tasks WHERE user_id=? AND id=?",(user["id"],task_id)).fetchone()
        if not task:raise HTTPException(404,"Task not found")
        _,job=engine.application_job(con,user["id"],task["application_id"])
        if not user["resume"] or not json.loads(task["packet"]) or task["snapshot"]!=agent.snapshot(user,job):
            raise HTTPException(409,"Packet not ready or stale; reevaluate first")
        contents=archive(user,task,job)
    return StreamingResponse(contents,media_type="application/zip",headers={"Content-Disposition":f'attachment; filename="openapply-packet-{task_id}.zip"'})

@app.get("/api/profile/fill")
def fill_profile(user=Depends(session)):
    profile,_=engine.user_data(user)
    if not profile["verified"]:raise HTTPException(422,"Confirm your basic contact details in Career profile first")
    # No passwords, tokens, sensitive screening details, or other profile information.
    return {"version":1,"name":user["name"],"email":user["email"],"phone":profile["phone"]}

@app.post("/api/intake/key")
def intake_key(user=Depends(session)):
    limit(f"intake-rotate:{user['id']}",5,3600)
    token=secrets.token_urlsafe(40)
    with storage.db() as con:
        con.execute("INSERT INTO intake_keys(user_id,token_hash,created) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET token_hash=excluded.token_hash,created=excluded.created",(user["id"],token_hash(token),storage.now()))
    return {"token":token,"note":"Copy once; rotating revokes the previous token"}

@app.delete("/api/intake/key")
def revoke_intake(user=Depends(session)):
    with storage.db() as con:con.execute("DELETE FROM intake_keys WHERE user_id=?",(user["id"],))
    return {"revoked":True}

def intake_user(request:Request):
    auth=request.headers.get("Authorization","")
    if not auth.startswith("Bearer ") or len(auth)>150:raise HTTPException(401,"Intake token required")
    with storage.db() as con:
        user=con.execute("SELECT u.* FROM intake_keys k JOIN users u ON u.id=k.user_id WHERE k.token_hash=?",(token_hash(auth[7:]),)).fetchone()
    if not user:raise HTTPException(401,"Invalid intake token")
    return user

class IntakeJob(BaseModel):
    channel:Literal["LinkedIn alert","Naukri alert","Indeed alert","Authorized feed"]
    title:str=Field(min_length=2,max_length=300)
    company:str=Field(min_length=1,max_length=200)
    location:str=Field(min_length=1,max_length=300)
    remote:bool=False
    description:str=Field("",max_length=24000)
    url:str=Field(min_length=10,max_length=1500)
    published:str=Field("",max_length=80)

def clean_intake_url(raw,channel):
    from urllib.parse import urlsplit
    link=clean_link(raw)
    host=urlsplit(link).hostname
    allowed={"LinkedIn alert":("linkedin.com",),"Naukri alert":("naukri.com",),"Indeed alert":("indeed.com","indeed.co.in")}
    if channel in allowed and not any(host==d or host.endswith("."+d) for d in allowed[channel]):raise ValueError("The link does not match the alert source")
    return link

class IntakeBatch(BaseModel):
    jobs:list[IntakeJob]=Field(min_length=1,max_length=20)
@app.post("/api/intake/jobs")
def import_alerts(body:IntakeBatch,user=Depends(intake_user)):
    from .sources import normalized
    limit(f"intake:{user['id']}",60,3600)
    saved=0;queued=0
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        user=con.execute("SELECT * FROM users WHERE id=?",(user["id"],)).fetchone()
        if not user:raise HTTPException(401,"Account removed")
        prof,prefs=engine.user_data(user)
        for item in body.jobs:
            try:link=clean_intake_url(item.url,item.channel)
            except ValueError as exc:raise HTTPException(422,str(exc)) from None
            key=hashlib.sha256(f"{user['id']}:{canonical_key(link)}".encode()).hexdigest()
            job=normalized("Intake: "+item.channel,"",key,item.title,item.company,item.location,item.remote,item.description,link,item.published)
            if not job:raise HTTPException(422,"Invalid imported job")
            # User-owned records are invisible to all other accounts, including direct ID access.
            job["owner_id"]=user["id"];engine.save_job(con,job);saved+=1
            jid=con.execute("SELECT id FROM jobs WHERE external_key=?",(job["external_key"],)).fetchone()[0]
            result=match(job,prof,prefs)
            if prefs["mode"] in {"review","auto"} and prefs["agentic_enabled"] and not prefs["agent_paused"] and user["resume_text"] and result["eligible"] and result["score"]>=prefs["min_match"]:
                existing=engine.existing_application(con,user["id"],jid)
                if existing:continue
                a=engine.ensure_application(con,user["id"],jid,"ready")
                if agent.enqueue(con,user["id"],a["id"],prefs):queued+=1
                elif not existing:con.execute("DELETE FROM applications WHERE id=?",(a["id"],))
        storage.event(con,user["id"],"intake",f"Imported {saved} private job alert records; {queued} agent tasks queued")
    return {"accepted":saved,"queued":queued}

class Signal(BaseModel):
    event_id:str=Field(min_length=1,max_length=200)
    application_id:int=Field(gt=0)
    kind:Literal["recruiter_response","interview","offer","rejected"]
    summary:str=Field(min_length=1,max_length=1500)
@app.post("/api/intake/signal")
def import_signal(body:Signal,user=Depends(intake_user)):
    limit(f"signals:{user['id']}",60,3600)
    with storage.db() as con:
        item,_=engine.application_job(con,user["id"],body.application_id)
        if not item:raise HTTPException(404,"Application not found")
        cur=con.execute("INSERT OR IGNORE INTO response_signals(user_id,application_id,event_key,kind,summary,created) VALUES(?,?,?,?,?,?)",
                        (user["id"],body.application_id,token_hash(body.event_id),body.kind,body.summary,storage.now()))
    return {"accepted":bool(cur.rowcount)}

class SignalAction(BaseModel):
    accept:bool
@app.post("/api/intake/signal/{signal_id}")
def resolve_signal(signal_id:int,body:SignalAction,user=Depends(session)):
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        sig=con.execute("SELECT * FROM response_signals WHERE id=? AND user_id=? AND state='pending'",(signal_id,user["id"])).fetchone()
        if not sig:raise HTTPException(404,"Signal not found")
        app,_=engine.application_job(con,user["id"],sig["application_id"])
        if body.accept and app["status"]=="submitting":raise HTTPException(409,"Submission is still in progress")
        if body.accept and sig["kind"] in {"interview","offer","rejected"}:
            con.execute("UPDATE applications SET status=?,updated=?,follow_up_at=0 WHERE id=? AND user_id=?",(sig["kind"],storage.now(),app["id"],user["id"]))
            reconcile_agent_status(con,user["id"],app["id"],sig["kind"])
        con.execute("UPDATE response_signals SET state=? WHERE id=?",("accepted" if body.accept else "dismissed",signal_id))
        storage.event(con,user["id"],"response","Recruiter signal confirmed" if body.accept else "Recruiter signal dismissed")
    return {"ok":True}

# Product workflows: first-run readiness, private imports, follow-ups and account portability.
class ManualJob(BaseModel):
    title:str=Field(min_length=2,max_length=300)
    company:str=Field(min_length=1,max_length=200)
    location:str=Field(min_length=1,max_length=300)
    description:str=Field("",max_length=24000)
    url:str=Field(min_length=10,max_length=1500)
    remote:bool=False
    prepare:bool=False

@app.post("/api/jobs/import")
def import_manual(body:ManualJob,user=Depends(session)):
    from .sources import normalized
    limit(f"manual-import:{user['id']}",60,3600)
    if not all(x.strip() for x in (body.title,body.company,body.location)):raise HTTPException(422,"Enter role, employer and location")
    try:link=clean_link(body.url);key=canonical_key(link)
    except ValueError as exc:raise HTTPException(422,str(exc)) from None
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        owner=con.execute("SELECT * FROM users WHERE id=?",(user["id"],)).fetchone()
        if not owner:raise HTTPException(401,"Account removed")
        _,prefs=engine.user_data(owner)
        job=normalized("Manual import","",hashlib.sha256(f"{user['id']}:{key}".encode()).hexdigest(),body.title,body.company,body.location,body.remote,body.description,link)
        if not job:raise HTTPException(422,"Invalid posting")
        # Never overwrite a public listing with applicant-provided details.
        job["owner_id"]=user["id"]
        engine.save_job(con,job)
        jid=con.execute("SELECT id FROM jobs WHERE external_key=?",(job["external_key"],)).fetchone()[0]
        existing=engine.existing_application(con,user["id"],jid)
        item=existing or engine.ensure_application(con,user["id"],jid)
        queued=False
        if body.prepare and owner["resume_text"]:
            queued=agent.enqueue(con,user["id"],item["id"],prefs)
        storage.event(con,user["id"],"application","Private posting imported")
        return {"application_id":item["id"],"job_id":item["job_id"],"existing":bool(existing),"queued":queued}

class FollowUp(BaseModel):
    due_at:int=Field(0,ge=0)
    contacted:bool=False

@app.put("/api/applications/{app_id}/follow-up")
def follow_up(app_id:int,body:FollowUp,user=Depends(session)):
    stamp=storage.now()
    if body.due_at and not stamp-86400<=body.due_at<=stamp+366*86400:
        raise HTTPException(422,"Choose a follow-up date within the next year")
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        item,_=engine.application_job(con,user["id"],app_id)
        if not item:raise HTTPException(404,"Application not found")
        if item["status"] not in {"applied","interview"}:
            raise HTTPException(422,"Track an application or interview before setting a follow-up")
        con.execute("UPDATE applications SET follow_up_at=?,last_contact_at=?,updated=? WHERE user_id=? AND id=?",
                    (body.due_at,stamp if body.contacted else item["last_contact_at"],stamp,user["id"],app_id))
        storage.event(con,user["id"],"follow_up","Follow-up recorded" if body.contacted else "Follow-up schedule updated")
    return {"ok":True}

@app.get("/api/today")
def today(user=Depends(session)):
    uid=user["id"];profile,prefs=engine.user_data(user);stamp=storage.now()
    with storage.db() as con:
        followups=[dict(r) for r in con.execute("""SELECT a.id,a.status,a.follow_up_at,a.last_contact_at,j.title,j.company,j.url
            FROM applications a JOIN jobs j ON j.id=a.job_id WHERE a.user_id=? AND a.follow_up_at>0 AND a.status IN ('applied','interview')
            ORDER BY a.follow_up_at LIMIT 100""",(uid,))]
        runs=[]
        for row in con.execute("SELECT * FROM discovery_runs WHERE user_id=? ORDER BY id DESC LIMIT 10",(uid,)):
            d=dict(row);d["errors"]=json.loads(d["errors"]);runs.append(d)
        counts=con.execute("SELECT COUNT(*) FROM applications WHERE user_id=? AND follow_up_at>0 AND follow_up_at<=? AND status IN ('applied','interview')",(uid,stamp)).fetchone()[0]
    return {"readiness":{"resume":bool(user["resume_text"]),"profile":bool(profile["verified"]),
             "sources":any(configured_sources().values()),"schedule":bool(prefs["schedule"] and os.getenv("ENABLE_WORKER","true")=="true"),
             "agents":bool(prefs["agentic_enabled"] and not prefs["agent_paused"] and os.getenv("ENABLE_WORKER","true")=="true"),
             "groq":bool(prefs["ai_consent"] and os.getenv("GROQ_API_KEY")),"worker":os.getenv("ENABLE_WORKER","true")=="true"},
            "followups":followups,"due":counts,"runs":runs,"now":stamp}

class ChangePassword(BaseModel):
    current_password:str=Field(min_length=10,max_length=128)
    new_password:str=Field(min_length=10,max_length=128)

@app.put("/api/account/password")
def change_password(body:ChangePassword,response:Response,user=Depends(session)):
    limit(f"change-password:{user['id']}",5,900)
    if body.current_password==body.new_password:raise HTTPException(422,"Choose a different password")
    new_hash=password_hash(body.new_password)
    token=secrets.token_urlsafe(40);csrf=secrets.token_urlsafe(32)
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        current=con.execute("SELECT password FROM users WHERE id=?",(user["id"],)).fetchone()
        if not current or not valid_password(body.current_password,current["password"]):raise HTTPException(403,"Incorrect password")
        con.execute("UPDATE users SET password=? WHERE id=?",(new_hash,user["id"]))
        con.execute("DELETE FROM sessions WHERE user_id=?",(user["id"],))
        con.execute("INSERT INTO sessions(token_hash,user_id,csrf,expires) VALUES(?,?,?,?)",(token_hash(token),user["id"],csrf,storage.now()+SESSION_TTL))
        storage.event(con,user["id"],"security","Password changed; other sessions revoked")
    response.set_cookie(COOKIE,token,max_age=SESSION_TTL,httponly=True,secure=PRODUCTION,samesite="strict",path="/")
    return {"ok":True,"csrf":csrf}

@app.get("/api/account/export")
def export_account(user=Depends(session)):
    import csv
    import io
    import zipfile
    from .packet import safe_filename
    uid=user["id"]
    limit(f"export:{uid}",5,3600)
    profile,prefs=engine.user_data(user)
    with storage.db() as con:
        apps=[]
        for row in con.execute("SELECT * FROM applications WHERE user_id=? ORDER BY id",(uid,)):
            item=dict(row);item["draft"]=json.loads(item["draft"])
            item["job"]=dict(con.execute("SELECT * FROM jobs WHERE id=?",(row["job_id"],)).fetchone())
            if item["job"]["source"] in {"Himalayas","Jobicy","Adzuna","Arbeitnow","Remote OK","We Work Remotely"}:item["job"].pop("description",None)
            apps.append(item)
        tasks=[]
        for row in con.execute("SELECT * FROM agent_tasks WHERE user_id=? ORDER BY id",(uid,)):
            item={k:row[k] for k in row.keys() if k not in {"lease_token","lease_until","snapshot"}}
            for k in ("assessment","packet"):item[k]=json.loads(item[k])
            tasks.append(item)
        data={"version":4,"exported":storage.now(),"name":user["name"],"email":user["email"],
              "profile":profile,"preferences":prefs,"applications":apps,"agent_tasks":tasks,
              "private_jobs":[dict(r) for r in con.execute("SELECT * FROM jobs WHERE owner_id=?",(uid,))],
              "activity":[dict(r) for r in con.execute("SELECT kind,detail,created FROM events WHERE user_id=? ORDER BY id",(uid,))],
              "recruiter_signals":[{k:r[k] for k in r.keys() if k!="event_key"} for r in con.execute("SELECT * FROM response_signals WHERE user_id=?",(uid,))]}
    # Prevent spreadsheet formula injection from external job titles/URLs.
    def cell(value):
        s=str(value or "")
        return "'"+s if s.lstrip().startswith(("=","+","-","@")) or s.startswith(("\t","\r","\n")) else s
    buf=io.StringIO();writer=csv.writer(buf)
    writer.writerow(["Role","Employer","Location","Status","Job URL","Follow-up (Unix time)","Notes"])
    for a in apps:
        j=a["job"];writer.writerow([cell(v) for v in (j["title"],j["company"],j["location"],a["status"],j["url"],a["follow_up_at"],a["notes"])])
    output=io.BytesIO()
    with zipfile.ZipFile(output,"w",zipfile.ZIP_DEFLATED) as z:
        z.writestr("workspace.json",json.dumps(data,ensure_ascii=False,indent=2))
        z.writestr("applications.csv",buf.getvalue())
        if user["resume"]:z.writestr("resume/"+safe_filename(user["resume_name"]),user["resume"])
        z.writestr("READ-ME.txt","Private OpenApply export. Contains personal information. Store securely. Password hashes, session and integration tokens, and employer credentials are excluded. This is a portable data export, not an operator database backup.")
    output.seek(0)
    return StreamingResponse(output,media_type="application/zip",headers={"Content-Disposition":'attachment; filename="openapply-workspace.zip"'})
