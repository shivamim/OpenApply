"""Small transparent discovery-only role family expansion, not auto-apply authorization."""
FAMILIES=(
    ("data analyst","business intelligence analyst","bi analyst","analytics analyst","reporting analyst"),
    ("ai engineer","machine learning engineer","ml engineer","generative ai engineer","llm engineer","ai developer"),
    ("data scientist","applied scientist","decision scientist"),
    ("operations analyst","business operations analyst","process analyst","operations data analyst"),
    ("product analyst","product analytics analyst","growth analyst"),
    ("backend engineer","backend developer","back end engineer","server side engineer"),
    ("frontend engineer","frontend developer","front end engineer","web developer"),
    ("software engineer","software developer","application developer"),
    ("data engineer","analytics engineer","etl developer"),
)
def role_aliases(role):
    value=role.casefold().strip()
    for family in FAMILIES:
        if value in family:return [r for r in family if r!=value]
    return []

def expanded_roles(roles,limit=5):
    out=list(dict.fromkeys(roles))[:limit]
    seen={r.casefold() for r in out}
    variants=[role_aliases(r) for r in roles[:limit]]
    for round_ in range(max(map(len,variants),default=0)):
        for family in variants:
            if len(out)>=limit:return out
            if round_<len(family) and family[round_] not in seen:
                out.append(family[round_]);seen.add(family[round_])
    return out
