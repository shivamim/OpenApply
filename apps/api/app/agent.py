"""Durable specialist workflow. Each claim advances one persisted stage; model output never executes tools."""
import asyncio
import hashlib
import json
import os
import secrets
from . import db as storage, engine, agent_ai
from .geography import job_meta

ACTIVE=("queued","retry","running")
TERMINAL=("ready","needs_input","blocked","submitted","skipped","cancelled")
POLICY_KEYS=("roles","locations","remote_only","experience_level","min_match","mode","auto_boards","ai_consent","agentic_enabled","market_scope","home_country","target_countries","include_relocation","utc_offset")
def snapshot(user,job):
    prof,prefs=engine.user_data(user)
    data={"resume":user["resume_text"],"name":user["name"],"email":user["email"],"profile":prof,
          "policy":{k:prefs.get(k) for k in POLICY_KEYS},
          "job":{**{k:job[k] for k in ("external_key","title","company","location","remote","description","url")},**job_meta(job)}}
    return hashlib.sha256(json.dumps(data,sort_keys=True,ensure_ascii=False).encode()).hexdigest()

def event(con,task,stage,state,detail):
    con.execute("INSERT INTO agent_events(user_id,task_id,stage,state,detail,created) VALUES(?,?,?,?,?,?)",
        (task["user_id"],task["id"],stage,state,str(detail)[:500],storage.now()))

def enqueue(con,user_id,app_id,prefs):
    if not prefs["agentic_enabled"] or prefs["agent_paused"]:return False
    if con.execute("SELECT 1 FROM agent_tasks WHERE user_id=? AND application_id=?",(user_id,app_id)).fetchone():return False
    count=con.execute("SELECT COUNT(*) FROM agent_tasks WHERE user_id=? AND created>=?",(user_id,storage.now()-86400)).fetchone()[0]
    if count>=prefs["preparation_limit"]:return False
    item,_=engine.application_job(con,user_id,app_id)
    if not item or item["attempt_at"] or item["status"] not in {"saved","ready","drafted"}:return False
    stamp=storage.now()
    cur=con.execute("INSERT INTO agent_tasks(user_id,application_id,created,updated,next_at) VALUES(?,?,?,?,?)",(user_id,app_id,stamp,stamp,stamp))
    task={"id":cur.lastrowid,"user_id":user_id}
    event(con,task,"evaluate","queued","Opportunity queued for evidence evaluation")
    return True

def usage(con,uid):
    return con.execute("SELECT COUNT(*) FROM agent_ai_usage WHERE user_id=? AND created>=?",(uid,storage.now()-86400)).fetchone()[0]

def reserve_ai(user_id,require_agent=True):
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        user=con.execute("SELECT * FROM users WHERE id=?",(user_id,)).fetchone()
        if not user:return False
        _,prefs=engine.user_data(user)
        if not (prefs["ai_consent"] and os.getenv("GROQ_API_KEY")):return False
        if require_agent and (not prefs["agentic_enabled"] or prefs["agent_paused"]):return False
        if usage(con,user_id)>=prefs["ai_budget"]:return False
        con.execute("DELETE FROM agent_ai_usage WHERE created<?",(storage.now()-7*86400,))
        con.execute("INSERT INTO agent_ai_usage(user_id,created) VALUES(?,?)",(user_id,storage.now()))
        return True

def claim():
    now=storage.now(); token=secrets.token_hex(16)
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        row=con.execute("""SELECT t.* FROM agent_tasks t JOIN users u ON u.id=t.user_id
            WHERE (t.state IN ('queued','retry') OR (t.state='running' AND t.lease_until<=?))
            AND t.next_at<=? AND json_extract(u.preferences,'$.agentic_enabled')=1
            AND COALESCE(json_extract(u.preferences,'$.agent_paused'),0)=0
            ORDER BY t.next_at,t.id LIMIT 1""",(now,now)).fetchone()
        if not row:return None
        con.execute("UPDATE agent_tasks SET state='running',lease_until=?,lease_token=?,updated=? WHERE id=?",(now+180,token,now,row["id"]))
        event(con,row,row["stage"],"running","Specialist stage claimed")
        return dict(row)|{"state":"running","lease_token":token,"lease_until":now+180}

def advance(task,stage,state,reason,assessment=None,packet=None,stamp=None,attempts=0,delay=0):
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        if assessment is not None or packet is not None:
            owner=con.execute("SELECT * FROM users WHERE id=?",(task["user_id"],)).fetchone()
            _,job=engine.application_job(con,task["user_id"],task["application_id"])
            current=con.execute("SELECT snapshot FROM agent_tasks WHERE id=? AND lease_token=?",(task["id"],task["lease_token"])).fetchone()
            expected=stamp if stamp is not None else current["snapshot"] if current else ""
            # A revoked consent or changed resume/posting invalidates unpublished work.
            if owner and job and expected and expected!=snapshot(owner,job):
                stage,state,reason,assessment,packet,stamp="evaluate","queued","Candidate or policy changed; restarting",{},{},""
        update={"stage":stage,"state":state,"reason":reason[:500],"attempts":attempts,"next_at":storage.now()+delay,
                "lease_token":"","lease_until":0,"updated":storage.now()}
        if assessment is not None:update["assessment"]=json.dumps(assessment,ensure_ascii=False)
        if packet is not None:update["packet"]=json.dumps(packet,ensure_ascii=False)
        if stamp is not None:update["snapshot"]=stamp
        result=con.execute("UPDATE agent_tasks SET "+",".join(f"{k}=?" for k in update)+" WHERE id=? AND lease_token=? AND state='running'",[*update.values(),task["id"],task["lease_token"]])
        if result.rowcount:
            event(con,task,stage,state,reason)
            if state=="ready":
                con.execute("UPDATE applications SET status='ready',updated=? WHERE id=? AND user_id=? AND status='saved'",(storage.now(),task["application_id"],task["user_id"]))
            if state in TERMINAL:storage.event(con,task["user_id"],"agent",reason)
        return bool(result.rowcount)

def records(task):
    with storage.db() as con:
        owner=con.execute("SELECT * FROM users WHERE id=?",(task["user_id"],)).fetchone()
        app,job=engine.application_job(con,task["user_id"],task["application_id"])
    return owner,app,job

async def process(task):
    owner,app,job=records(task)
    if not owner or not app or not job:return
    prof,prefs=engine.user_data(owner)
    stage=task["stage"]
    if app["receipt"]:
        advance(task,"done","submitted","Employer receipt already recorded");return
    if app["attempt_at"]:
        # An external attempt is never repeated, including recovered process crashes.
        if app["status"]=="submitting":
            advance(task,"execute","retry","Awaiting existing submission receipt",delay=90);return
        advance(task,"done","needs_input","Submission was previously attempted; verify employer status");return
    if app["status"] not in {"saved","ready","drafted"}:
        advance(task,"done","skipped","Application has already progressed manually");return
    if prefs["agent_paused"] or not prefs["agentic_enabled"]:
        advance(task,stage,"queued","Agent paused",delay=20);return
    if not owner["resume_text"]:
        advance(task,"done","needs_input","Upload a readable resume before processing",assessment={},packet={});return
    stamp=snapshot(owner,job)
    if stage!="evaluate" and task["snapshot"]!=stamp:
        advance(task,"evaluate","queued","Candidate, job or policy changed; restarting evidence evaluation",assessment={},packet={},stamp=stamp);return
    assessment=json.loads(task["assessment"])
    packet=json.loads(task["packet"])
    try:
        if stage=="evaluate":
            result=engine.match(job,prof,prefs)
            if not result["eligible"] or result["score"]<prefs["min_match"]:
                advance(task,"done","blocked","Deterministic role, location or score policy not met",assessment={"deterministic":result},packet={},stamp=stamp);return
            if reserve_ai(owner["id"]):
                assessment=await agent_ai.evaluate(owner,job,prof,prefs)
            else:assessment=agent_ai.fallback(owner,job,prof,prefs)
            advance(task,"compose","queued","Evidence evaluated; preparing application packet",assessment=assessment,packet={},stamp=stamp);return
        if stage=="compose":
            packet=agent_ai.evidence_packet(owner,job,assessment)
            if assessment.get("ai_used") and reserve_ai(owner["id"]):
                packet=await agent_ai.write_materials(owner,job,assessment)
            advance(task,"policy","queued","Application packet prepared; checking action policy",packet=packet);return
        if stage=="policy":
            if assessment.get("recommendation")=="poor":
                advance(task,"done","blocked","Evaluator found a poor fit; keep for your review if desired");return
            if assessment.get("blockers"):
                advance(task,"done","needs_input","Required evidence or screening answers need your review");return
            # Missing/unverified AI evidence cannot authorize an external action.
            if prefs["mode"]!="auto" or not engine.supported(job) or job["board"] not in prefs["auto_boards"]:
                advance(task,"done","ready","Packet ready; employer application requires your review");return
            if assessment.get("uncertainty") or assessment.get("screening") or not assessment.get("ai_used") or assessment.get("recommendation")!="strong" or not any(r["importance"]=="required" and r["state"]=="evidenced" for r in assessment.get("requirements",[])) or assessment.get("deterministic",{}).get("missing_skills") or not packet.get("evidence") or not prof["verified"]:
                advance(task,"done","needs_input","Automatic submission withheld: evidence, eligibility or policy needs confirmation");return
            advance(task,"execute","queued","Policy permits an authorized basic-form submission");return
        if stage=="execute":
            # Recheck policy before handing off to the guarded executor. The executor
            # independently checks current account settings, freshness and receipt.
            if prefs["mode"]!="auto" or not engine.supported(job) or job["board"] not in prefs["auto_boards"]:
                advance(task,"done","ready","Employer authorization or autopilot permission no longer active");return
            with storage.db() as con:
                current=con.execute("SELECT lease_token,state FROM agent_tasks WHERE id=?",(task["id"],)).fetchone()
                if not current or current["lease_token"]!=task["lease_token"] or current["state"]!="running":return
            result=await engine.submit(owner["id"],app["id"],automatic=True,agent_snapshot=stamp)
            state="submitted" if result["status"]=="applied" else "needs_input"
            advance(task,"done",state,"Employer confirmed application" if state=="submitted" else "Preflight stopped; nothing sent. Review before retrying." if result["status"]=="ready" else "Submission not confirmed; check employer before retrying");return
        advance(task,"done","blocked","Unknown workflow stage")
    except ValueError as exc:
        # A provider-validation exception may contain personal data: never persist raw errors.
        if stage=="execute":
            advance(task,"done","needs_input","Submission blocked by current policy, verified-profile gate or daily cap");return
        await retry_or_fallback(task,owner,job,prof,prefs,assessment,stamp)
    except asyncio.CancelledError:raise
    except Exception:
        if stage=="execute":
            advance(task,"done","needs_input","Submission interrupted; verify tracker before taking any action");return
        await retry_or_fallback(task,owner,job,prof,prefs,assessment,stamp)

async def retry_or_fallback(task,owner,job,prof,prefs,assessment,stamp):
    attempts=task["attempts"]+1
    if attempts<3:
        advance(task,task["stage"],"retry","Specialist unavailable; bounded retry scheduled",attempts=attempts,delay=30*2**(attempts-1));return
    if task["stage"]=="evaluate":
        advance(task,"compose","queued","AI evaluator unavailable after retries; local evidence fallback",assessment=agent_ai.fallback(owner,job,prof,prefs),packet={},stamp=stamp);return
    if task["stage"]=="compose":
        advance(task,"policy","queued","AI writer unavailable after retries; extractive packet preserved",packet=agent_ai.evidence_packet(owner,job,assessment));return
    advance(task,"done","needs_input","Agent failed its stage; review required")

async def run_one():
    task=claim()
    if not task:return False
    await process(task)
    return True

async def worker():
    while True:
        try:
            worked=await run_one()
            await asyncio.sleep(1 if worked else 8)
        except asyncio.CancelledError:raise
        except Exception:
            await asyncio.sleep(10)

def requeue(con,user_id,task_id,prefs):
    if not prefs["agentic_enabled"] or prefs["agent_paused"]:raise ValueError("Enable and unpause agents first")
    task=con.execute("SELECT * FROM agent_tasks WHERE id=? AND user_id=?",(task_id,user_id)).fetchone()
    if not task:raise ValueError("Task not found")
    app,_=engine.application_job(con,user_id,task["application_id"])
    if not app or app["attempt_at"] or app["status"] not in {"saved","ready","drafted"}:raise ValueError("An attempted or progressed application cannot be rerun")
    if task["state"] not in TERMINAL:raise ValueError("Task is already active")
    con.execute("UPDATE agent_tasks SET stage='evaluate',state='queued',assessment='{}',packet='{}',snapshot='',reason='',attempts=0,next_at=?,lease_until=0,lease_token='',updated=? WHERE id=?",(storage.now(),storage.now(),task_id))
    event(con,task,"evaluate","queued","User requested reevaluation")
