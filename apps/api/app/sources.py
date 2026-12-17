"""Public job-board adapters; operator-configured company slugs, no scraping."""
import asyncio
import hashlib
import html
import os
import re
from urllib.parse import urlsplit
from xml.etree import ElementTree
from . import db as storage
from .geography import metadata, country, label_countries, country_list, market_countries, residence
from .feed_cache import cached, throttle, defer, retry_seconds
from .roles import expanded_roles
from .links import clean_link, canonical_key
import httpx

def plain(value):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", str(value or "")))).strip()

def boards(name):
    return [b.strip() for b in os.getenv(name,"").split(",") if re.fullmatch(r"[A-Za-z0-9_-]{1,80}",b.strip())][:30]

def normalized(source, board, id_, title, company, location, remote, description, url, published="", **details):
    if not title or not id_:return None
    try:
        raw=str(url or "")
        # Adzuna supplies HTTP redirect URLs in some markets; upgrade only its own HTTPS-capable hosts.
        if source=="Adzuna" and raw.startswith("http://") and re.fullmatch(r"(?:www\.)?adzuna\.[a-z.]+",urlsplit(raw).hostname or ""):
            raw="https://"+raw[7:]
        url=clean_link(raw);key=canonical_key(url)
        credited={"Jobicy":"jobicy.com","Himalayas":"himalayas.app","Remote OK":"remoteok.com","We Work Remotely":"weworkremotely.com"}
        if source in credited:
            host=urlsplit(url).hostname or ""
            base=credited[source]
            if host!=base and host!="www."+base:return None
            url=raw.strip()  # Keep the supplied source/application URL intact.
        elif source=="Adzuna":
            url=raw.strip()
    except ValueError:return None
    return dict(external_key=hashlib.sha256(f"{source}:{board}:{id_}".encode()).hexdigest(),
        canonical_key=key,source=source,board=board,external_id=str(id_)[:100],title=plain(title)[:300],
        company=plain(company or board)[:200],location=plain(location or "Location unspecified")[:300],
        remote=int(bool(remote)),description=plain(description)[:24000],url=url[:1500],published=str(published or "")[:80],**metadata(plain(location),remote,**details))

async def get(client, url, provider=None, spacing=1, **kw):
    if provider:await throttle(provider,spacing)
    r=await client.get(url,**kw)
    if provider and r.status_code==429:defer(provider,retry_seconds(r))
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
        j.get("applyUrl") or j.get("hostedUrl"),j.get("createdAt"),work_mode=j.get("workplaceType"),employment_type=(j.get("categories") or {}).get("commitment")) for j in data]

async def ashby(client, board):
    data=await get(client,f"https://api.ashbyhq.com/posting-api/job-board/{board}")
    return [normalized("Ashby",board,j.get("id") or j.get("jobUrl"),j.get("title"),board,j.get("location"),
        j.get("isRemote") or str(j.get("workplaceType","")).lower()=="remote",j.get("descriptionPlain") or j.get("descriptionHtml"),
        j.get("applyUrl") or j.get("jobUrl"),j.get("publishedAt"),work_mode=j.get("workplaceType"),employment_type=j.get("employmentType")) for j in data.get("jobs",[]) if j.get("isListed",True)]

async def remotive(client, query):
    data=await get(client,"https://remotive.com/api/remote-jobs",params={"search":query,"limit":50})
    return [normalized("Remotive","",j.get("id"),j.get("title"),j.get("company_name"),j.get("candidate_required_location"),
        True,j.get("description"),j.get("url"),j.get("publication_date"),employment_type=j.get("job_type")) for j in data.get("jobs",[])]

def adzuna_countries():
    raw=os.getenv("ADZUNA_COUNTRIES") or os.getenv("ADZUNA_COUNTRY","in")
    return list(dict.fromkeys(c.lower() for c in (country(x) for x in raw.split(",")) if c))[:8]

async def adzuna(client, query, location, market=None):
    code=market or adzuna_countries()[0]
    if not country(code):raise ValueError("Invalid Adzuna country")
    params={"app_id":os.environ["ADZUNA_APP_ID"],"app_key":os.environ["ADZUNA_APP_KEY"],"what":query,"results_per_page":40,"content-type":"application/json"}
    if location and location.lower()!="remote":params["where"]=location
    data=await get(client,f"https://api.adzuna.com/v1/api/jobs/{code}/search/1",provider="Adzuna",spacing=1,params=params)
    return [normalized("Adzuna",code,j.get("id"),j.get("title"),(j.get("company") or {}).get("display_name"),
        (j.get("location") or {}).get("display_name"),bool(re.search(r"\bremote\b",str(j.get("title","")),re.I)),
        j.get("description"),j.get("redirect_url"),j.get("created"),country_code=code,employment_type=j.get("contract_time") or j.get("contract_type"),
        # Do not display estimated salaries (the specific Jobsworth attribution would be needed).
        salary_min=j.get("salary_min") if str(j.get("salary_is_predicted","")).lower() in {"0","false"} else None,
        salary_max=j.get("salary_max") if str(j.get("salary_is_predicted","")).lower() in {"0","false"} else None,
        salary_currency=j.get("salary_currency"),salary_period=j.get("salary_period")) for j in data.get("results",[])]

def page_count(name, default, cap):
    try:return max(1,min(cap,int(os.getenv(name,str(default)))))
    except ValueError:return default

async def jobicy(client):
    jobs=[];cursor=None
    for _ in range(page_count("JOBICY_PAGES",3,5)):
        params={"count":100}
        if cursor:params["cursor"]=cursor
        data=await get(client,"https://jobicy.com/api/jobs",provider="Jobicy",params=params)
        if data.get("success") is False or not isinstance(data.get("jobs"),list):raise ValueError("Jobicy feed error")
        for j in data.get("jobs",[]):
            loc=j.get("jobGeo")
            item=normalized("Jobicy","",j.get("id"),j.get("jobTitle"),j.get("companyName"),loc,True,
                j.get("jobDescription") or j.get("jobExcerpt"),j.get("url"),j.get("pubDate"),
                employment_type=j.get("jobType"),seniority=j.get("jobLevel"),salary_min=j.get("salaryMin"),
                salary_max=j.get("salaryMax"),salary_currency=j.get("salaryCurrency"),salary_period=j.get("salaryPeriod"),expires_at=j.get("expiryDate"))
            if item:jobs.append(item)
        new=data.get("nextCursor")
        if not isinstance(new,str) or not new or new==cursor:break
        cursor=new
    # Check previously observed live records as well as new results; do not mark missing
    # records as closed merely because a bounded feed no longer includes them.
    with storage.db() as con:
        prior=[r["external_id"] for r in con.execute("SELECT external_id FROM jobs WHERE source='Jobicy' AND availability='active' AND updated>=? ORDER BY updated DESC LIMIT 300",(storage.now()-86400,))]
    ids=list(dict.fromkeys(j["external_id"] for j in jobs if j["external_id"].isdigit()))+prior
    ids=list(dict.fromkeys(i for i in ids if i.isdigit()))[:500]
    statuses={}
    for start in range(0,len(ids),100):
        data=await get(client,"https://jobicy.com/api/jobs/status",provider="Jobicy",params={"ids":",".join(ids[start:start+100])})
        if data.get("success") is False or not isinstance(data.get("jobs"),list):raise ValueError("Jobicy status error")
        for j in data.get("jobs",[]):
            if j.get("status") in {"active","closed","unknown"}:statuses[str(j.get("id"))]=j["status"]
    with storage.db() as con:
        for ident,status in statuses.items():
            if status!="active":
                con.execute("UPDATE jobs SET availability=?,updated=?,description=CASE WHEN ?='closed' THEN '' ELSE description END WHERE source='Jobicy' AND external_id=?",(status,storage.now(),status,ident))
    return [j for j in jobs if statuses.get(j["external_id"])=="active"]

async def himalayas(client,query,home="",worldwide=False):
    params={"q":query,"sort":"recent","ai_training":"hide"}
    if worldwide:params["worldwide"]="true"
    elif home:params["country"]=home
    headers={}
    key=os.getenv("HIMALAYAS_API_KEY")
    if key:headers["Authorization"]="Bearer "+key
    jobs=[]
    for page in range(1,page_count("HIMALAYAS_PAGES",2,3)+1):
        data=await get(client,"https://himalayas.app/jobs/api/search",provider="Himalayas",spacing=2,params={**params,"page":page},headers=headers)
        rows=data.get("jobs")
        if not isinstance(rows,list):raise ValueError("Unexpected Himalayas response")
        for j in rows:
            restrictions=j.get("locationRestrictions")
            countries=country_list(restrictions) if isinstance(restrictions,list) else []
            scope="worldwide" if restrictions==[] else "restricted" if isinstance(restrictions,list) and restrictions else "unknown"
            # Preserve unrecognized locations as restrictions; don't synthesize eligibility.
            loc="Worldwide" if scope=="worldwide" else ", ".join(str(x) for x in restrictions) if scope=="restricted" else "Remote – location unspecified"
            item=normalized("Himalayas","",j.get("guid"),j.get("title"),j.get("companyName"),loc,True,j.get("description") or j.get("excerpt"),
                j.get("applicationLink"),j.get("pubDate"),remote_scope=scope,eligible_countries=countries,
                timezone_offsets=j.get("timezoneRestrictions"),employment_type=j.get("employmentType"),seniority=j.get("seniority"),
                salary_min=j.get("minSalary"),salary_max=j.get("maxSalary"),salary_currency=j.get("currency"),salary_period=j.get("salaryPeriod"),expires_at=j.get("expiryDate"))
            if item:jobs.append(item)
        if not rows or len(rows)<20 or (data.get("totalCount") is not None and page*20>=data["totalCount"]):break
    return jobs

async def arbeitnow(client, visa_only=False):
    jobs=[]
    for page in range(1,page_count("ARBEITNOW_PAGES",3,5)+1):
        params={"page":page}
        if visa_only:params["visa_sponsorship"]="true"
        data=await get(client,"https://www.arbeitnow.com/api/job-board-api",provider="Arbeitnow",params=params)
        rows=data.get("data")
        if not isinstance(rows,list):raise ValueError("Unexpected Arbeitnow response")
        for j in rows:
            visa="sponsored" if j.get("visa_sponsorship") is True or visa_only else "not_sponsored" if j.get("visa_sponsorship") is False else "unknown"
            jobs.append(normalized("Arbeitnow","",j.get("slug"),j.get("title"),j.get("company_name"),j.get("location"),j.get("remote") is True,
                j.get("description"),j.get("url"),j.get("created_at"),employment_type=j.get("job_types"),visa=visa))
        if not rows or not (data.get("links") or {}).get("next"):break
    return jobs

async def remoteok(client):
    data=await get(client,"https://remoteok.com/api",provider="Remote OK")
    if not isinstance(data,list):raise ValueError("Unexpected Remote OK response")
    # The first record is legal/last-update metadata, not an opportunity.
    return [normalized("Remote OK","",j.get("id"),j.get("position"),j.get("company"),j.get("location"),True,
        j.get("description"),j.get("url"),j.get("date"),salary_min=j.get("salary_min"),salary_max=j.get("salary_max"),
        salary_currency=j.get("salary_currency"),salary_period=j.get("salary_period")) for j in data[:500] if isinstance(j,dict) and j.get("id")]

async def wwr(client):
    await throttle("We Work Remotely",1)
    response=await client.get("https://weworkremotely.com/remote-jobs.rss",headers={"Accept":"application/rss+xml, application/xml, text/xml"})
    if response.status_code==429:defer("We Work Remotely",retry_seconds(response))
    response.raise_for_status()
    raw=response.content
    if len(raw)>10_000_000 or re.search(br"<!\s*(DOCTYPE|ENTITY)",raw,re.I):
        raise ValueError("Unsafe or oversized RSS response")
    root=ElementTree.fromstring(raw)
    result=[]
    for item in root.findall("./channel/item")[:500]:
        title=item.findtext("title") or ""
        company,sep,role=title.partition(":")
        company=item.findtext("company") or (company.strip() if sep else "Employer unspecified")
        role=role.strip() if sep else title
        loc=item.findtext("region") or item.findtext("location") or "Remote – location unspecified"
        link=item.findtext("link")
        result.append(normalized("We Work Remotely","",item.findtext("guid") or link,role,company,loc,True,
            item.findtext("description"),link,item.findtext("pubDate"),employment_type=item.findtext("type")))
    return result

def enabled(name):return os.getenv(name,"false").lower()=="true"

def configured_sources():
    return {"Greenhouse":boards("GREENHOUSE_BOARDS"),"Lever":boards("LEVER_BOARDS"),"Ashby":boards("ASHBY_BOARDS"),
            "Remotive":enabled("ENABLE_REMOTIVE"),"Adzuna":adzuna_countries() if os.getenv("ADZUNA_APP_ID") and os.getenv("ADZUNA_APP_KEY") else [],
            "Remote OK":enabled("ENABLE_REMOTEOK"),"We Work Remotely":enabled("ENABLE_WWR"),"Jobicy":enabled("ENABLE_JOBICY"),"Himalayas":enabled("ENABLE_HIMALAYAS"),"Arbeitnow":enabled("ENABLE_ARBEITNOW")}

async def discover(roles, locations, prefs=None):
    # All network destinations are static; query values are never used as URLs.
    prefs=prefs or {};cfg=configured_sources()
    async with httpx.AsyncClient(timeout=httpx.Timeout(20),follow_redirects=False,headers={"User-Agent":"OpenApply/4.0","Accept":"application/json"}) as client:
        semaphore=asyncio.Semaphore(4)
        async def run(name,fn,*args,cache=None):
            async with semaphore:
                try:
                    if cache:
                        provider,key,ttl=cache
                        items,error=await asyncio.wait_for(cached(provider,key,ttl,lambda:fn(client,*args)),timeout=75)
                        return name,items,error
                    return name,await asyncio.wait_for(fn(client,*args),timeout=35),None
                except Exception as exc:return name,[],type(exc).__name__
        calls=[]
        # Give shared feeds and targeted remote queries a chance before large company-board lists.
        if cfg["Remote OK"]:calls.append(run("Remote OK",remoteok,cache=("Remote OK","global",6*3600)))
        if cfg["We Work Remotely"]:calls.append(run("We Work Remotely",wwr,cache=("We Work Remotely","global",6*3600)))
        if cfg["Jobicy"]:calls.append(run("Jobicy",jobicy,cache=("Jobicy","global",6*3600)))
        if cfg["Arbeitnow"]:
            calls.append(run("Arbeitnow",arbeitnow,False,cache=("Arbeitnow","all",6*3600)))
            if prefs.get("market_scope")=="global" and prefs.get("include_relocation"):
                calls.append(run("Arbeitnow sponsorship search",arbeitnow,True,cache=("Arbeitnow","visa",6*3600)))
        home=residence(prefs)
        for role in expanded_roles(roles):
            if cfg["Himalayas"]:
                market=prefs.get("market_scope","local")
                permitted=home if market!="global" else ""
                calls.append(run("Himalayas",himalayas,role,permitted,False,cache=("Himalayas",[role.casefold(),permitted,False],3600)))
                if market=="global" and home:
                    calls.append(run("Himalayas resident search",himalayas,role,home,False,cache=("Himalayas",[role.casefold(),home,False],3600)))
            if cfg["Remotive"]:
                calls.append(run("Remotive",remotive,role,cache=("Remotive",role.casefold(),6*3600)))
        for name,fn in (("Greenhouse",greenhouse),("Lever",lever),("Ashby",ashby)):
            calls += [run(f"{name}:{b}",fn,b) for b in cfg[name]]
        for code in market_countries(prefs,cfg["Adzuna"]):
            for role in roles[:3]:
                loc=locations[0] if locations and prefs.get("market_scope","local")=="local" else ""
                calls.append(run(f"Adzuna:{code.upper()}",adzuna,role,loc,code,cache=("Adzuna",[code,role.casefold(),loc.casefold()],6*3600)))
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
    jobs={};errors=[]
    for name,items,error in results:
        if error:errors.append(f"{name}: {error}")
        for j in items:
            if j:jobs[j["external_key"]]=j
    return list(jobs.values()),list(dict.fromkeys(errors))
