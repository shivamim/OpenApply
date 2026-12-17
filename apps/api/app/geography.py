"""Conservative job market classification. Never infer visa or legal eligibility."""
import json
import math
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from .countries import COUNTRIES

ALIASES={v.casefold():k for k,v in COUNTRIES.items()}
ALIASES.update({"united states":"US","united states of america":"US","usa":"US","u.s.":"US",
    "united kingdom":"GB","uk":"GB","great britain":"GB","england":"GB","scotland":"GB",
    "south korea":"KR","north korea":"KP","czech republic":"CZ","russia":"RU","vietnam":"VN",
    "taiwan":"TW","turkey":"TR","türkiye":"TR","united arab emirates":"AE","uae":"AE",
    "the netherlands":"NL","the philippines":"PH","hong kong":"HK","new zealand":"NZ",
    "south africa":"ZA","ivory coast":"CI","côte d'ivoire":"CI","palestine":"PS","bolivia":"BO"})
WORLDWIDE={"worldwide","anywhere","global","work from anywhere","remote worldwide","remote anywhere","worldwide remote","anywhere in the world"}
# Do not infer countries from broad regions or ambiguous two-letter words.
REGION=re.compile(r"\b(emea|apac|latam|europe|asia|africa|americas|north america|south america|middle east|european union)\b",re.I)

FIELDS={"work_mode":("TEXT","unknown"),"remote_scope":("TEXT","unknown"),
    "eligible_countries":("TEXT","[]"),"country_code":("TEXT",""),"timezone_offsets":("TEXT","[]"),
    "employment_type":("TEXT",""),"seniority":("TEXT",""),"salary_min":("REAL",None),
    "salary_max":("REAL",None),"salary_currency":("TEXT",""),"salary_period":("TEXT",""),
    "salary_estimated":("INTEGER",0),"expires_at":("INTEGER",0),"visa":("TEXT","unknown"),
    "availability":("TEXT","active")}
DEFAULTS={k:v[1] for k,v in FIELDS.items()}
# Jobs from bounded remote feeds are not kept in active search until forever.
FRESH_FEEDS=("Jobicy","Himalayas","Remote OK","We Work Remotely","Remotive")
FRESHNESS_SQL="j.updated>=? AND (j.expires_at=0 OR j.expires_at>?) AND j.availability='active' AND (j.source NOT IN ("+",".join(repr(x) for x in FRESH_FEEDS)+") OR j.updated>=?)"

def country(value):
    s=str(value or "").strip()
    return s.upper() if s.upper() in COUNTRIES else ALIASES.get(s.casefold(),"")

def country_list(values):
    return list(dict.fromkeys(c for c in (country(v) for v in values) if c))

def read_list(value):
    if isinstance(value,list):return value
    try:
        result=json.loads(value or "[]")
        return result if isinstance(result,list) else []
    except (ValueError,TypeError):return []

def label_countries(values):
    return ", ".join(COUNTRIES.get(c,c) for c in values)

def countries_in_location(value):
    # The exact location field can contain countries after cities or a Remote prefix.
    loc=str(value or "").strip()
    parts=re.split(r"[,;/|·()\n]|\s+[-–—]\s+",loc)
    result=[]
    for part in parts:
        cleaned=re.sub(r"\b(?:remote|hybrid|on[- ]?site|only|based in|based|within)\b","",part,flags=re.I).strip(" -:")
        c=country(cleaned)
        if c and c not in result:result.append(c)
    return result

def mode(value, location, remote):
    text=str(value or "").casefold()
    loc=str(location or "").casefold()
    if "hybrid" in text or re.search(r"\bhybrid\b",loc):return "hybrid"
    if text in {"onsite","on-site","on site","in office","office"} or re.search(r"\b(?:on[- ]?site|in[- ]office)\b",loc):return "onsite"
    if text=="remote" or remote:return "remote"
    return "unknown"

def remote_location(location):
    loc=re.sub(r"\s+"," ",str(location or "").strip().casefold())
    loc=loc.replace("(", " ").replace(")", " ").strip()
    loc=re.sub(r"\s*[-–—:]\s*"," ",loc)
    loc=re.sub(r"\s+"," ",loc)
    if loc in WORLDWIDE:return "worldwide",[]
    codes=countries_in_location(location)
    # Region wording, exceptions, or unclear multiple location formats are not proof of eligibility.
    if codes:return "restricted",codes
    if REGION.search(loc) or re.search(r"\bonly\b",loc):return "restricted",[]
    return "unknown",[]

def number(value):
    try:
        if isinstance(value,bool):return None
        n=float(value)
        return n if math.isfinite(n) and 0<n<=1e12 else None
    except (TypeError,ValueError,OverflowError):return None

def timestamp(value):
    try:
        if isinstance(value,bool):return 0
        if isinstance(value,(int,float)) or str(value).isdigit():
            n=float(value)
            if n>1e11:n/=1000
            return int(n) if 0<n<4102444800 else 0
        try:dt=datetime.fromisoformat(str(value).replace("Z","+00:00"))
        except ValueError:dt=parsedate_to_datetime(str(value))
        return int(dt.replace(tzinfo=dt.tzinfo or timezone.utc).timestamp())
    except (ValueError,TypeError,OverflowError,OSError):return 0

def bounded_offsets(values):
    out=[]
    for v in values if isinstance(values,list) else []:
        try:
            if isinstance(v,bool):continue
            n=float(v)
            if math.isfinite(n) and -12<=n<=14 and n not in out:out.append(n)
        except (ValueError,TypeError):pass
    return out[:100]

def metadata(location, remote, **kw):
    result=dict(DEFAULTS)
    result["work_mode"]=mode(kw.get("work_mode"),location,remote)
    if result["work_mode"]=="remote":
        scope,codes=remote_location(location)
        if kw.get("remote_scope") in {"worldwide","restricted","unknown"}:
            scope=kw["remote_scope"];codes=country_list(kw.get("eligible_countries") or [])
        result.update(remote_scope=scope,eligible_countries=json.dumps(codes))
    else:
        codes=countries_in_location(location)
        result["country_code"]=country(kw.get("country_code")) or (codes[0] if len(codes)==1 else "")
    result["timezone_offsets"]=json.dumps(bounded_offsets(kw.get("timezone_offsets",[])))
    for key in ("employment_type","seniority","salary_period"):
        v=kw.get(key)
        result[key]=(", ".join(str(x) for x in v) if isinstance(v,list) else str(v or ""))[:120]
    # Currency and period are never assumed when not reported by the source.
    cur=str(kw.get("salary_currency") or "").upper()
    result["salary_currency"]=cur if re.fullmatch(r"[A-Z]{3}",cur) else ""
    result["salary_min"]=number(kw.get("salary_min"));result["salary_max"]=number(kw.get("salary_max"))
    if result["salary_min"] and result["salary_max"] and result["salary_min"]>result["salary_max"]:
        result["salary_min"]=result["salary_max"]=None
    result["salary_estimated"]=int(bool(kw.get("salary_estimated")))
    result["expires_at"]=timestamp(kw.get("expires_at"))
    result["visa"]=kw["visa"] if kw.get("visa") in {"sponsored","not_sponsored"} else "unknown"
    return result

def job_meta(job):
    """Use structured metadata; infer conservative display hints for old records."""
    j=dict(job)
    inferred=metadata(j.get("location"),j.get("remote"))
    for key,default in DEFAULTS.items():
        if key in j and (j[key]!=default or key in {"salary_estimated","expires_at","availability"}):
            inferred[key]=j[key]
    # Known source structured 'unknown' must not silently become worldwide.
    if j.get("source") in {"Himalayas","Jobicy"} and "remote_scope" in j:
        inferred["remote_scope"]=j["remote_scope"];inferred["eligible_countries"]=j.get("eligible_countries","[]")
    if inferred["work_mode"]!="remote":
        inferred.update(remote_scope="unknown",eligible_countries="[]")
    return inferred

def active(job, now):
    j=dict(job);m=job_meta(j)
    return (m["availability"]=="active" and (not m["expires_at"] or m["expires_at"]>now)
            and (j.get("updated",j.get("_seen_at",now))>=now-(86400 if j.get("source") in FRESH_FEEDS else 14*86400)))

def residence(prefs):
    # Legacy location preferences are not a declaration of residence.
    return country(prefs.get("home_country"))

def assess(job,prefs):
    j=dict(job);m=job_meta(j);home=residence(prefs)
    market=prefs.get("market_scope","local")
    targets=country_list(prefs.get("target_countries",[]))
    locations=prefs.get("locations",[])
    loc=str(j.get("location","")).casefold()
    explicit=any(x.casefold()!="remote" and re.search(r"(?<!\w)"+re.escape(x.casefold())+r"(?!\w)",loc) for x in locations if x.strip())
    wm=m["work_mode"]
    if (prefs.get("remote_only") or market=="remote") and wm!="remote":
        return "restricted","Remote-only preference; this is not a confirmed remote job"
    if wm=="remote":
        offsets=read_list(m["timezone_offsets"])
        offset=prefs.get("utc_offset")
        if offsets and len(offsets)<24 and offset is None:
            return "review","Employer timezone requirements need confirmation"
        if offsets and offset is not None and offset not in offsets:
            return "restricted","Your UTC offset is not listed by the employer"
        codes=read_list(m["eligible_countries"])
        if m["remote_scope"]=="worldwide":
            # Free-text worldwide claims are not proof of unconditional hiring.
            desc=str(j.get("description",""))
            if re.search(r"\b(?:work authori[sz]ation|work permit|residency requirement|must (?:reside|be based|be located|live|have the right to work)|only (?:applicants|candidates|residents)|(?:US|U\.S\.|UK|EU) (?:citizens|residents|only)|no visa sponsorship)\b",desc,re.I):
                return "review","Worldwide label; description mentions additional hiring restrictions"
            if market in {"global","remote"} or prefs.get("remote_only") or any(x.casefold()=="remote" for x in locations):
                return "match","Listed worldwide remote; confirm employer hiring and work authorization"
            return "review","Worldwide remote; outside your configured local search"
        if m["remote_scope"]=="restricted":
            if codes and home and home in codes:
                return "match","Your residence country is listed; confirm employer hiring requirements"
            if codes and home:return "restricted","Your residence country is not listed"
            return "review","Country or regional remote restrictions need confirmation"
        return "review","Remote location eligibility is unspecified"
    c=m["country_code"]
    if c and home and c!=home:
        if market=="global" and (prefs.get("include_relocation") or c in targets):
            return "relocation","International opportunity; relocation/work authorization needs confirmation"
        return "restricted","Outside your residence country; relocation and work authorization unconfirmed"
    if explicit or (home and c==home and market=="global"):
        return "match","Location preference aligns; verify work authorization if required"
    if market=="global" and (c in targets or prefs.get("include_relocation")):
        return "relocation","Location outside confirmed preferences; check relocation and work authorization"
    return "review","Location requirements need review"

def market_countries(prefs, configured):
    home=residence(prefs)
    market=prefs.get("market_scope","local")
    target=country_list(prefs.get("target_countries",[]))
    if market=="global":
        selected=([home] if home else [])+target if target else []
        return [c for c in configured if not selected or c.upper() in selected]
    if market=="remote":return []
    return [c for c in configured if c.upper()==home] if home else configured[:1]
