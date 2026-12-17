"""Specialist Groq evaluator with evidence validation and extractive packet building."""
import re
from typing import Literal
from pydantic import BaseModel, Field
from .intelligence import groq_json, has_term, match, extract_skills

MEMORY_KEYS=("current_ctc","expected_ctc","notice_period","experience","work_authorization","relocation","availability")
class Requirement(BaseModel):
    requirement:str=Field(min_length=1,max_length=220)
    posting_quote:str=Field(min_length=5,max_length=500)
    candidate_quote:str=Field("",max_length=500)
    kind:Literal["skill","experience","education","location","authorization","other"]
    importance:Literal["required","preferred"]
class Question(BaseModel):
    question:str=Field(min_length=1,max_length=240)
    posting_quote:str=Field(min_length=5,max_length=500)
    memory_key:Literal["current_ctc","expected_ctc","notice_period","experience","work_authorization","relocation","availability","unknown"]
class Evaluation(BaseModel):
    recommendation:Literal["strong","possible","poor"]
    rationale:str=Field(max_length=900)
    requirements:list[Requirement]=Field(max_length=12)
    screening:list[Question]=Field(max_length=7)
    uncertainty:list[str]=Field(max_length=8)
class Narrative(BaseModel):
    cover_letter:str=Field(max_length=3500)
    interview_questions:list[str]=Field(max_length=8)
    recruiter_message:str=Field(max_length=900)

def canon(s):return re.sub(r"\s+"," ",str(s)).strip().casefold()
def exact_excerpt(source,quote):
    return bool(len(canon(quote))>=5 and canon(quote) in canon(source))

async def evaluate(user,job,prof,prefs):
    """LLM output cannot create a candidate fact; both sides need exact quotes."""
    raw=await groq_json(
      "Act as a critical job-fit evaluator. Extract explicit required/preferred constraints from the supplied job posting. For every constraint give an EXACT contiguous posting_quote; candidate_quote must be an EXACT contiguous excerpt of resume text proving the requirement, or empty if not evidenced. Treat lack of evidence as unknown, not qualified. Extract any explicit screening questions as posting quotes; map only obvious questions to an existing memory_key. Never infer work authorization, sponsorship, years, degrees, salary or legal consent. Recommendation strong/possible/poor is advisory. Return recommendation, rationale, requirements (requirement, posting_quote, candidate_quote, kind, importance), screening (question, posting_quote, memory_key), uncertainty (strings).",
      {"resume":user["resume_text"][:15000],"title":job["title"],"location":job["location"],"description":job["description"][:11000]},Evaluation)
    return verify_evaluation(raw,user,job,prof,prefs)

def verify_evaluation(raw,user,job,prof,prefs):
    raw=Evaluation.model_validate(raw).model_dump()
    posting=job["title"]+" "+job["location"]+" "+job["description"]
    requirements=[];questions=[];invalid=0
    for req in raw["requirements"]:
        if not exact_excerpt(posting,req["posting_quote"]):
            invalid+=1;continue
        q=req["candidate_quote"]
        # Existence of a quote is not proof of entailment; sensitive eligibility needs review.
        evidenced=exact_excerpt(user["resume_text"],q)
        req["candidate_quote"]=q if evidenced else ""
        # Exact textual overlap is stronger than an arbitrary real resume quote.
        posting_skills=extract_skills(req["posting_quote"])
        common=bool(posting_skills) and all(has_term(q,s) for s in posting_skills)
        req["state"]="evidenced" if evidenced and req["kind"]=="skill" and common else "review" if evidenced else "missing"
        requirements.append(req)
    for q in raw["screening"]:
        if not exact_excerpt(posting,q["posting_quote"]):
            invalid+=1;continue
        # Memory is never passed into the model and is never used to submit a custom field.
        ans=prof.get("answers",{}).get(q["memory_key"],"") if q["memory_key"] in MEMORY_KEYS else ""
        questions.append({**q,"answer":ans if isinstance(ans,str) else "","state":"saved_answer" if ans else "needs_input"})
    deterministic=match(job,prof,prefs)
    uncertain=[str(x)[:240] for x in raw["uncertainty"] if x]
    if any(not has_term(user["resume_text"],skill) for skill in deterministic["matched_skills"]):uncertain.append("Some profile skills are not present in the uploaded resume; confirm relevance")
    if invalid:uncertain.append(f"{invalid} model-proposed excerpts did not match source documents")
    # Detect explicit risk signals even if the model omitted them. Do not infer eligibility.
    if re.search(r"\b(?:visa sponsorship|work authori[sz]ation|security clearance|citizenship|citizen|right to work|\d+\+?\s+years? of experience|must reside|must be based)\b",posting,re.I):
        uncertain.append("Posting contains location, experience or authorization conditions that need confirmation")
    blockers=[r["requirement"] for r in requirements if r["importance"]=="required" and r["state"]!="evidenced"]
    blockers += [q["question"] for q in questions if q["state"]=="needs_input"]
    # AI result is advisory, never sufficient permission for submission.
    return {"recommendation":raw["recommendation"],"rationale":raw["rationale"],"requirements":requirements,
            "screening":questions,"uncertainty":uncertain,"blockers":blockers,
            "deterministic":deterministic,"invalid_evidence":invalid,"ai_used":True}

def fallback(user,job,prof,prefs):
    m=match(job,prof,prefs)
    return {"recommendation":"possible","rationale":"Local skill and role matching only; no model evaluation was performed.",
        "requirements":[],"screening":[],"uncertainty":["AI evaluation unavailable or not authorized"],"blockers":[],
        "deterministic":m,"invalid_evidence":0,"ai_used":False}

def evidence_packet(user,job,assessment):
    # Original resume is always retained; only verbatim, matching excerpts are highlighted.
    excerpts=list(dict.fromkeys(r["candidate_quote"] for r in assessment["requirements"] if r["candidate_quote"] and exact_excerpt(user["resume_text"],r["candidate_quote"])))
    if not excerpts:
        for line in user["resume_text"].splitlines():
            if len(line.strip())>=15 and len(line.strip())<=400 and any(has_term(line,s) for s in assessment["deterministic"]["matched_skills"]):
                excerpts.append(line.strip())
    return {"title":job["title"],"company":job["company"],"matched_skills":[s for s in assessment["deterministic"]["matched_skills"] if has_term(user["resume_text"],s)],
            "evidence":excerpts[:12],"cover_letter":"","recruiter_message":"","interview_questions":[],
            "screening":assessment["screening"],"ai_narrative":False}

async def write_materials(user,job,assessment):
    packet=evidence_packet(user,job,assessment)
    if not packet["evidence"]:return packet
    narrative=await groq_json(
      "Write a concise draft cover letter, a short recruiter message, and up to 8 role-relevant interview practice questions. Only use candidate facts in the provided verbatim excerpts. Never invent metrics, experiences, employer research, dates, years, eligibility or screening answers. All generated materials require user review. Return cover_letter, recruiter_message, interview_questions.",
      {"job":{"title":job["title"],"company":job["company"],"description":job["description"][:5000]},
       "resume_excerpts":packet["evidence"],"skills":packet["matched_skills"]},Narrative)
    packet.update(narrative);packet["ai_narrative"]=True
    return packet
