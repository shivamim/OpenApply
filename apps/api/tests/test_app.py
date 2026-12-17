import asyncio
import io
import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient
from app import db, engine, intelligence, sources
from app.main import app, password_hash, valid_password

def sample_job(**overrides):
    return {**sources.normalized("Lever","partner","abc123","Junior Data Analyst","Partner","India",False,
                "Python SQL Excel pandas", "https://jobs.lever.co/partner/abc123"),**overrides}

class OpenApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.old_path=db.DB_PATH
        db.DB_PATH=self.tmp.name+"/test.sqlite3"
        self.env=patch.dict(os.environ,{"ENABLE_WORKER":"false","AUTHORIZED_LEVER_BOARDS":'{"partner":"fake-test-key"}'})
        self.env.start()
        self.client=TestClient(app)
        self.client.__enter__()
        self.signup()
    def tearDown(self):
        self.client.__exit__(None,None,None)
        self.env.stop()
        db.DB_PATH=self.old_path
        self.tmp.cleanup()
    def signup(self,email="one@example.com"):
        r=self.client.post("/api/auth/signup",json={"name":"Test Person","email":email,"password":"a-long-safe-password"})
        self.assertEqual(r.status_code,200,r.text)
        self.csrf=r.json()["csrf"]
        self.headers={"X-OpenApply-CSRF":self.csrf}
    def upload(self):
        r=self.client.post("/api/resume",headers=self.headers,files={"file":("resume.txt",b"Test person has Python SQL Excel pandas and statistical analysis skills.","text/plain")})
        self.assertEqual(r.status_code,200,r.text)
        return r
    def confirmed_profile(self):
        self.upload()
        r=self.client.put("/api/profile",headers=self.headers,json={"name":"Test Person","phone":"+91 9000000000","skills":["python","sql","excel","pandas"],"verified":True,"answers":{"notice_period":"30 days"}})
        self.assertEqual(r.status_code,200,r.text)
    def add_job(self):
        with db.db() as con:
            engine.save_job(con,sample_job())
            return con.execute("SELECT id FROM jobs").fetchone()[0]
    def saved_app(self):
        jid=self.add_job()
        r=self.client.post(f"/api/applications/{jid}",headers=self.headers)
        self.assertEqual(r.status_code,200,r.text)
        return r.json()["id"]
    def test_health_and_static(self):
        self.assertEqual(self.client.get("/api/health").status_code,200)
        html=self.client.get("/")
        self.assertIn("OpenApply",html.text)
        self.assertIn("frame-ancestors 'none'",html.headers["content-security-policy"])
        self.assertEqual(self.client.get("/static/app.js").status_code,200)
    def test_salted_password(self):
        h=password_hash("secure-password")
        self.assertNotEqual(h,password_hash("secure-password"));self.assertTrue(valid_password("secure-password",h));self.assertFalse(valid_password("wrong-password",h))
    def test_login_logout_and_csrf(self):
        self.assertEqual(self.client.post("/api/auth/logout").status_code,403)
        self.assertEqual(self.client.post("/api/auth/logout",headers=self.headers).status_code,200)
        self.assertEqual(self.client.get("/api/me").status_code,401)
        self.assertEqual(self.client.post("/api/auth/login",json={"email":"one@example.com","password":"wrong-password!"}).status_code,401)
        self.assertEqual(self.client.post("/api/auth/login",json={"email":"one@example.com","password":"a-long-safe-password"}).status_code,200)
    def test_cross_origin(self):
        self.assertEqual(self.client.post("/api/auth/logout",headers={**self.headers,"Origin":"https://attacker.example"}).status_code,403)
    def test_resume_and_verification(self):
        self.confirmed_profile()
        p=self.client.get("/api/me").json()
        self.assertTrue(p["profile"]["verified"])
        self.assertIn("python",p["profile"]["skills"])
        self.upload()
        self.assertFalse(self.client.get("/api/me").json()["profile"]["verified"])
        self.assertEqual(self.client.delete("/api/resume",headers=self.headers).status_code,200)
        self.assertEqual(self.client.get("/api/me").json()["resume_filename"],"")
    def test_bad_resume(self):
        self.assertEqual(self.client.post("/api/resume",headers=self.headers,files={"file":("test.exe",b"invalid")}).status_code,422)
    def test_pdf_docx_parse(self):
        import pymupdf
        from docx import Document
        doc=pymupdf.open();page=doc.new_page();page.insert_text((50,50),"Python and SQL data analysis professional");raw=doc.tobytes();doc.close()
        self.assertIn("Python",intelligence.resume_text("r.pdf",raw))
        doc=Document();doc.add_paragraph("Python and SQL data analysis professional");buf=io.BytesIO();doc.save(buf)
        self.assertIn("Python",intelligence.resume_text("r.docx",buf.getvalue()))
    def test_matching_location_and_seniority(self):
        profile={"skills":["python","sql","excel","pandas"]}
        prefs={**engine.DEFAULT_PREFS,"roles":["Data Analyst"],"locations":["India","Remote"]}
        self.assertEqual(intelligence.match(sample_job(),profile,prefs)["score"],100)
        self.assertFalse(intelligence.match(sample_job(title="Senior Data Analyst"),profile,prefs)["eligible"])
        self.assertFalse(intelligence.match(sample_job(location="United States only",remote=1),profile,prefs)["eligible"])
    def test_account_isolation(self):
        aid=self.saved_app();self.upload()
        # Create a second account in the same client, replacing its cookie.
        self.signup("two@example.com")
        self.assertEqual(self.client.get("/api/applications").json(),[])
        self.assertEqual(self.client.get("/api/me").json()["resume_filename"],"")
        r=self.client.patch(f"/api/applications/{aid}",headers=self.headers,json={"status":"applied"})
        self.assertEqual(r.status_code,404)
    def test_idempotent_save(self):
        aid=self.saved_app();jid=self.add_job()
        self.assertEqual(self.client.post(f"/api/applications/{jid}",headers=self.headers).json()["id"],aid)
        self.assertEqual(len(self.client.get("/api/applications").json()),1)
    def test_discovery_and_review_queue(self):
        self.confirmed_profile()
        prefs={**engine.DEFAULT_PREFS,"roles":["Data Analyst"],"mode":"review"}
        self.assertEqual(self.client.put("/api/preferences",headers=self.headers,json=prefs).status_code,200)
        with patch("app.engine.discover",new=AsyncMock(return_value=([sample_job()],[]))):
            r=self.client.post("/api/discover",headers=self.headers)
            self.assertEqual(r.status_code,200,r.text);self.assertEqual(r.json()["queued"],1)
            self.assertEqual(self.client.get("/api/applications").json()[0]["status"],"ready")
            self.assertTrue(self.client.post("/api/discover",headers=self.headers).json()["skipped"])
    def test_autopilot_requires_authorization(self):
        prefs={**engine.DEFAULT_PREFS,"mode":"auto","auto_boards":["unapproved"]}
        self.assertEqual(self.client.put("/api/preferences",headers=self.headers,json=prefs).status_code,422)
        prefs["auto_boards"]=["partner"];prefs["agentic_enabled"]=True
        self.assertEqual(self.client.put("/api/preferences",headers=self.headers,json=prefs).status_code,422)
        self.confirmed_profile()
        self.assertEqual(self.client.put("/api/preferences",headers=self.headers,json=prefs).status_code,200)
    def test_groq_draft_consent(self):
        aid=self.saved_app();self.upload()
        self.assertEqual(self.client.post(f"/api/applications/{aid}/draft",headers=self.headers).status_code,422)
        prefs={**engine.DEFAULT_PREFS,"ai_consent":True}
        self.client.put("/api/preferences",headers=self.headers,json=prefs)
        draft={"summary":"Python and SQL","cover_letter":"Dear hiring team","strengths":["SQL"],"gaps":[]}
        with patch.dict(os.environ,{"GROQ_API_KEY":"test-only"}),patch("app.engine.create_draft",new=AsyncMock(return_value=draft)):
            self.assertEqual(self.client.post(f"/api/applications/{aid}/draft",headers=self.headers).json(),draft)
        self.assertEqual(self.client.get("/api/applications").json()[0]["draft"],draft)
    def test_authorized_submission_receipt_no_duplicate(self):
        self.confirmed_profile();aid=self.saved_app()
        response=httpx.Response(200,json={"ok":True,"applicationId":"test-receipt"},request=httpx.Request("POST","https://api.lever.co/test"))
        fake=AsyncMock();fake.__aenter__.return_value=fake;fake.post.return_value=response
        with patch("app.engine.lever",new=AsyncMock(return_value=[sample_job()])),patch("app.engine.httpx.AsyncClient",return_value=fake):
            r=self.client.post(f"/api/applications/{aid}/submit",headers=self.headers,json={"confirmed":True})
            self.assertEqual(r.status_code,200,r.text);self.assertEqual(r.json()["receipt"],"test-receipt")
            self.assertEqual(fake.post.await_count,1)
            self.assertEqual(self.client.post(f"/api/applications/{aid}/submit",headers=self.headers,json={"confirmed":True}).status_code,422)
            self.assertEqual(fake.post.await_count,1)
    def test_preflight_failure_does_not_consume_attempt(self):
        self.confirmed_profile();aid=self.saved_app()
        fake=AsyncMock();fake.__aenter__.return_value=fake
        with patch("app.engine.lever",new=AsyncMock(return_value=[])),patch("app.engine.httpx.AsyncClient",return_value=fake):
            result=self.client.post(f"/api/applications/{aid}/submit",headers=self.headers,json={"confirmed":True})
            self.assertEqual(result.status_code,200,result.text)
            self.assertEqual(result.json()["status"],"ready");self.assertFalse(result.json()["sent"])
            fake.post.assert_not_awaited()
        self.assertEqual(self.client.get("/api/applications").json()[0]["attempt_at"],0)
    def test_ambiguous_submission_never_retried(self):
        self.confirmed_profile();aid=self.saved_app()
        fake=AsyncMock();fake.__aenter__.return_value=fake;fake.post.side_effect=httpx.ReadTimeout("timeout")
        with patch("app.engine.lever",new=AsyncMock(return_value=[sample_job()])),patch("app.engine.httpx.AsyncClient",return_value=fake):
            r=self.client.post(f"/api/applications/{aid}/submit",headers=self.headers,json={"confirmed":True})
            self.assertEqual(r.json()["status"],"needs_review")
            self.assertEqual(self.client.post(f"/api/applications/{aid}/submit",headers=self.headers,json={"confirmed":True}).status_code,422)
            self.assertEqual(fake.post.await_count,1)
    def test_background_agent_queue_and_daily_cap(self):
        self.confirmed_profile()
        prefs={**engine.DEFAULT_PREFS,"roles":["Data Analyst"],"mode":"auto","schedule":True,"daily_limit":1,"auto_boards":["partner"],"agentic_enabled":True}
        self.assertEqual(self.client.put("/api/preferences",headers=self.headers,json=prefs).status_code,200)
        with db.db() as con:
            uid=con.execute("SELECT id FROM users").fetchone()[0]
            con.execute("UPDATE users SET next_run=0 WHERE id=?",(uid,))
        response=httpx.Response(200,json={"ok":True,"applicationId":"scheduled-receipt"},request=httpx.Request("POST","https://api.lever.co/test"))
        fake=AsyncMock();fake.__aenter__.return_value=fake;fake.post.return_value=response
        with patch("app.engine.discover",new=AsyncMock(return_value=([sample_job()],[]))),patch("app.engine.lever",new=AsyncMock(return_value=[sample_job()])),patch("app.engine.httpx.AsyncClient",return_value=fake):
            result=asyncio.run(engine.run_cycle(uid))
            self.assertEqual(result["queued"],1);self.assertEqual(result["submitted"],0)
            self.assertTrue(asyncio.run(engine.run_cycle(uid))["skipped"])
            self.assertEqual(fake.post.await_count,0)
        with db.db() as con:
            con.execute("UPDATE applications SET attempt_at=?,status='applied'",(db.now(),))
        with db.db() as con:
            second=sample_job(external_key="second",external_id="second",url="https://jobs.lever.co/partner/second")
            engine.save_job(con,second)
            jid=con.execute("SELECT id FROM jobs WHERE external_key='second'").fetchone()[0]
        aid=self.client.post(f"/api/applications/{jid}",headers=self.headers).json()["id"]
        self.assertEqual(self.client.post(f"/api/applications/{aid}/submit",headers=self.headers,json={"confirmed":True}).status_code,422)
    def test_unapproved_source_cannot_send(self):
        self.confirmed_profile()
        with db.db() as con:
            engine.save_job(con,sample_job(source="Greenhouse",external_key="gh"))
            jid=con.execute("SELECT id FROM jobs WHERE external_key='gh'").fetchone()[0]
        aid=self.client.post(f"/api/applications/{jid}",headers=self.headers).json()["id"]
        with patch("app.engine.httpx.AsyncClient") as mocked:
            self.assertEqual(self.client.post(f"/api/applications/{aid}/submit",headers=self.headers,json={"confirmed":True}).status_code,422)
            mocked.assert_not_called()
    def test_account_deletion(self):
        self.saved_app();self.upload()
        self.assertEqual(self.client.request("DELETE","/api/account",headers=self.headers,json={"password":"a-long-safe-password"}).status_code,200)
        self.assertEqual(self.client.get("/api/me").status_code,401)
        with db.db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM users").fetchone()[0],0)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM applications").fetchone()[0],0)
    def test_source_parsing_and_invalid_url(self):
        self.assertIsNone(sources.normalized("test","x","1","Job","Company","India",False,"desc","javascript:alert(1)"))
        async def probe():
            def fixture(req):
                return httpx.Response(200,json=[{"id":"posting","text":"Data Analyst","categories":{"location":"India"},"descriptionPlain":"Python","applyUrl":"https://jobs.lever.co/company/posting"}])
            async with httpx.AsyncClient(transport=httpx.MockTransport(fixture)) as client:
                result=await sources.lever(client,"company")
                self.assertEqual(result[0]["source"],"Lever")
                self.assertEqual(result[0]["title"],"Data Analyst")
        asyncio.run(probe())

if __name__=="__main__":unittest.main()
