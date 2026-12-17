"""Application state machine and background discovery. Never delegate submission to an LLM."""
import asyncio
import json
import os
import re
import time
import httpx
from . import db as storage
from .sources import discover, lever, configured_sources
from .intelligence import match, create_draft

DEFAULT_PREFS={"roles":["AI Engineer","Data Analyst","Data Scientist"],"locations":["India","Remote"],"remote_only":False,
               "experience_level":"junior","min_match":65,"schedule":False,"interval_hours":12,
               "mode":"discover","daily_limit":3,"ai_consent":False,"auto_boards":[],
               "agentic_enabled":False,"agent_paused":False,"preparation_limit":12,"ai_budget":24}
DEFAULT_PROFILE={"phone":"","skills":[],"verified":False,"answers":{}}

def user_data(user):
    return {**DEFAULT_PROFILE,**json.loads(user["profile"])},{**DEFAULT_PREFS,**json.loads(user["preferences"])}

def authorized_boards():
    # Operator must have employer-side authorization and must attest these boards
    # accept the basic documented fields; do not configure third-party credentials.
    try:
        raw=json.loads(os.getenv("AUTHORIZED_LEVER_BOARDS","{}"))
        return {k:v for k,v in raw.items() if re.fullmatch(r"[A-Za-z0-9_-]{1,80}",k) and isinstance(v,str) and v} if isinstance(raw,dict) else {}
    except (ValueError,TypeError):return {}

def supported(job):
    return job["source"]=="Lever" and job["board"] in authorized_boards()

def save_job(con,job):
    keys=list(job.keys())
    columns=",".join(keys)
    placeholders=",".join("?" for _ in keys)
    update=",".join(f"{k}=excluded.{k}" for k in keys if k!="external_key")
    stamp=storage.now()
    con.execute(f"INSERT INTO jobs({columns},discovered,updated) VALUES({placeholders},?,?) ON CONFLICT(external_key) DO UPDATE SET {update},updated=excluded.updated",[*job.values(),stamp,stamp])

def ensure_application(con,user_id,job_id,status="saved"):
    con.execute("INSERT OR IGNORE INTO applications(user_id,job_id,status,updated) VALUES(?,?,?,?)",(user_id,job_id,status,storage.now()))
    return con.execute("SELECT * FROM applications WHERE user_id=? AND job_id=?",(user_id,job_id)).fetchone()

def application_job(con,user_id,app_id):
    item=con.execute("SELECT * FROM applications WHERE user_id=? AND id=?",(user_id,app_id)).fetchone()
    return (item,con.execute("SELECT * FROM jobs WHERE id=?",(item["job_id"],)).fetchone()) if item else (None,None)

def claim_run(user_id, manual=False):
    stamp=storage.now()
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        user=con.execute("SELECT * FROM users WHERE id=?",(user_id,)).fetchone()
        if not user:return False
        _,prefs=user_data(user)
        if manual:
            if stamp-user["last_run"]<120:return False
        elif not prefs["schedule"] or user["next_run"]>stamp:return False
        interval=max(6,min(48,int(prefs["interval_hours"])))
        con.execute("UPDATE users SET last_run=?,next_run=? WHERE id=?",(stamp,stamp+interval*3600,user_id))
        storage.event(con,user_id,"discovery","Discovery started")
    return True

async def prepare(user_id,app_id):
    with storage.db() as con:
        user=con.execute("SELECT * FROM users WHERE id=?",(user_id,)).fetchone()
        item,job=application_job(con,user_id,app_id)
        if not user or not item:raise ValueError("Application not found")
        _,prefs=user_data(user)
        if not user["resume_text"]:raise ValueError("Upload a resume first")
        if not prefs["ai_consent"]:raise ValueError("Enable Groq processing consent in Preferences")
        if item["status"] not in {"saved","ready","drafted"}:raise ValueError("Application already progressed")
    result=await create_draft(user,job)
    with storage.db() as con:
        # If user deleted or status changed meanwhile, never resurrect the record.
        latest=con.execute("SELECT * FROM users WHERE id=?",(user_id,)).fetchone()
        if not latest or latest["resume_text"]!=user["resume_text"] or not user_data(latest)[1]["ai_consent"]:
            raise ValueError("Resume or consent changed; generate again after review")
        con.execute("UPDATE applications SET draft=?,status='drafted',updated=? WHERE user_id=? AND id=? AND status IN ('saved','ready','drafted')",(json.dumps(result),storage.now(),user_id,app_id))
    return result

async def submit(user_id,app_id,automatic=False,agent_snapshot=None):
    """Only Lever's authorized employer Postings API; no generic browser submission."""
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        user=con.execute("SELECT * FROM users WHERE id=?",(user_id,)).fetchone()
        item,job=application_job(con,user_id,app_id)
        if not user or not item:raise ValueError("Application not found")
        prof,prefs=user_data(user)
        if not supported(job):raise ValueError("No authorized submission integration for this employer")
        if item["status"] not in {"saved","ready","drafted"} or item["attempt_at"]:raise ValueError("Application already attempted or progressed")
        if not prof["verified"] or not user["resume"] or not prof.get("phone") or not user["name"]:
            raise ValueError("Confirm your name, phone, email and resume in Career profile")
        if automatic:
            m=match(job,prof,prefs)
            if prefs["mode"]!="auto" or prefs.get("agent_paused") or job["board"] not in prefs["auto_boards"] or not m["eligible"] or m["score"]<prefs["min_match"]:
                raise ValueError("Autopilot policy does not allow this job")
        count=con.execute("SELECT COUNT(*) FROM applications WHERE user_id=? AND attempt_at>=?",(user_id,storage.now()-86400)).fetchone()[0]
        if count>=prefs["daily_limit"]:raise ValueError("24-hour submission limit reached")
        # Persist claim before the external action. Ambiguous timeouts may have submitted;
        # never retry automatically or claim success without a receipt.
        con.execute("UPDATE applications SET status='submitting',attempt_at=?,updated=?,last_error='' WHERE id=?",(storage.now(),storage.now(),app_id))
        storage.event(con,user_id,"submission","Submission claimed for "+job["title"])
    receipt=""; error=""
    try:
        async with httpx.AsyncClient(timeout=25,follow_redirects=False) as client:
            current=await lever(client,job["board"])
            fresh=next((j for j in current if j and j["external_id"]==job["external_id"]),None)
            if not fresh:raise ValueError("Job no longer appears on the employer board")
            # Re-evaluate on freshest posting immediately before automated submission.
            if automatic:
                m=match(fresh,prof,prefs)
                if not m["eligible"] or m["score"]<prefs["min_match"]:raise ValueError("Job changed and no longer meets policy")
            key=authorized_boards().get(job["board"])
            if not key:raise ValueError("Employer authorization removed")
            # Honor a newly disabled policy or modified candidate data before sending.
            with storage.db() as con:
                latest=con.execute("SELECT * FROM users WHERE id=?",(user_id,)).fetchone()
                if not latest:raise ValueError("Account removed")
                latest_profile,latest_prefs=user_data(latest)
                if not latest_profile["verified"] or latest["resume"]!=user["resume"] or latest["name"]!=user["name"] or latest_profile["phone"]!=prof["phone"]:
                    raise ValueError("Applicant profile changed")
                if automatic and (latest_prefs["mode"]!="auto" or latest_prefs.get("agent_paused") or job["board"] not in latest_prefs["auto_boards"] or not match(fresh,latest_profile,latest_prefs)["eligible"] or match(fresh,latest_profile,latest_prefs)["score"]<latest_prefs["min_match"]):
                    raise ValueError("Autopilot policy changed")
            if agent_snapshot:
                from .agent import snapshot
                if snapshot(latest,fresh)!=agent_snapshot:raise ValueError("Agent evidence is stale; posting or policy changed")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}",job["external_id"]):raise ValueError("Invalid posting identifier")
            # No generated text, fabricated answers, demographic answers, or invented consent.
            # Custom required questions are not auto-filled. The employer must configure a basic form.
            ext=user["resume_name"].lower().split(".")[-1]
            media={"pdf":"application/pdf","docx":"application/vnd.openxmlformats-officedocument.wordprocessingml.document","txt":"text/plain"}.get(ext,"application/octet-stream")
            response=await client.post(f'https://api.lever.co/v0/postings/{job["board"]}/{job["external_id"]}',
                params={"key":key},data={"name":user["name"],"email":user["email"],"phone":prof["phone"],"source":"OpenApply"},
                files={"resume":(user["resume_name"],user["resume"],media)})
            response.raise_for_status()
            data=response.json()
            if data.get("ok") is not True or not data.get("applicationId"):raise ValueError("No positive application receipt")
            receipt=str(data["applicationId"])[:200]
    except Exception as exc:
        # Avoid logging secrets in provider URLs and raw provider responses.
        error=type(exc).__name__+": submission not confirmed; check the employer before retrying"
    with storage.db() as con:
        con.execute("UPDATE applications SET status=?,receipt=?,last_error=?,updated=? WHERE user_id=? AND id=? AND status='submitting'",
                    ("applied" if receipt else "needs_review",receipt,error,storage.now(),user_id,app_id))
        if con.execute("SELECT 1 FROM users WHERE id=?",(user_id,)).fetchone():
            storage.event(con,user_id,"submission","Confirmed application to "+job["company"] if receipt else "Submission requires review: "+job["title"])
    return {"status":"applied" if receipt else "needs_review","receipt":receipt,"error":error}

async def run_cycle(user_id, query=None, manual=False):
    if not claim_run(user_id,manual):return {"skipped":True,"found":0,"queued":0,"errors":["Discovery is not due or ran in the last two minutes."]}
    with storage.db() as con:
        user=con.execute("SELECT * FROM users WHERE id=?",(user_id,)).fetchone()
        if not user:return {"skipped":True}
        prof,prefs=user_data(user)
    jobs,errors=await discover([query] if query else prefs["roles"],prefs["locations"])
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        if not con.execute("SELECT 1 FROM users WHERE id=?",(user_id,)).fetchone():return {"skipped":True}
        for job in jobs:save_job(con,job)
        if not any(configured_sources().values()):errors.append("No job sources configured by the operator")
        storage.event(con,user_id,"discovery",f"Discovered {len(jobs)} jobs; {len(errors)} source issues")
        if errors:storage.event(con,user_id,"source_warning","; ".join(errors))
        # Queue only matching jobs fetched in this run, never forgotten stale jobs.
        ranked=sorted(((match(j,prof,prefs),j) for j in jobs),key=lambda a:a[0]["score"],reverse=True)
        queued=[]
        if prefs["mode"] in {"review","auto"} and user["resume_text"] and not prefs.get("agent_paused"):
            for result,job in ranked:
                if len(queued)>=(prefs["preparation_limit"] if prefs["agentic_enabled"] else min(5,prefs["daily_limit"])):break
                if result["score"]<prefs["min_match"] or not result["eligible"]:continue
                jid=con.execute("SELECT id FROM jobs WHERE external_key=?",(job["external_key"],)).fetchone()[0]
                if con.execute("SELECT 1 FROM applications WHERE user_id=? AND job_id=?",(user_id,jid)).fetchone():continue
                item=ensure_application(con,user_id,jid,"ready")
                if prefs["agentic_enabled"]:
                    from .agent import enqueue
                    if not enqueue(con,user["id"],item["id"],prefs):
                        con.execute("DELETE FROM applications WHERE id=?",(item["id"],));break
                queued.append((item["id"],job))
    submitted=0
    if prefs["agentic_enabled"]:
        # Persisted independent worker executes specialist agents; discovery returns promptly.
        return {"found":len(jobs),"queued":len(queued),"submitted":0,"errors":errors}
    for app_id,job in queued:
        if prefs["ai_consent"] and os.getenv("GROQ_API_KEY"):
            try:await prepare(user_id,app_id)
            except Exception:
                with storage.db() as con:
                    if con.execute("SELECT 1 FROM users WHERE id=?",(user_id,)).fetchone():
                        storage.event(con,user_id,"ai_warning","AI draft unavailable; application remains ready")
        if prefs["mode"]=="auto" and supported(job):
            try:
                result=await submit(user_id,app_id,automatic=True)
                submitted+=int(result["status"]=="applied")
            except ValueError:
                pass  # a queued item remains available for human review
    return {"found":len(jobs),"queued":len(queued),"submitted":submitted,"errors":errors}

async def worker():
    while True:
        try:
            with storage.db() as con:
                # Recover interrupted claims without retrying external submissions.
                con.execute("UPDATE applications SET status='needs_review',last_error='Interrupted submission; check employer before retry',updated=? WHERE status='submitting' AND attempt_at<?",(storage.now(),storage.now()-600))
                due=[r["id"] for r in con.execute("SELECT id FROM users WHERE next_run<=? AND json_extract(preferences,'$.schedule')=1 LIMIT 100",(storage.now(),))]
            for uid in due:
                try:await run_cycle(uid)
                except asyncio.CancelledError:raise
                except Exception:
                    with storage.db() as con:
                        if con.execute("SELECT 1 FROM users WHERE id=?",(uid,)).fetchone():
                            storage.event(con,uid,"error","Background discovery failed; check sources")
        except asyncio.CancelledError:raise
        except Exception:
            pass
        await asyncio.sleep(60)
