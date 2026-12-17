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
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from . import db as storage
from . import engine
from .intelligence import extract_skills, match, resume_text, ai_skills
from .sources import configured_sources

ROOT=Path(__file__).resolve().parents[2]
WEB=ROOT/"web"/"static"
COOKIE="openapply_session"
PRODUCTION=os.getenv("ENVIRONMENT","development")=="production"
SESSION_TTL=7*86400
STATUSES={"saved","drafted","ready","applied","interview","offer","rejected","withdrawn","needs_review","submitting"}

@asynccontextmanager
async def lifespan(app):
    if PRODUCTION and not os.getenv("PUBLIC_ORIGIN","").startswith("https://"):
        raise RuntimeError("Production requires HTTPS PUBLIC_ORIGIN")
    storage.init()
    task=asyncio.create_task(engine.worker()) if os.getenv("ENABLE_WORKER","true")=="true" else None
    try:yield
    finally:
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):await task

app=FastAPI(title="OpenApply",version="1.0.0",lifespan=lifespan,docs_url="/api/docs" if not PRODUCTION else None,redoc_url=None)
app.mount("/static",StaticFiles(directory=WEB),name="static")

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
    if request.url.path.startswith("/api/"):response.headers["Cache-Control"]="no-store"
    return response

@app.get("/",include_in_schema=False)
def home():return FileResponse(WEB/"index.html")
@app.get("/api/health")
def health():return {"status":"ok","version":"1.0.0"}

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

class Auth(BaseModel):
    email:str=Field(min_length=5,max_length=254)
    password:str=Field(min_length=10,max_length=128)
    name:str=Field("",max_length=120)
    @field_validator("email")
    @classmethod
    def email_format(cls,v):
        v=v.strip().lower()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+",v):raise ValueError("Enter a valid email")
        return v

@app.post("/api/auth/signup")
def signup(body:Auth,request:Request,response:Response):
    limit("signup:"+str(request.client.host if request.client else "unknown"),8,3600)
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
            "last_run":user["last_run"],"next_run":user["next_run"],"sources":configured_sources(),"ai_available":bool(os.getenv("GROQ_API_KEY")),"authorized_boards":list(engine.authorized_boards())}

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
    if body.verified and (not user["resume"] or not body.phone.strip() or not body.name.strip()):
        raise HTTPException(422,"Upload resume and enter name and phone before confirming")
    with storage.db() as con:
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
    @field_validator("roles","locations")
    @classmethod
    def clean(cls,v):
        values=list(dict.fromkeys(s.strip()[:100] for s in v if s.strip()))
        if not values:raise ValueError("At least one value required")
        return values

@app.put("/api/preferences")
def update_prefs(body:Preferences,user=Depends(session)):
    if body.mode=="auto":
        if not body.auto_boards or not set(body.auto_boards)<=set(engine.authorized_boards()):
            raise HTTPException(422,"Select explicitly authorized employer boards for autopilot")
        profile,_=engine.user_data(user)
        if not profile["verified"]:raise HTTPException(422,"Confirm your career profile before enabling autopilot")
    with storage.db() as con:
        con.execute("UPDATE users SET preferences=?,next_run=? WHERE id=?",(body.model_dump_json(),storage.now()+60 if body.schedule else 0,user["id"]))
        storage.event(con,user["id"],"settings","Preferences updated; mode="+body.mode)
    return {"ok":True}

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
    if prefs["ai_consent"] and os.getenv("GROQ_API_KEY"):
        try:skills=list(dict.fromkeys(skills+await ai_skills(text)))[:100]
        except Exception:pass  # deterministic fallback on provider failure
    profile["skills"]=skills;profile["verified"]=False
    with storage.db() as con:
        con.execute("UPDATE users SET resume=?,resume_name=?,resume_text=?,profile=? WHERE id=?",(raw,filename,text,json.dumps(profile),user["id"]))
        con.execute("UPDATE applications SET draft='{}',status=CASE WHEN status='drafted' THEN 'ready' ELSE status END WHERE user_id=?",(user["id"],))
        storage.event(con,user["id"],"resume","Resume uploaded; verify profile before submission")
    return {"filename":filename,"skills":profile["skills"]}

@app.delete("/api/resume")
def remove_resume(user=Depends(session)):
    profile,_=engine.user_data(user);profile["verified"]=False;profile["skills"]=[]
    with storage.db() as con:
        con.execute("UPDATE users SET resume=NULL,resume_name='',resume_text='',profile=? WHERE id=?",(json.dumps(profile),user["id"]))
        con.execute("UPDATE applications SET draft='{}',status=CASE WHEN status='drafted' THEN 'ready' ELSE status END WHERE user_id=?",(user["id"],))
    return {"ok":True}

@app.get("/api/jobs")
def jobs(user=Depends(session),q:str=Query("",max_length=100),minimum:int=Query(0,ge=0,le=100),limit_:int=Query(100,alias="limit",ge=1,le=200)):
    profile,prefs=engine.user_data(user)
    with storage.db() as con:
        rows=con.execute("SELECT j.*,a.status AS application_status,a.id AS application_id FROM jobs j LEFT JOIN applications a ON a.job_id=j.id AND a.user_id=? WHERE j.updated>=? ORDER BY j.updated DESC LIMIT 3000",(user["id"],storage.now()-14*86400)).fetchall()
    ranked=[]
    for row in rows:
        if q.casefold() not in (row["title"]+" "+row["company"]+" "+row["location"]).casefold():continue
        if prefs["remote_only"] and not row["remote"]:continue
        job=dict(row);job["match"]=match(job,profile,prefs);job["authorized"]=engine.supported(job)
        if job["match"]["score"]>=minimum:ranked.append(job)
    return sorted(ranked,key=lambda j:(j["match"]["score"],j["updated"]),reverse=True)[:limit_]

@app.post("/api/discover")
async def scan(q:str=Query("",max_length=100),user=Depends(session)):
    return await engine.run_cycle(user["id"],q.strip() or None,manual=True)

@app.post("/api/applications/{job_id}")
def save(job_id:int,user=Depends(session)):
    with storage.db() as con:
        if not con.execute("SELECT 1 FROM jobs WHERE id=?",(job_id,)).fetchone():raise HTTPException(404,"Job not found")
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
            j["match"]=match(j,profile,prefs);j["authorized"]=engine.supported(j)
            item=dict(row);item["draft"]=json.loads(item["draft"]);item["job"]=j;result.append(item)
    return result

class Status(BaseModel):
    status:Literal["saved","ready","applied","interview","offer","rejected","withdrawn"]
    notes:str=Field("",max_length=4000)

@app.patch("/api/applications/{app_id}")
def status(app_id:int,body:Status,user=Depends(session)):
    with storage.db() as con:
        item,_=engine.application_job(con,user["id"],app_id)
        if not item:raise HTTPException(404,"Application not found")
        if item["status"]=="submitting":raise HTTPException(409,"Submission in progress")
        con.execute("UPDATE applications SET status=?,notes=?,updated=? WHERE id=? AND user_id=?",(body.status,body.notes,storage.now(),app_id,user["id"]))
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
        return {"jobs":con.execute("SELECT COUNT(*) FROM jobs WHERE updated>=?",(storage.now()-14*86400,)).fetchone()[0],"tracked":sum(counts.values()),"statuses":counts}

class DeleteAccount(BaseModel):
    password:str=Field(min_length=10,max_length=128)
@app.delete("/api/account")
def delete_account(body:DeleteAccount,response:Response,user=Depends(session)):
    limit(f"delete:{user['id']}",5,900)
    if not valid_password(body.password,user["password"]):raise HTTPException(403,"Incorrect password")
    with storage.db() as con:
        if con.execute("SELECT 1 FROM applications WHERE user_id=? AND status='submitting'",(user["id"],)).fetchone():
            raise HTTPException(409,"Wait until the active submission has completed")
        con.execute("DELETE FROM users WHERE id=?",(user["id"],))
    response.delete_cookie(COOKIE,path="/",secure=PRODUCTION,samesite="strict")
    return {"ok":True}
