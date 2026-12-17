"""Offline fixtures for global market adapters, cache, eligibility, API and upgrades."""
import asyncio
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
import httpx
from fastapi.testclient import TestClient
from app import db, engine, sources, intelligence
from app.feed_cache import cached
from app.geography import active, job_meta, country, market_countries
from app.main import app
from app.roles import expanded_roles

PROFILE={"skills":["python","sql","excel"]}
PREFS={**engine.DEFAULT_PREFS,"roles":["Data Analyst"],"home_country":"IN","locations":["India","Remote"],"market_scope":"global","utc_offset":5.5}

def job(label,loc="Worldwide",remote=True,**kw):
    return sources.normalized("Fixture","",label,"Junior Data Analyst","Example",loc,remote,"Python SQL Excel",
                              "https://example.org/jobs/"+label,**kw)

class GeoTests(unittest.TestCase):
    def test_country_and_remote_modes(self):
        self.assertEqual(country("United States"),"US")
        self.assertEqual(country("India"),"IN")
        self.assertEqual(country("GB"),"GB")
        self.assertEqual(country("XX"),"")
        self.assertEqual(job_meta(job("a","Remote – Worldwide"))["remote_scope"],"worldwide")
        self.assertEqual(job_meta(job("a","Remote – Germany"))["remote_scope"],"restricted")
        self.assertEqual(job_meta(job("a","Hybrid, India"))["work_mode"],"hybrid")
        self.assertTrue(intelligence.match(job("b","India only"),PROFILE,PREFS)["eligible"])
        self.assertFalse(intelligence.match(job("c","US only"),PROFILE,PREFS)["eligible"])
        self.assertEqual(intelligence.match(job("d","APAC"),PROFILE,PREFS)["geo_status"],"review")
        self.assertEqual(intelligence.match(job("d","Remote"),PROFILE,PREFS)["geo_status"],"review")

    def test_structured_country_timezone_and_relocation(self):
        worldwide=job("a",remote_scope="worldwide",timezone_offsets=[0,5.5])
        self.assertTrue(intelligence.match(worldwide,PROFILE,PREFS)["eligible"])
        self.assertEqual(intelligence.match(worldwide,PROFILE,{**PREFS,"utc_offset":-5})["geo_status"],"restricted")
        self.assertEqual(intelligence.match(worldwide,PROFILE,{**PREFS,"utc_offset":None})["geo_status"],"review")
        self.assertEqual(intelligence.match(job("f","Germany",False),PROFILE,{**PREFS,"include_relocation":True})["geo_status"],"relocation")
        self.assertFalse(intelligence.match(job("f","Germany",False),PROFILE,{**PREFS,"include_relocation":True})["eligible"])
        local=job("l","Delhi, India",False)
        self.assertTrue(intelligence.match(local,PROFILE,PREFS)["eligible"])
        self.assertFalse(intelligence.match(local,PROFILE,{**PREFS,"market_scope":"remote"})["eligible"])

    def test_expiry_and_related_discovery_no_auto_role_expansion(self):
        self.assertFalse(active(job("old",expires_at=db.now()-10),db.now()))
        self.assertFalse(intelligence.match(job("old",expires_at=db.now()-10),PROFILE,PREFS)["eligible"])
        j={**job("rel"),"title":"Business Intelligence Analyst"}
        result=intelligence.match(j,PROFILE,PREFS)
        self.assertFalse(result["eligible"]);self.assertTrue(any("Related role" in x for x in result["reasons"]))
        self.assertIn("business intelligence analyst",expanded_roles(["Data Analyst"]))
        restricted={**job("w"),"description":"Python SQL Excel. Candidates must be located in the United States."}
        self.assertEqual(intelligence.match(restricted,PROFILE,PREFS)["geo_status"],"review")
        self.assertEqual(market_countries(PREFS,["in","gb","de"]),["in","gb","de"])
        self.assertEqual(market_countries({**PREFS,"target_countries":["DE"]},["in","gb","de"]),["in","de"])

class FeedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.old=db.DB_PATH;db.DB_PATH=self.tmp.name+"/test.db";db.init()
        self.rate=patch("app.sources.throttle",new=AsyncMock());self.rate.start()
    def tearDown(self):
        db.DB_PATH=self.old;self.rate.stop();self.tmp.cleanup()

    async def test_jobicy_cursor_and_closed_status(self):
        calls=[]
        def handler(req):
            calls.append(req)
            j={"id":1,"jobTitle":"Data Analyst","companyName":"Test","jobGeo":"Anywhere","jobType":["Full-Time"],"jobLevel":"Junior",
               "jobDescription":"<p>SQL</p>","url":"https://jobicy.com/jobs/one","salaryMin":40000,"salaryMax":70000,"salaryCurrency":"USD","salaryPeriod":"yearly"}
            if req.url.path.endswith("/status"):
                return httpx.Response(200,json={"success":True,"jobs":[{"id":1,"status":"active"},{"id":2,"status":"closed"}]})
            if req.url.params.get("cursor"):
                return httpx.Response(200,json={"jobs":[{**j,"id":2,"url":"https://jobicy.com/jobs/two"}],"nextCursor":None})
            return httpx.Response(200,json={"jobs":[j],"nextCursor":"opaque"})
        with db.db() as con:
            old=sources.normalized("Jobicy","",2,"Data Analyst","Test","Worldwide",True,"Old","https://jobicy.com/jobs/two")
            engine.save_job(con,old)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            rows=await sources.jobicy(client)
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]["salary_currency"],"USD")
        self.assertEqual(rows[0]["remote_scope"],"worldwide");self.assertEqual(calls[1].url.params["cursor"],"opaque")
        self.assertIn("1",calls[2].url.params["ids"])
        with db.db() as con:
            row=con.execute("SELECT availability,description FROM jobs WHERE external_id='2'").fetchone()
            self.assertEqual(tuple(row),("closed",""))

    async def test_himalayas_structured_and_original_link(self):
        def handler(req):
            self.assertEqual(req.url.params["country"],"IN")
            self.assertEqual(req.url.params["q"],"Data Analyst")
            j={"guid":"https://himalayas.app/companies/test/jobs/one","title":"Data Analyst","companyName":"Example","locationRestrictions":["India","Canada"],
               "timezoneRestrictions":[5.5,-5],"applicationLink":"https://himalayas.app/jobs/one?source=feed","description":"Python SQL","minSalary":100,"maxSalary":200,"currency":"EUR","salaryPeriod":"hourly"}
            return httpx.Response(200,json={"jobs":[j,{**j,"guid":"two","locationRestrictions":[],"applicationLink":"https://himalayas.app/jobs/two"},{**j,"guid":"three","applicationLink":"https://evil.example/job"}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            rows=await sources.himalayas(client,"Data Analyst","IN")
        self.assertEqual(len(rows),2)
        self.assertEqual(rows[0]["eligible_countries"],'["IN", "CA"]')
        self.assertIn("?source=feed",rows[0]["url"])
        self.assertEqual(rows[1]["remote_scope"],"worldwide")
        self.assertEqual(rows[0]["salary_period"],"hourly")

    async def test_stats_and_europe_market(self):
        def handler(req):
            if "arbeitnow" in req.url.host:
                return httpx.Response(200,json={"data":[{"slug":"a","title":"Engineer","company_name":"Example","location":"Berlin, Germany","remote":False,"description":"Engineer","url":"https://www.arbeitnow.com/jobs/a","visa_sponsorship":True}],"links":{"next":None}})
            self.assertIn("/de/search/",req.url.path)
            return httpx.Response(200,json={"results":[{"id":"a","title":"Data Analyst","company":{"display_name":"Test"},"location":{"display_name":"Berlin"},"description":"Python","redirect_url":"http://www.adzuna.de/job/123","salary_is_predicted":"1","salary_min":50000}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            a=(await sources.arbeitnow(client))[0]
            with patch.dict(os.environ,{"ADZUNA_APP_ID":"test","ADZUNA_APP_KEY":"test"}):b=(await sources.adzuna(client,"Data Analyst","","de"))[0]
        self.assertEqual(a["visa"],"sponsored");self.assertEqual(a["country_code"],"DE")
        self.assertEqual(b["country_code"],"DE");self.assertIsNone(b["salary_min"]);self.assertTrue(b["url"].startswith("https://"))

    async def test_rss_and_remoteok(self):
        xml=b'<rss><channel><item><title>Example: Data Analyst</title><guid>one</guid><link>https://weworkremotely.com/remote-jobs/example</link><region>Anywhere in the World</region><description><![CDATA[<p>SQL</p>]]></description></item></channel></rss>'
        def handler(req):
            if req.url.host=="remoteok.com":
                return httpx.Response(200,json=[{"legal":"metadata"},{"id":"a","position":"Data Analyst","company":"Example","location":"Worldwide","url":"https://remoteok.com/remote-jobs/a","description":"Python"}])
            return httpx.Response(200,content=xml)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            a=(await sources.remoteok(client))[0];b=(await sources.wwr(client))[0]
        self.assertEqual(a["remote_scope"],"worldwide");self.assertEqual(b["company"],"Example");self.assertEqual(b["title"],"Data Analyst")
        self.assertEqual(b["remote_scope"],"worldwide")
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r:httpx.Response(200,content=b'<!DOCTYPE x [<!ENTITY y "z">]><rss/>'))) as client:
            with self.assertRaises(ValueError):await sources.wwr(client)

    async def test_cache_coalesces_and_preserves_source_observation_time(self):
        started=asyncio.Event();release=asyncio.Event();calls=0
        async def fetch():
            nonlocal calls
            calls+=1;started.set();await release.wait();return [job("a")]
        task=asyncio.create_task(cached("Jobicy","global",3600,fetch));await started.wait()
        second,error=await cached("Jobicy","global",3600,fetch)
        self.assertEqual(second,[]);self.assertIn("progress",error)
        release.set();first,error=await task
        self.assertIsNone(error);self.assertEqual(calls,1)
        later,error=await cached("Jobicy","global",3600,fetch)
        self.assertEqual(later,first);self.assertEqual(calls,1)
        with db.db() as con:
            engine.save_job(con,{**first[0],"_seen_at":db.now()-100})
            stamp=con.execute("SELECT updated FROM jobs").fetchone()[0]
            self.assertLessEqual(stamp,db.now()-100)

    async def test_rate_limit_defers_different_queries(self):
        async def failing():
            req=httpx.Request("GET","https://himalayas.app/jobs/api/search")
            raise httpx.HTTPStatusError("rate",request=req,response=httpx.Response(429,headers={"Retry-After":"7200"},request=req))
        items,error=await cached("Himalayas","q",3600,failing)
        self.assertEqual(items,[]);self.assertIn("Rate limited",error)
        with db.db() as con:
            self.assertGreaterEqual(con.execute("SELECT next_at FROM provider_limits WHERE provider='Himalayas'").fetchone()[0],db.now()+7199)

class MarketApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.old=db.DB_PATH;db.DB_PATH=self.tmp.name+"/test.db"
        self.env=patch.dict(os.environ,{"ENABLE_WORKER":"false","REGISTRATION_MODE":"open"});self.env.start()
        self.client=TestClient(app);self.client.__enter__()
        r=self.client.post("/api/auth/signup",json={"name":"Global Test","email":"global@example.org","password":"test-secure-pass"})
        self.assertEqual(r.status_code,200);self.headers={"X-OpenApply-CSRF":r.json()["csrf"]}
        r=self.client.put("/api/preferences",headers=self.headers,json={**PREFS,"target_countries":["DE"],"include_relocation":True})
        self.assertEqual(r.status_code,200,r.text)
    def tearDown(self):
        self.client.__exit__(None,None,None);self.env.stop();db.DB_PATH=self.old;self.tmp.cleanup()
    def test_filters_pages_privacy_and_expiry(self):
        with db.db() as con:
            for j in [job("world",salary_min=1000,salary_currency="USD",salary_period="monthly"),job("ind","India only"),job("us","US only"),job("de","Germany",False,visa="sponsored"),job("old",expires_at=db.now()-1)]:
                engine.save_job(con,j)
        r=self.client.get("/api/jobs?geography=worldwide&salary_only=true").json()
        self.assertEqual([j["external_id"] for j in r],["world"])
        r=self.client.get("/api/jobs?country=IN").json()
        self.assertEqual({j["external_id"] for j in r},{"world","ind"})
        self.assertEqual(self.client.get("/api/jobs?visa_only=true").json()[0]["external_id"],"de")
        self.assertEqual(self.client.get("/api/jobs?geography=relocation").json()[0]["external_id"],"de")
        self.assertNotEqual(self.client.get("/api/jobs?limit=1").json()[0]["id"],self.client.get("/api/jobs?limit=1&offset=1").json()[0]["id"])
        self.assertNotIn("old",{j["external_id"] for j in self.client.get("/api/jobs").json()})
        self.assertEqual(self.client.get("/api/jobs?country=FAKE").status_code,422)
        self.assertEqual(self.client.get("/api/stats").json()["jobs"],4)
        self.assertEqual(self.client.get("/api/me").json()["preferences"]["home_country"],"IN")
        self.assertGreaterEqual(len(self.client.get("/api/me").json()["countries"]),240)

if __name__=="__main__":unittest.main()
