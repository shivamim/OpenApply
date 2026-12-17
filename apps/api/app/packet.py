"""Application materials are generated locally and never uploaded automatically."""
import io
import json
import re
import zipfile
from pathlib import Path
from docx import Document
from docx.shared import Pt, Inches

def safe_filename(value):
    name=re.sub(r"[^A-Za-z0-9_. -]","_",Path(str(value)).name)[:120]
    return name or "resume.txt"

def docx_bytes(user,packet):
    d=Document()
    section=d.sections[0]
    section.top_margin=section.bottom_margin=Inches(.7)
    section.left_margin=section.right_margin=Inches(.8)
    normal=d.styles["Normal"];normal.font.name="Calibri";normal.font.size=Pt(10.5)
    d.add_heading(user["name"],0)
    d.add_paragraph(user["email"])
    d.add_heading("Relevant skills",1)
    d.add_paragraph(", ".join(packet.get("matched_skills",[])) or "See original resume below.")
    if packet.get("evidence"):
        d.add_heading("Relevant resume evidence",1)
        for quote in packet["evidence"]:d.add_paragraph(quote,style="List Bullet")
    # Preserve all extracted source text, not fabricated job titles/chronology.
    d.add_heading("Original resume content",1)
    for line in user["resume_text"].splitlines():
        if line.strip():d.add_paragraph(line.strip())
    result=io.BytesIO();d.save(result);return result.getvalue()

def archive(user,task,job):
    packet=json.loads(task["packet"])
    assessment=json.loads(task["assessment"])
    output=io.BytesIO()
    with zipfile.ZipFile(output,"w",zipfile.ZIP_DEFLATED) as z:
        z.writestr("READ-ME.txt","OpenApply private application packet\nReview every claim and employer form before submitting. The extractive resume highlights exact source evidence and retains original text. Generated drafts are not automatically submitted.\n"+job["url"])
        z.writestr("original/"+safe_filename(user["resume_name"]),user["resume"])
        z.writestr("tailored-resume-review.docx",docx_bytes(user,packet))
        z.writestr("cover-letter-draft.txt",packet.get("cover_letter","") or "No AI cover letter generated.")
        z.writestr("recruiter-message-draft.txt",packet.get("recruiter_message","") or "No AI recruiter message generated.")
        z.writestr("interview-prep.txt","\n".join(packet.get("interview_questions",[])) or "No AI interview questions generated.")
        z.writestr("screening-review.json",json.dumps(packet.get("screening",[]),ensure_ascii=False,indent=2))
        z.writestr("evidence-assessment.json",json.dumps(assessment,ensure_ascii=False,indent=2))
    output.seek(0);return output
