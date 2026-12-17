import asyncio
import io
import json
import os
import tempfile
import unittest
import zipfile
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient
from app import agent, agent_ai, db, engine
from app.main import app
from test_app import sample_job

class AgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.old=db.DB_PATH; db.DB_PATH=self.tmp.name+"/agent.sqlite3"
        self.env=patch.dict(os.environ,{"ENABLE_WORKER":"false","AUTHORIZED_LEVER_BOARDS":'{"partner":"test-only"}',"GROQ_API_KEY":""})
        self.env.start();self.client=TestClient(app);self.client.__enter__()
        self.signup("agent@example.com")
        self.resume=b"Test Person has Python SQL Excel pandas and statistical analysis skills."
        self.assertEqual(self.client.post("/api/resume",headers=self.h,files={"file":("r.txt",self.resume,"text/plain")}).status_code,200)
        self.assertEqual(self.client.put("/api/profile",headers=self.h,json={"name":"Test Person","phone":"1234567890","skills":["python","sql","excel","pandas"],"verified":True,"answers":{"notice_period":"30 days"}}).status_code,200)
        self.prefs={**engine.DEFAULT_PREFS,"roles":["Data Analyst"],"agentic_enabled":True,"mode":"review","ai_consent":True}
        self.save_prefs()
    def tearDown(self):
        self.client.__exit__(None,None,None);self.env.stop();db.DB_PATH=self.old;self.tmp.cleanup()
    def signup(self,email):
        r=self.client.post("/api/auth/signup",json={"name":"Test Person","email":email,"password":"safe-and-long-password"})
        self.assertEqual(r.status_code,200,r.text);self.h={"X-OpenApply-CSRF":r.json()["csrf"]}
    def save_prefs(self,**updates):
        self.prefs.update(updates)
        r=self.client.put("/api/preferences",headers=self.h,json=self.prefs);self.assertEqual(r.status_code,200,r.text)
    def queue(self,job=None):
        with db.db() as con:
            engine.save_job(con,job or sample_job())
            jid=con.execute("SELECT id FROM jobs ORDER BY id DESC LIMIT 1").fetchone()[0]
        a=self.client.post("/api/applications/"+str(jid),headers=self.h).json()
        r=self.client.post("/api/agents/queue/"+str(a["id"]),headers=self.h)
        self.assertEqual(r.status_code,200,r.text)
        return a["id"],self.task()["id"]
    def task(self):
        return self.client.get("/api/agents").json()["tasks"][0]
    def work(self,n=1):
        for _ in range(n):self.assertTrue(asyncio.run(agent.run_one()))
    def assessment(self,extra=None,quote="Python SQL Excel pandas"):
        with db.db() as con:
            u=con.execute("SELECT * FROM users ORDER BY id LIMIT 1").fetchone()
        prof,prefs=engine.user_data(u)
        raw={"recommendation":"strong","rationale":"Required skills are present","requirements":[{"requirement":"Python","posting_quote":"Python SQL Excel pandas","candidate_quote":quote,"kind":"skill","importance":"required"}],"screening":[],"uncertainty":[]}
        raw.update(extra or {})
        return agent_ai.verify_evaluation(raw,u,sample_job(),prof,prefs)
    def fake_writer(self,user,job,assessment):
        return agent_ai.evidence_packet(user,job,assessment)|{"cover_letter":"Review this draft","recruiter_message":"Review recruiter draft","interview_questions":["Explain joins"],"ai_narrative":True}
    def test_review_pipeline_packet_and_staleness(self):
        aid,tid=self.queue()
        with patch.dict(os.environ,{"GROQ_API_KEY":"fake"}),patch("app.agent_ai.evaluate",new=AsyncMock(return_value=self.assessment())),patch("app.agent_ai.write_materials",new=AsyncMock(side_effect=self.fake_writer)):
            self.work(3)
        t=self.task()
        self.assertEqual(t["state"],"ready");self.assertEqual(t["packet"]["evidence"],["Python SQL Excel pandas"])
        self.assertEqual(self.client.get("/api/agents").json()["ai_used"],2)
        r=self.client.get(f"/api/agents/{tid}/packet");self.assertEqual(r.status_code,200,r.text[:100])
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            self.assertEqual(z.read("original/r.txt"),self.resume)
            self.assertIn("tailored-resume-review.docx",z.namelist())
            self.assertEqual(z.read("cover-letter-draft.txt"),b"Review this draft")
        self.assertGreaterEqual(len(self.client.get(f"/api/agents/{tid}/timeline").json()),7)
        self.save_prefs(min_match=80 if self.prefs["min_match"]!=80 else 81)
        self.assertTrue(self.task()["stale"])
        self.assertEqual(self.client.get(f"/api/agents/{tid}/packet").status_code,409)
        self.assertEqual(self.client.post(f"/api/agents/{tid}/rerun",headers=self.h).status_code,200)
        self.assertEqual(self.task()["state"],"queued")
    def test_unverified_evidence_blocks_autosubmit(self):
        self.save_prefs(mode="auto",auto_boards=["partner"])
        self.queue()
        with patch.dict(os.environ,{"GROQ_API_KEY":"fake"}),patch("app.agent_ai.evaluate",new=AsyncMock(return_value=self.assessment(quote="Fabricated director experience"))),patch("app.agent_ai.write_materials",new=AsyncMock(side_effect=self.fake_writer)),patch("app.engine.submit",new=AsyncMock()) as submit:
            self.work(3);submit.assert_not_awaited()
        self.assertEqual(self.task()["state"],"needs_input");self.assertEqual(self.task()["assessment"]["requirements"][0]["state"],"missing")
    def test_autopilot_confirmed_receipt_and_no_repeat(self):
        self.save_prefs(mode="auto",auto_boards=["partner"])
        self.queue()
        response=httpx.Response(200,json={"ok":True,"applicationId":"agent-receipt"},request=httpx.Request("POST","https://api.lever.co/test"))
        fake=AsyncMock();fake.__aenter__.return_value=fake;fake.post.return_value=response
        with patch.dict(os.environ,{"GROQ_API_KEY":"fake"}),patch("app.agent_ai.evaluate",new=AsyncMock(return_value=self.assessment())),patch("app.agent_ai.write_materials",new=AsyncMock(side_effect=self.fake_writer)),patch("app.engine.lever",new=AsyncMock(return_value=[sample_job()])),patch("app.engine.httpx.AsyncClient",return_value=fake):
            self.work(4)
            self.assertFalse(asyncio.run(agent.run_one()))
            self.assertEqual(fake.post.await_count,1)
        self.assertEqual(self.task()["state"],"submitted");self.assertEqual(self.task()["receipt"],"agent-receipt")
    def test_pause_cancel_and_lease_recovery(self):
        _,tid=self.queue()
        self.assertEqual(self.client.post("/api/agents/pause",headers=self.h,json={"paused":True}).status_code,200)
        self.assertIsNone(agent.claim())
        self.client.post("/api/agents/pause",headers=self.h,json={"paused":False})
        first=agent.claim();self.assertIsNotNone(first);self.assertIsNone(agent.claim())
        with db.db() as con:con.execute("UPDATE agent_tasks SET lease_until=0 WHERE id=?",(tid,))
        second=agent.claim();self.assertNotEqual(first["lease_token"],second["lease_token"])
        self.assertFalse(agent.advance(first,"done","blocked","old claim"))
        asyncio.run(agent.process(second));self.assertEqual(self.task()["stage"],"compose")
        self.assertEqual(self.client.post(f"/api/agents/{tid}/cancel",headers=self.h).status_code,200)
        self.assertEqual(self.task()["state"],"cancelled")
    def test_ai_budget_local_fallback(self):
        self.save_prefs(ai_budget=1)
        self.queue()
        with patch.dict(os.environ,{"GROQ_API_KEY":"fake"}),patch("app.agent_ai.evaluate",new=AsyncMock(return_value=self.assessment())),patch("app.agent_ai.write_materials",new=AsyncMock()) as writer:
            self.work(3);writer.assert_not_awaited()
        self.assertFalse(self.task()["packet"]["ai_narrative"])
        self.assertEqual(self.client.get("/api/agents").json()["ai_used"],1)
    def test_private_intake_rotation_and_signal_confirmation(self):
        key=self.client.post("/api/intake/key",headers=self.h).json()["token"]
        bearer={"Authorization":"Bearer "+key}
        item={"channel":"LinkedIn alert","title":"Junior Data Analyst","company":"Private Co","location":"India","description":"Python SQL Excel pandas","url":"https://www.linkedin.com/jobs/view/123?trackingId=private"}
        r=self.client.post("/api/intake/jobs",headers=bearer,json={"jobs":[item]})
        self.assertEqual(r.status_code,200,r.text);self.assertEqual(r.json()["queued"],1)
        t=self.task();self.assertNotIn("tracking",t["url"])
        r=self.client.post("/api/intake/jobs",headers=bearer,json={"jobs":[item]});self.assertEqual(r.json()["queued"],0)
        bad={**item,"url":"https://linkedin.com.evil.example/path"}
        self.assertEqual(self.client.post("/api/intake/jobs",headers=bearer,json={"jobs":[bad]}).status_code,422)
        sig={"event_id":"private-message-id","application_id":t["application_id"],"kind":"interview","summary":"Invitation received"}
        self.assertTrue(self.client.post("/api/intake/signal",headers=bearer,json=sig).json()["accepted"])
        self.assertFalse(self.client.post("/api/intake/signal",headers=bearer,json=sig).json()["accepted"])
        signal=self.client.get("/api/agents").json()["signals"][0]
        self.assertEqual(self.client.post("/api/intake/signal/"+str(signal["id"]),headers=self.h,json={"accept":True}).status_code,200)
        self.assertEqual(self.client.get("/api/applications").json()[0]["status"],"interview")
        self.client.post("/api/intake/key",headers=self.h)
        self.assertEqual(self.client.post("/api/intake/jobs",headers=bearer,json={"jobs":[item]}).status_code,401)
        self.signup("other@example.com")
        self.assertEqual(self.client.get("/api/agents").json()["tasks"],[])
        self.assertEqual(self.client.get("/api/jobs").json(),[])
        self.assertEqual(self.client.post(f"/api/applications/{t['job_id']}",headers=self.h).status_code,404)
        self.assertEqual(self.client.get(f"/api/agents/{t['id']}/packet").status_code,404)
    def test_backoff_recovery_without_model(self):
        self.queue()
        with patch.dict(os.environ,{"GROQ_API_KEY":"fake"}),patch("app.agent_ai.evaluate",new=AsyncMock(side_effect=RuntimeError("private response secret"))):
            for i in range(3):
                self.work()
                with db.db() as con:con.execute("UPDATE agent_tasks SET next_at=0")
            self.work(2)
        self.assertEqual(self.task()["state"],"ready")
        self.assertFalse(self.task()["assessment"]["ai_used"])
        self.assertNotIn("private response secret",json.dumps(self.task()))
