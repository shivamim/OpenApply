"""Real browser release gate; runs only in CI/local with installed Chromium."""
import datetime
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.request
from playwright.sync_api import sync_playwright, expect

ROOT=pathlib.Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as tmp:
    env={**os.environ,"OPENAPPLY_DATABASE":str(pathlib.Path(tmp)/"test.db"),"ENABLE_WORKER":"true","REGISTRATION_MODE":"open","ENVIRONMENT":"development","PUBLIC_ORIGIN":"http://127.0.0.1:8769","GROQ_API_KEY":"","GREENHOUSE_BOARDS":"","LEVER_BOARDS":"","ASHBY_BOARDS":"","ENABLE_REMOTIVE":"false","ADZUNA_APP_ID":"","ADZUNA_APP_KEY":"","AUTHORIZED_LEVER_BOARDS":"{}"}
    server=subprocess.Popen([sys.executable,"-m","uvicorn","app.main:app","--app-dir","apps/api","--host","127.0.0.1","--port","8769"],cwd=ROOT,env=env)
    try:
        for _ in range(80):
            try:
                urllib.request.urlopen("http://127.0.0.1:8769/api/health",timeout=1).close();break
            except Exception:time.sleep(.25)
        else:raise RuntimeError("Test server failed to start")
        with sync_playwright() as p:
            browser=p.chromium.launch()
            page=browser.new_page(viewport={"width":1440,"height":900})
            errors=[]
            page.on("pageerror",lambda error:(errors.append(str(error)),print("Browser page error:",str(error))))
            try:
                page.goto("http://127.0.0.1:8769/")
                page.locator("#auth-form [name=name]").fill("Browser Test")
                page.locator("#auth-form [name=email]").fill("browser@example.com")
                page.locator("#auth-form [name=password]").fill("secure-browser-password")
                page.locator("#auth-form button[type=submit]").click()
                expect(page.get_by_role("heading",name="Workspace setup")).to_be_visible()
                page.locator('[data-page="profile"]').first.click()
                page.locator('#upload-form input[type=file]').set_input_files({"name":"resume.txt","mimeType":"text/plain","buffer":b"Browser Test has Python SQL Excel pandas data analysis skills."})
                page.locator('#upload-form button').click()
                expect(page.locator("#upload-form")).to_contain_text("resume.txt")
                page.locator('#profile-form [name=phone]').fill("1234567890")
                page.locator('#profile-form [name=verified]').check()
                page.locator('#profile-form button[type=submit]').click()
                expect(page.locator("#toast")).to_contain_text("Career profile saved")
                page.locator('[data-page="mission"]').first.click()
                page.locator('[data-action="enable-agents"]').click()
                expect(page.locator('[data-action="agent-pause"]')).to_be_enabled()
                page.locator('[data-page="overview"]').first.click()
                page.get_by_role("button",name="Import job",exact=True).click()
                for k,v in {"title":"Junior Data Analyst","company":"Example Co","location":"India","description":"Python SQL Excel pandas data analysis","url":"https://jobs.lever.co/example/browser"}.items():
                    page.locator("#import-form [name="+k+"]").fill(v)
                page.locator("#import-form button[type=submit]").click()
                expect(page.get_by_role("heading",name="Application pipeline")).to_be_visible()
                expect(page.locator(".table-link")).to_have_text("Junior Data Analyst")
                # Worker performs local-only evaluation/packet preparation, without external services.
                page.locator('[data-page="mission"]').first.click()
                expect(page.locator(".agent-row")).to_contain_text("Packet ready",timeout=45_000)
                page.locator(".agent-row [data-action=agent-open]").click()
                expect(page.locator("#job-dialog")).to_contain_text("Relevant resume excerpts")
                page.locator("#job-dialog [data-action=close]").click()
                page.locator('[data-page="applications"]').first.click()
                page.locator(".table-link").click()
                page.locator("#status-form [name=status]").select_option("applied")
                with page.expect_response(lambda r:r.request.method=="PATCH" and "/api/applications/" in r.url) as status_response:
                    page.locator("#status-form button[type=submit]").click()
                assert status_response.value.ok,status_response.value.text()
                expect(page.locator("#followup-form")).to_be_visible()
                page.locator("#followup-form [name=due]").fill((datetime.date.today()+datetime.timedelta(days=2)).isoformat())
                page.locator("#followup-form [name=contacted]").check()
                with page.expect_response(lambda r:r.request.method=="PUT" and "/follow-up" in r.url) as followup_response:
                    page.locator("#followup-form button[type=submit]").click()
                assert followup_response.value.ok,followup_response.value.text()
                expect(page.locator("#followup-form")).to_contain_text("Last contact:")
                page.locator("#job-dialog [data-action=close]").click()
                page.locator('[data-page="overview"]').first.click()
                expect(page.get_by_role("heading",name="Follow-up planner")).to_be_visible()
                expect(page.get_by_text("Example Co",exact=True).first).to_be_visible()
                page.set_viewport_size({"width":390,"height":844})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 2"),"Mobile layout has horizontal overflow"
                page.locator('[data-action="menu"]').click()
                page.locator('[data-page="profile"]').first.click()
                expect(page.locator("#password-form")).to_be_visible()
                assert not errors,errors
                print("Browser smoke passed: signup, resume, verification, agents, private job, packet, application status, follow-up, mobile navigation.")
            except BaseException:
                page.screenshot(path=str(ROOT/"browser-failure.png"),full_page=True)
                raise
            finally:browser.close()
    finally:
        server.terminate()
        try:server.wait(timeout=10)
        except subprocess.TimeoutExpired:server.kill()
