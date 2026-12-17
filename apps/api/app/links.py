"""Normalize public HTTPS listing links without fetching them."""
import hashlib
import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

TRACKING={"fbclid","gclid","msclkid","trackingid","trk","ref","referrer","source","gh_src","lever-source","utm_source","utm_medium","utm_campaign","utm_content","utm_term"}
def clean_link(raw):
    if not isinstance(raw,str) or len(raw)>1500 or any(ord(c)<32 or ord(c)==127 for c in raw) or "\\" in raw:
        raise ValueError("Use a valid direct HTTPS listing URL")
    try:
        u=urlsplit(raw.strip())
        host=(u.hostname or "").lower().rstrip(".")
        port=u.port
        if u.scheme!="https" or u.username or u.password or port not in (None,443) or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}",host):
            raise ValueError
        if host.endswith((".local",".internal",".localhost",".test",".invalid")):raise ValueError
        try:ipaddress.ip_address(host)
        except ValueError:pass
        else:raise ValueError
        query=urlencode([(k,v) for k,v in parse_qsl(u.query,keep_blank_values=True,max_num_fields=80) if k.casefold() not in TRACKING and not k.casefold().startswith("utm_")])
        return urlunsplit(("https",host,u.path or "/",query,u.fragment))
    except (ValueError,UnicodeError):
        raise ValueError("Use a valid direct HTTPS listing URL") from None

def canonical_key(raw):
    """Conservative deduplication: don't merge different postings by title alone."""
    u=urlsplit(clean_link(raw));host=u.hostname;path=u.path.rstrip("/") or "/"
    if host in {"jobs.lever.co","jobs.eu.lever.co"}:
        path=re.sub(r"/apply$","",path)
        if re.fullmatch(r"/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+",path):
            return hashlib.sha256(("lever:"+host+":"+path).encode()).hexdigest()
    if host in {"boards.greenhouse.io","job-boards.greenhouse.io","boards.eu.greenhouse.io","job-boards.eu.greenhouse.io"}:
        m=re.fullmatch(r"/([A-Za-z0-9_-]+)/jobs/(\d+)",path)
        if m:return hashlib.sha256(("greenhouse:"+m.group(1)+":"+m.group(2)).encode()).hexdigest()
    if host=="jobs.ashbyhq.com":
        path=re.sub(r"/application$","",path)
        if re.fullmatch(r"/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+",path):
            return hashlib.sha256(("ashby:"+path).encode()).hexdigest()
    if host in {"www.linkedin.com","linkedin.com"}:
        m=re.fullmatch(r"/jobs/view/(?:[^/]*-)?(\d+)",path)
        if m:return hashlib.sha256(("linkedin:"+m.group(1)).encode()).hexdigest()
    return hashlib.sha256(urlunsplit(("https",host,path,urlencode(sorted(parse_qsl(u.query,keep_blank_values=True))),u.fragment)).encode()).hexdigest()
