"""Public job-board adapters; operator-configured company slugs, no scraping."""
import asyncio
import hashlib
import html
import os
import re
from .links import clean_link, canonical_key
import httpx

def plain(value):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", str(value or "")))).strip()

def boards(name):
    return [b.strip() for b in os.getenv(name,"").split(",") if re.fullmatch(r"[A-Za-z0-9_-]{1,80}",b.strip())][:30]

def normalized(source, board, id_, title, company, location, remote, description, url, published=""):
    if not title or not id_:return None
    try:url=clean_link(str(url or ""));key=canonical_key(url)
    except ValueError:return None
    return dict(external_key=hashlib.sha256(f"{source}:{board}:{id_}".encode()).hexdigest(),
        canonical_key=key,source=source,board=board,external_id=str(id_)[:100],title=plain(title)[:300],
        company=plain(company or board)[:200],location=plain(location or "Location unspecified")[:300],
        remote=int(bool(remote)),description=plain(description)[:24000],url=url[:1500],published=str(published)[:80])

async def get(client, url, **kw):
    r=await client.get(url,**kw)
    r.raise_for_status()
    return r.json()

async def greenhouse(client, board):
    data=await get(client,f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs",params={"content":"true"})
    return [normalized("Greenhouse",board,j.get("id"),j.get("title"),board,
        (j.get("location") or {}).get("name"),"remote" in str(j.get("location")).lower(),
        j.get("content"),j.get("absolute_url"),j.get("updated_at")) for j in data.get("jobs",[])]

async def lever(client, board):
    data=await get(client,f"https://api.lever.co/v0/postings/{board}",params={"mode":"json"})
    return [normalized("Lever",board,j.get("id"),j.get("text"),board,
        (j.get("categories") or {}).get("location"),str(j.get("workplaceType","")).lower()=="remote" or "remote" in str(j.get("categories",{}).get("location","")).lower(),
        str(j.get("descriptionPlain") or j.get("description") or "")+" "+" ".join(str(x.get("content","")) for x in j.get("lists",[])),
        j.get("applyUrl") or j.get("hostedUrl"),j.get("createdAt")) for j in data]

async def ashby(client, board):
    data=await get(client,f"https://api.ashbyhq.com/posting-api/job-board/{board}")
    return [normalized("Ashby",board,j.get("id") or j.get("jobUrl"),j.get("title"),board,j.get("location"),
        j.get("isRemote") or str(j.get("workplaceType","")).lower()=="remote",j.get("descriptionPlain") or j.get("descriptionHtml"),
        j.get("applyUrl") or j.get("jobUrl"),j.get("publishedAt")) for j in data.get("jobs",[]) if j.get("isListed",True)]

async def remotive(client, query):
    data=await get(client,"https://remotive.com/api/remote-jobs",params={"search":query,"limit":50})
    return [normalized("Remotive","",j.get("id"),j.get("title"),j.get("company_name"),j.get("candidate_required_location"),
        True,j.get("description"),j.get("url"),j.get("publication_date")) for j in data.get("jobs",[])]

async def adzuna(client, query, location):
    country=os.getenv("ADZUNA_COUNTRY","in")
    if not re.fullmatch(r"[a-z]{2}",country): raise ValueError("Invalid Adzuna country")
    params={"app_id":os.environ["ADZUNA_APP_ID"],"app_key":os.environ["ADZUNA_APP_KEY"],"what":query,"results_per_page":40}
    if location and location.lower()!="remote":params["where"]=location
    data=await get(client,f"https://api.adzuna.com/v1/api/jobs/{country}/search/1",params=params)
    return [normalized("Adzuna","",j.get("id"),j.get("title"),(j.get("company") or {}).get("display_name"),
        (j.get("location") or {}).get("display_name"),"remote" in str(j.get("title","")).lower(),
        j.get("description"),j.get("redirect_url"),j.get("created")) for j in data.get("results",[])]

def configured_sources():
    return {"Greenhouse":boards("GREENHOUSE_BOARDS"),"Lever":boards("LEVER_BOARDS"),"Ashby":boards("ASHBY_BOARDS"),
            "Remotive":os.getenv("ENABLE_REMOTIVE","false").lower()=="true",
            "Adzuna":bool(os.getenv("ADZUNA_APP_ID") and os.getenv("ADZUNA_APP_KEY"))}

async def discover(roles, locations):
    # All network destinations are static; company identifiers are validated locally.
    cfg=configured_sources()
    async with httpx.AsyncClient(timeout=httpx.Timeout(20),follow_redirects=False,headers={"User-Agent":"OpenApply/3.0"}) as client:
        semaphore=asyncio.Semaphore(4)
        async def run(name,fn,*args):
            async with semaphore:
                try:return name,await asyncio.wait_for(fn(client,*args),timeout=25),None
                except Exception as exc:return name,[],type(exc).__name__
        calls=[]
        for name,fn in (("Greenhouse",greenhouse),("Lever",lever),("Ashby",ashby)):
            calls += [run(f"{name}:{b}",fn,b) for b in cfg[name]]
        for role in roles[:3]:
            if cfg["Remotive"]:calls.append(run("Remotive",remotive,role))
            if cfg["Adzuna"]:calls.append(run("Adzuna",adzuna,role,locations[0] if locations else ""))
        # Keep successes if a broad configuration hits the overall deadline.
        if not calls:return [],[]
        tasks=[asyncio.create_task(c) for c in calls]
        try:
            done,pending=await asyncio.wait(tasks,timeout=95)
            results=[task.result() for task in done]
            if pending:results.append(("Discovery deadline",[],"Some sources timed out"))
        finally:
            for task in tasks:
                if not task.done():task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
    jobs={}; errors=[]
    for name,items,error in results:
        if error:errors.append(f"{name}: {error}")
        for j in items:
            if j:jobs[j["external_key"]]=j
    return list(jobs.values()),errors
