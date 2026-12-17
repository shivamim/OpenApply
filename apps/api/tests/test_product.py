"""Release regression tests: isolation, queue races, portability and end-to-end API journeys."""
import asyncio
import io
import json
import os
import tempfile
import unittest
import zipfile
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from app import agent, db, engine
from app.links import clean_link, canonical_key
from app.main import app, COOKIE
from test_app import sample_job

class ProductTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.old=db.DB_PATH
        db.DB_PATH=self.temp.name+"/release.sqlite"
        self.env=patch.dict(os.environ,{"ENABLE_WORKER":"false","REGISTRATION_MODE":"open","GROQ_API_KEY":"","AUTHORIZED_LEVER_BOARDS":"{}"})
        self.env.start();self.client=TestClient(app);self.client.__enter__()
        self.signup("release@example.com")
    def tearDown(self):
        self.client.__exit__(None,None,None);self.env.stop();db.DB_PATH=self.old;self.temp.cleanup()
    def signup(self,email):
        res=self.client.post("/api/auth/signup",json={"name":"Release Tester","email":email,"password":"long-test-password"})
        self.assertEqual(res.status_code,200,res.text);self.headers={"X-OpenApply-CSRF":res.json()["csrf"]}
    def profile(self):
        r=self.client.post("/api/resume",headers=self.headers,files={"file":("resume.txt",b"Release Tester has Python SQL Excel pandas data analysis skills.","text/plain")})
        self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(self.client.put("/api/profile",headers=self.headers,json={"name":"Release Tester","phone":"1234567890","verified":True,"skills":["python","sql","excel","pandas"]}).status_code,200)
    def prefs(self,**kw):
        base=self.client.get("/api/me").json()["preferences"]
        response=self.client.put("/api/preferences",headers=self.headers,json={**base,**kw})
        self.assertEqual(response.status_code,200,response.text)
    def import_job(self,**kw):
        body={"title":"Junior Data Analyst","company":"Example Employer","location":"India","description":"Python SQL Excel pandas","url":"https://jobs.lever.co/example/abc/apply?utm_source=email"}
        res=self.client.post("/api/jobs/import",headers=self.headers,json={**body,**kw})
        self.assertEqual(res.status_code,200,res.text);return res.json()
    def test_link_canonicalization_and_private_import(self):
        self.assertEqual(canonical_key("https://jobs.lever.co/example/abc/apply?utm_source=x"),canonical_key("https://jobs.lever.co/example/abc"))
        self.assertEqual(canonical_key("https://boards.greenhouse.io/example/jobs/123"),canonical_key("https://job-boards.greenhouse.io/example/jobs/123?gh_src=email"))
        self.assertNotEqual(canonical_key("https://example.com/careers?position=12"),canonical_key("https://example.com/careers?position=13"))
        for url in ["javascript:alert(1)","https://user:pass@example.com","https://127.0.0.1:8000/job","https://evil.example:bad/path","https://localhost","https://example.com\\@evil.example"]:
            with self.assertRaises(ValueError):clean_link(url)
        first=self.import_job();second=self.import_job(url="https://jobs.lever.co/example/abc")
        self.assertEqual(first["application_id"],second["application_id"])
        self.assertTrue(second["existing"])
        self.assertEqual(len(self.client.get("/api/applications").json()),1)
        self.assertEqual(len(self.client.get("/api/jobs").json()),1)
        # Discovery can find an alias, but it cannot manufacture a duplicate tracker.
        with db.db() as con:
            engine.save_job(con,sample_job(url="https://jobs.lever.co/example/abc",external_key="provider-alias"))
            jid=con.execute("SELECT id FROM jobs WHERE external_key='provider-alias'").fetchone()[0]
        self.assertEqual(self.client.post(f"/api/applications/{jid}",headers=self.headers).json()["id"],first["application_id"])
        self.assertEqual(self.client.get("/api/stats").json()["jobs"],1)
        self.signup("other@example.com")
        self.assertEqual(self.client.get("/api/applications").json(),[])
        self.assertEqual(self.client.post(f"/api/applications/{first['job_id']}",headers=self.headers).status_code,404)
    def test_followup_export_and_no_secrets(self):
        self.profile();a=self.import_job(company="=HYPERLINK(1)")
        aid=a["application_id"]
        self.assertEqual(self.client.put(f"/api/applications/{aid}/follow-up",headers=self.headers,json={"due_at":db.now()}).status_code,422)
        self.assertEqual(self.client.patch(f"/api/applications/{aid}",headers=self.headers,json={"status":"applied","notes":"=private"}).status_code,200)
        self.assertGreater(self.client.get("/api/today").json()["followups"][0]["follow_up_at"],db.now())
        self.assertEqual(self.client.put(f"/api/applications/{aid}/follow-up",headers=self.headers,json={"due_at":db.now()-30,"contacted":True}).status_code,200)
        self.assertEqual(self.client.get("/api/today").json()["due"],1)
        key=self.client.post("/api/intake/key",headers=self.headers).json()["token"]
        r=self.client.get("/api/account/export")
        self.assertEqual(r.status_code,200,r.text[:100])
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            csv=z.read("applications.csv").decode();data=z.read("workspace.json").decode()
            self.assertIn("'=HYPERLINK(1)",csv);self.assertIn("'=private",csv)
            self.assertNotIn(key,data);self.assertNotIn("long-test-password",data);self.assertNotIn("lease_token",data)
            self.assertIn("resume/resume.txt",z.namelist());self.assertEqual(len(json.loads(data)["applications"]),1)
        self.client.patch(f"/api/applications/{aid}",headers=self.headers,json={"status":"rejected"})
        self.assertEqual(self.client.get("/api/today").json()["due"],0)
    def test_password_rotation(self):
        oldtoken=self.client.cookies.get(COOKIE)
        r=self.client.put("/api/account/password",headers=self.headers,json={"current_password":"long-test-password","new_password":"new-secure-password"})
        self.assertEqual(r.status_code,200,r.text)
        self.assertNotEqual(self.client.cookies.get(COOKIE),oldtoken)
        self.assertEqual(self.client.get("/api/me").status_code,200)
        other=TestClient(app);other.cookies.set(COOKIE,oldtoken)
        self.assertEqual(other.get("/api/me").status_code,401)
        self.assertEqual(other.post("/api/auth/login",json={"email":"release@example.com","password":"long-test-password"}).status_code,401)
        self.assertEqual(other.post("/api/auth/login",json={"email":"release@example.com","password":"new-secure-password"}).status_code,200)
    def test_invite_and_closed_registration(self):
        body={"email":"invite@example.com","name":"Invite User","password":"very-long-password"}
        with patch.dict(os.environ,{"REGISTRATION_MODE":"invite","REGISTRATION_INVITE":"separate-test-invite-token"}):
            self.assertEqual(self.client.get("/api/auth/config").json(),{"registration":"invite"})
            self.assertEqual(self.client.post("/api/auth/signup",json=body).status_code,403)
            self.assertEqual(self.client.post("/api/auth/signup",json={**body,"invite":"separate-test-invite-token"}).status_code,200)
        with patch.dict(os.environ,{"REGISTRATION_MODE":"closed"}):
            self.assertEqual(self.client.post("/api/auth/signup",json={**body,"email":"closed@example.com"}).status_code,403)
    def test_chunked_body_cap(self):
        def body():
            for _ in range(7):yield b"x"*1_000_000
        r=self.client.post("/api/auth/login",content=body(),headers={"Content-Type":"application/json"})
        self.assertEqual(r.status_code,413,r.text[:100])
    def test_discovery_race_honors_latest_settings(self):
        self.profile();self.prefs(mode="review",agentic_enabled=True,roles=["Data Analyst"])
        async def source(*args):
            with db.db() as con:con.execute("UPDATE users SET preferences=json_set(preferences,'$.agent_paused',1)")
            return [sample_job()],[]
        with patch("app.engine.discover",new=AsyncMock(side_effect=source)):
            r=self.client.post("/api/discover",headers=self.headers)
        self.assertEqual(r.status_code,200,r.text);self.assertEqual(r.json()["queued"],0)
        self.assertEqual(self.client.get("/api/applications").json(),[])
        run=self.client.get("/api/today").json()["runs"][0];self.assertEqual(run["found"],1);self.assertEqual(run["queued"],0)
    def test_agent_packet_and_manual_status_reconcile(self):
        self.profile();self.prefs(mode="review",agentic_enabled=True,roles=["Data Analyst"])
        a=self.import_job(prepare=True);self.assertTrue(a["queued"])
        for _ in range(3):self.assertTrue(asyncio.run(agent.run_one()))
        self.assertEqual(self.client.get("/api/applications").json()[0]["status"],"ready")
        task=self.client.get("/api/agents").json()["tasks"][0]
        self.assertEqual(task["state"],"ready")
        res=self.client.patch(f"/api/applications/{a['application_id']}",headers=self.headers,json={"status":"applied"})
        self.assertEqual(res.status_code,200,res.text)
        self.assertEqual(self.client.get("/api/agents").json()["tasks"][0]["state"],"skipped")
        self.assertEqual(self.client.get(f"/api/agents/{task['id']}/packet").status_code,200)
    def test_discovery_failure_is_persisted(self):
        with patch("app.engine.discover",new=AsyncMock(side_effect=RuntimeError("secret provider diagnostic"))):
            r=self.client.post("/api/discover",headers=self.headers)
        self.assertEqual(r.status_code,200,r.text)
        run=self.client.get("/api/today").json()["runs"][0];self.assertEqual(run["state"],"failed")
        self.assertNotIn("secret",str(run))
    def test_shared_ai_budget_and_resume_invalidation(self):
        self.profile();self.prefs(mode="review",agentic_enabled=True,ai_consent=True,ai_budget=1,roles=["Data Analyst"])
        a=self.import_job(prepare=True)
        self.assertTrue(a["queued"])
        packet={"summary":"Python","cover_letter":"Review","strengths":["SQL"],"gaps":[]}
        with patch.dict(os.environ,{"GROQ_API_KEY":"test-only"}),patch("app.engine.create_draft",new=AsyncMock(return_value=packet)) as writer:
            aid=a["application_id"]
            self.assertEqual(self.client.post(f"/api/applications/{aid}/draft",headers=self.headers).status_code,200)
            self.assertEqual(self.client.post(f"/api/applications/{aid}/draft",headers=self.headers).status_code,422)
            self.assertEqual(writer.await_count,1)
            self.assertTrue(asyncio.run(agent.run_one()))
        tasks=self.client.get("/api/agents").json();self.assertEqual(tasks["ai_used"],1)
        self.assertFalse(tasks["tasks"][0]["assessment"]["ai_used"])
        self.assertEqual(self.client.delete("/api/resume",headers=self.headers).status_code,200)
        t=self.client.get("/api/agents").json()["tasks"][0]
        self.assertEqual(t["state"],"needs_input");self.assertEqual(t["packet"],{});self.assertEqual(t["assessment"],{})
    def test_online_backup_and_recovery(self):
        import sqlite3
        from pathlib import Path
        from scripts.backup import backup
        from scripts.reset_password import reset
        copy=Path(self.temp.name)/"backup.sqlite"
        backup(Path(db.DB_PATH),copy)
        with sqlite3.connect(copy) as con:
            self.assertEqual(con.execute("SELECT email FROM users").fetchone()[0],"release@example.com")
        with self.assertRaises(ValueError):backup(Path(db.DB_PATH),copy)
        key=self.client.post("/api/intake/key",headers=self.headers).json()["token"]
        reset(Path(db.DB_PATH),"release@example.com","recovery-password")
        self.assertEqual(self.client.get("/api/me").status_code,401)
        self.assertEqual(self.client.post("/api/auth/login",json={"email":"release@example.com","password":"recovery-password"}).status_code,200)
        state=self.client.get("/api/me").json()["preferences"]
        self.assertTrue(state["agent_paused"]);self.assertFalse(state["schedule"])
        self.assertEqual(self.client.post("/api/intake/jobs",headers={"Authorization":"Bearer "+key},json={"jobs":[{"channel":"Authorized feed","title":"Analyst","company":"Test","location":"India","url":"https://example.org/job"}]}).status_code,401)
    def test_legacy_auto_migration_and_policy(self):
        self.profile()
        with patch.dict(os.environ,{"AUTHORIZED_LEVER_BOARDS":'{"example":"test-key"}'}):
            current=self.client.get("/api/me").json()["preferences"]
            r=self.client.put("/api/preferences",headers=self.headers,json={**current,"mode":"auto","auto_boards":["example"],"agentic_enabled":False})
            self.assertEqual(r.status_code,422)
        with db.db() as con:con.execute("UPDATE users SET preferences=json_set(preferences,'$.mode','auto','$.agentic_enabled',0)")
        db.init()
        self.assertEqual(self.client.get("/api/me").json()["preferences"]["mode"],"review")

if __name__=="__main__":unittest.main()
