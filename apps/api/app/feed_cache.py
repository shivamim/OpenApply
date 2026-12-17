"""Cross-account feed leases, provider cooldowns, and bounded stale fallback."""
import asyncio
import hashlib
import json
import secrets
from email.utils import parsedate_to_datetime
import httpx
from . import db as storage

class ProviderBusy(RuntimeError):pass

def retry_seconds(response):
    raw=response.headers.get("Retry-After","")
    try:return max(60,int(raw))
    except ValueError:
        try:return max(60,int(parsedate_to_datetime(raw).timestamp()-storage.now()))
        except (ValueError,TypeError,OverflowError):return 3600

def defer(provider, seconds):
    with storage.db() as con:
        deadline=storage.now()+max(1,min(seconds,7*86400))
        con.execute("INSERT INTO provider_limits(provider,next_at,cooldown_until) VALUES(?,?,?) ON CONFLICT(provider) DO UPDATE SET next_at=MAX(next_at,excluded.next_at),cooldown_until=MAX(cooldown_until,excluded.cooldown_until)",(provider,deadline,deadline))

async def throttle(provider, spacing):
    # Persist inter-request spacing across workers and account scans.
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        row=con.execute("SELECT next_at,cooldown_until FROM provider_limits WHERE provider=?",(provider,)).fetchone()
        stamp=storage.now();slot=max(stamp,row["next_at"] if row else stamp)
        if (row and row["cooldown_until"]>stamp) or slot-stamp>10:raise ProviderBusy("Provider cooling down")
        con.execute("INSERT INTO provider_limits(provider,next_at) VALUES(?,?) ON CONFLICT(provider) DO UPDATE SET next_at=excluded.next_at",(provider,slot+spacing))
    if slot>stamp:await asyncio.sleep(slot-stamp)
    with storage.db() as con:
        row=con.execute("SELECT cooldown_until FROM provider_limits WHERE provider=?",(provider,)).fetchone()
        if row and row["cooldown_until"]>storage.now():raise ProviderBusy("Provider cooling down")

async def cached(provider, query, ttl, fetch):
    key=provider+":"+hashlib.sha256(json.dumps(query,sort_keys=True).encode()).hexdigest()
    stamp=storage.now();token=secrets.token_hex(16)
    with storage.db() as con:
        con.execute("BEGIN IMMEDIATE")
        row=con.execute("SELECT * FROM source_cache WHERE key=?",(key,)).fetchone()
        if row:
            payload=json.loads(row["payload"]) if row["fetched"]>=stamp-86400 else []
            if row["retry_at"]>stamp or row["lease_until"]>stamp:
                return payload,row["error"] or "Feed refresh in progress; using cached results"
            if row["fetched"]>=stamp-ttl:return payload,None
        else:payload=[]
        con.execute("""INSERT INTO source_cache(key,provider,lease_until,lease_token) VALUES(?,?,?,?)
          ON CONFLICT(key) DO UPDATE SET lease_until=excluded.lease_until,lease_token=excluded.lease_token""",(key,provider,stamp+110,token))
    try:
        rows=await fetch()
        seen=storage.now()
        rows=[{**j,"_seen_at":seen} for j in rows if j]
        data=json.dumps(rows,ensure_ascii=False)
        with storage.db() as con:
            con.execute("UPDATE source_cache SET payload=?,fetched=?,retry_at=0,lease_until=0,lease_token='',error='' WHERE key=? AND lease_token=?",
                        (data,seen,key,token))
            # Bound query-cache storage; keep all active refreshes untouched.
            con.execute("DELETE FROM source_cache WHERE fetched<? AND retry_at<? AND lease_until<? AND key<>?",(seen-2*86400,seen,seen,key))
            con.execute("DELETE FROM source_cache WHERE key IN (SELECT key FROM source_cache WHERE provider=? AND lease_until<=? AND retry_at<=? ORDER BY fetched DESC,key LIMIT -1 OFFSET 300)",(provider,seen,seen))
        return rows,None
    except asyncio.CancelledError:
        with storage.db() as con:
            con.execute("UPDATE source_cache SET lease_until=0,lease_token='',retry_at=?,error='Refresh interrupted' WHERE key=? AND lease_token=?",(storage.now()+60,key,token))
        raise
    except Exception as exc:
        retry=ttl if provider in {"Jobicy","Arbeitnow","Remotive","Remote OK","We Work Remotely"} else 300
        if isinstance(exc,httpx.HTTPStatusError) and exc.response.status_code==429:
            retry=max(retry,retry_seconds(exc.response));defer(provider,retry)
        message="Rate limited; retry deferred" if isinstance(exc,httpx.HTTPStatusError) and exc.response.status_code==429 else type(exc).__name__
        with storage.db() as con:
            con.execute("UPDATE source_cache SET retry_at=?,lease_until=0,lease_token='',error=? WHERE key=? AND lease_token=?",(storage.now()+retry,message,key,token))
        return payload,message
