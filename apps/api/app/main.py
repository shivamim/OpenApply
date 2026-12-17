from __future__ import annotations
import hashlib, io, json, logging, os, re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated
from urllib.parse import urlparse
import httpx
from fastapi import Depends, FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, create_engine, select, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

log=logging.getLogger('openapply')
DATABASE_URL=os.getenv('DATABASE_URL','sqlite:///./openapply.db')
if DATABASE_URL.startswith('postgres://'): DATABASE_URL='postgresql://'+DATABASE_URL[len('postgres://'):]
engine=create_engine(DATABASE_URL,connect_args={'check_same_thread':False} if DATABASE_URL.startswith('sqlite') else {},pool_pre_ping=True)
SessionLocal=sessionmaker(engine,expire_on_commit=False)
class Base(DeclarativeBase):pass
class Profile(Base):
 __tablename__='profiles'
 user_id:Mapped[str]=mapped_column(String(200),primary_key=True)
 name:Mapped[str]=mapped_column(String(200),default='')
 email:Mapped[str]=mapped_column(String(300),default='')
 resume_text:Mapped[str]=mapped_column(Text,default='')
 resume_filename:Mapped[str]=mapped_column(String(255),default='')
 skills:Mapped[str]=mapped_column(Text,default='[]')
 preferences:Mapped[str]=mapped_column(Text,default='{}')
 updated_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),default=lambda:datetime.now(timezone.utc))
class Job(Base):
 __tablename__='jobs'
 id:Mapped[int]=mapped_column(Integer,primary_key=True,autoincrement=True)
 external_key:Mapped[str]=mapped_column(String(100),unique=True,index=True)
 title:Mapped[str]=mapped_column(String(300))
 company:Mapped[str]=mapped_column(String(300))
 location:Mapped[str]=mapped_column(String(300),default='Remote')
 url:Mapped[str]=mapped_column(Text)
 source:Mapped[str]=mapped_column(String(80))
 description:Mapped[str]=mapped_column(Text,default='')
 remote:Mapped[bool]=mapped_column(Boolean,default=False)
 published_at:Mapped[str]=mapped_column(String(80),default='')
 discovered_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),default=lambda:datetime.now(timezone.utc))
class Application(Base):
 __tablename__='applications'
 __table_args__=(UniqueConstraint('user_id','job_id',name='uq_user_job'),)
 id:Mapped[int]=mapped_column(Integer,primary_key=True,autoincrement=True)
 user_id:Mapped[str]=mapped_column(String(200),index=True)
 job_id:Mapped[int]=mapped_column(ForeignKey('jobs.id'))
 status:Mapped[str]=mapped_column(String(30),default='saved')
 notes:Mapped[str]=mapped_column(Text,default='')
 updated_at:Mapped[datetime]=mapped_column(DateTime(timezone=True),default=lambda:datetime.now(timezone.utc))
@asynccontextmanager
async def lifespan(_:FastAPI):
 Base.metadata.create_all(engine)
 yield
app=FastAPI(title='OpenApply API',version='0.1.0',lifespan=lifespan)
origins=[x.strip() for x in os.getenv('CORS_ORIGINS','http://localhost:3000').split(',') if x.strip()]
app.add_middleware(CORSMiddleware,allow_origins=origins,allow_credentials=True,allow_methods=['GET','POST','PATCH','DELETE','PUT'],allow_headers=['Authorization','Content-Type'])
security=HTTPBearer(auto_error=False)
def get_db():
 with SessionLocal() as db:yield db
def current_user(credentials:Annotated[HTTPAuthorizationCredentials|None,Depends(security)])->str:
 if not credentials:raise HTTPException(401,'Sign in required')
 if os.getenv('AUTH_MODE','clerk')=='dev':
  if os.getenv('ENVIRONMENT')=='production':raise HTTPException(500,'Dev authentication cannot run in production')
  if credentials.credentials!=os.getenv('DEV_AUTH_TOKEN','local-development-only'):raise HTTPException(401,'Invalid dev token')
  return 'local-developer'
 try:
  import jwt
  from jwt import PyJWKClient
  issuer=os.environ['CLERK_ISSUER'].rstrip('/')
  key=PyJWKClient(f'{issuer}/.well-known/jwks.json').get_signing_key_from_jwt(credentials.credentials)
  claims=jwt.decode(credentials.credentials,key.key,algorithms=['RS256'],issuer=issuer,options={'verify_aud':bool(os.getenv('CLERK_AUDIENCE'))},audience=os.getenv('CLERK_AUDIENCE') or None)
  return str(claims['sub'])
 except Exception:raise HTTPException(401,'Invalid authentication token') from None
User=Annotated[str,Depends(current_user)]
DB=Annotated[Session,Depends(get_db)]
class Preferences(BaseModel):
 roles:list[str]=Field(default_factory=lambda:['AI Engineer','Data Analyst','Data Scientist'],max_length=15)
 locations:list[str]=Field(default_factory=lambda:['Remote'],max_length=15)
 remote_only:bool=False
 min_match:int=Field(65,ge=0,le=100)
 experience_level:str=Field('junior',max_length=50)
class ProfileUpdate(BaseModel):
 name:str=Field('',max_length=200)
 email:str=Field('',max_length=300)
 skills:list[str]=Field(default_factory=list,max_length=150)
 preferences:Preferences=Field(default_factory=Preferences)
class ApplicationUpdate(BaseModel):
 status:str
 notes:str=Field('',max_length=4000)
ALLOWED_STATUSES={'saved','drafted','ready','applied','interview','offer','rejected','withdrawn'}
def ensure_profile(db:Session,user:str)->Profile:
 p=db.get(Profile,user)
 if not p:
  p=Profile(user_id=user,preferences=Preferences().model_dump_json());db.add(p);db.commit();db.refresh(p)
 return p
def profile_dict(p:Profile)->dict:
 return {'name':p.name,'email':p.email,'resume_filename':p.resume_filename,'resume_preview':p.resume_text[:1200],'skills':json.loads(p.skills),'preferences':json.loads(p.preferences)}
@app.get('/health')
def health():return {'status':'ok','service':'openapply'}
@app.get('/me')
def get_profile(user:User,db:DB):return profile_dict(ensure_profile(db,user))
@app.put('/me')
def update_profile(body:ProfileUpdate,user:User,db:DB):
 p=ensure_profile(db,user);p.name,p.email,p.skills,p.preferences=body.name,body.email,json.dumps(body.skills),body.preferences.model_dump_json();p.updated_at=datetime.now(timezone.utc);db.commit();return profile_dict(p)
SKILLS=['python','sql','pytorch','tensorflow','scikit-learn','pandas','numpy','fastapi','next.js','react','power bi','excel','machine learning','deep learning','langchain','langgraph','llm','rag','docker','aws','azure','git','javascript','typescript','data analysis','statistics','postgresql','etl','tableau','airflow','spark','nlp','computer vision','agentic ai']
def extract_skills(text:str)->list[str]:
 lower=text.lower();return [s for s in SKILLS if re.search(r'(?<!\w)'+re.escape(s)+r'(?!\w)',lower)]
async def groq_json(system:str,user_text:str)->dict|None:
 key=os.getenv('GROQ_API_KEY')
 if not key:return None
 async with httpx.AsyncClient(timeout=40) as client:
  response=await client.post('https://api.groq.com/openai/v1/chat/completions',headers={'Authorization':f'Bearer {key}'},json={'model':os.getenv('GROQ_MODEL','openai/gpt-oss-20b'),'messages':[{'role':'system','content':system+' Return only a valid JSON object.'},{'role':'user','content':user_text[:16000]}],'temperature':0.1,'response_format':{'type':'json_object'}})
  response.raise_for_status();return json.loads(response.json()['choices'][0]['message']['content'])
@app.post('/me/resume')
async def upload_resume(user:User,db:DB,file:UploadFile=File(...)):
 name=file.filename or 'resume';ext=os.path.splitext(name)[1].lower()
 if ext not in ('.pdf','.docx'):raise HTTPException(400,'Only PDF and DOCX resumes are supported')
 raw=await file.read(5_000_001)
 if len(raw)>5_000_000:raise HTTPException(413,'Resume exceeds the 5 MB limit')
 try:
  if ext=='.pdf':
   import pymupdf
   doc=pymupdf.open(stream=raw,filetype='pdf');text='\n'.join(page.get_text() for page in doc[:15])
  else:
   from docx import Document
   doc=Document(io.BytesIO(raw));text='\n'.join([p.text for p in doc.paragraphs]+[c.text for t in doc.tables for row in t.rows for c in row.cells])
 except Exception:raise HTTPException(400,'Could not parse this resume') from None
 if len(text.strip())<30:raise HTTPException(422,'Resume has too little extractable text; scanned PDFs require OCR')
 skills=extract_skills(text)
 try:
  output=await groq_json('Extract technical skills from this resume. Schema: {"skills": ["skill"]}. Only include skills actually supported by the text.',text)
  if output and isinstance(output.get('skills'),list):skills=list(dict.fromkeys(skills+[str(s).lower()[:80] for s in output['skills'] if isinstance(s,str)]))[:100]
 except Exception as exc:log.warning('Groq extraction unavailable: %s',type(exc).__name__)
 p=ensure_profile(db,user);p.resume_filename,p.resume_text,p.skills=os.path.basename(name)[:255],text[:100000],json.dumps(skills);p.updated_at=datetime.now(timezone.utc);db.commit();return {'filename':p.resume_filename,'characters':len(text),'skills':skills}
async def collect_remotive(client:httpx.AsyncClient,search:str)->list[dict]:
 response=await client.get('https://remotive.com/api/remote-jobs',params={'search':search,'limit':60});response.raise_for_status()
 return [{'key':f"remotive:{j['id']}",'title':j.get('title',''),'company':j.get('company_name',''),'location':j.get('candidate_required_location') or 'Remote','url':j.get('url',''),'source':'Remotive','description':re.sub('<[^>]*>',' ',j.get('description',''))[:15000],'remote':True,'published_at':j.get('publication_date','')} for j in response.json().get('jobs',[])]
async def collect_himalayas(client:httpx.AsyncClient,search:str)->list[dict]:
 response=await client.get('https://himalayas.app/jobs/api',params={'q':search,'limit':40});response.raise_for_status();body=response.json();jobs=body.get('jobs',[]) if isinstance(body,dict) else []
 return [{'key':f"himalayas:{j.get('guid') or j.get('id') or hashlib.sha256(str(j.get('applicationLink','')).encode()).hexdigest()[:20]}",'title':j.get('title',''),'company':j.get('companyName',''),'location':j.get('locationRestrictions') and ', '.join(str(x) for x in j.get('locationRestrictions',[])) or 'Remote','url':j.get('applicationLink') or j.get('url') or '','source':'Himalayas','description':re.sub('<[^>]*>',' ',j.get('description',''))[:15000],'remote':True,'published_at':str(j.get('pubDate',''))} for j in jobs]
@app.post('/jobs/discover')
async def discover_jobs(user:User,db:DB,query:str=Query('data',min_length=2,max_length=90)):
 ensure_profile(db,user);result=[];errors=[]
 async with httpx.AsyncClient(timeout=18,follow_redirects=True,headers={'User-Agent':'OpenApply/0.1 (job discovery)'}) as client:
  for name,adapter in (('Remotive',collect_remotive),('Himalayas',collect_himalayas)):
   try:result.extend(await adapter(client,query))
   except Exception as exc:log.warning('Job source %s unavailable: %s',name,type(exc).__name__);errors.append(f'{name} temporarily unavailable')
 added=0
 for j in result:
  if not j['title'] or not j['url'] or urlparse(j['url']).scheme!='https':continue
  if db.scalar(select(Job.id).where(Job.external_key==j['key'])):continue
  db.add(Job(external_key=j['key'],title=j['title'][:300],company=j['company'][:300],location=j['location'][:300],url=j['url'],source=j['source'],description=j['description'],remote=j['remote'],published_at=j['published_at'][:80]));added+=1
 db.commit();return {'found':len(result),'added':added,'source_errors':errors}
def match_score(job:Job,p:Profile)->dict:
 skills=json.loads(p.skills);prefs=json.loads(p.preferences);searchable=f'{job.title} {job.description}'.lower();matched=[s for s in skills if s.lower() in searchable];skill_score=len(matched)/max(len(skills),1)*60;roles=prefs.get('roles',[]);title=job.title.lower();title_match=any(r.lower() in title or len(set(r.lower().split())&set(title.split()))>=2 for r in roles);role_score=25 if title_match else 0;locations=prefs.get('locations',[]);loc_score=15 if (job.remote and 'remote' in [x.lower() for x in locations]) or any(x.lower() in job.location.lower() for x in locations if x.lower()!='remote') else 0
 return {'score':round(min(100,skill_score+role_score+loc_score)),'matched_skills':matched,'reasons':[f'{len(matched)} resume skills mentioned','Target role match' if title_match else 'Role differs from preferences','Location preference match' if loc_score else 'Check location eligibility']}
def job_dict(j:Job,p:Profile,app_status:str|None=None)->dict:
 return {'id':j.id,'title':j.title,'company':j.company,'location':j.location,'url':j.url,'source':j.source,'description':j.description[:1800],'remote':j.remote,'published_at':j.published_at,'match':match_score(j,p),'application_status':app_status}
@app.get('/jobs')
def list_jobs(user:User,db:DB,limit:int=Query(80,ge=1,le=200),min_score:int=Query(0,ge=0,le=100)):
 p=ensure_profile(db,user);jobs=db.scalars(select(Job).order_by(Job.discovered_at.desc()).limit(500)).all();statuses={a.job_id:a.status for a in db.scalars(select(Application).where(Application.user_id==user)).all()};results=[job_dict(j,p,statuses.get(j.id)) for j in jobs];return sorted((j for j in results if j['match']['score']>=min_score),key=lambda j:j['match']['score'],reverse=True)[:limit]
@app.post('/applications/{job_id}')
def save_application(job_id:int,user:User,db:DB):
 if not db.get(Job,job_id):raise HTTPException(404,'Job not found')
 item=db.scalar(select(Application).where(Application.user_id==user,Application.job_id==job_id))
 if item:return {'id':item.id,'status':item.status}
 item=Application(user_id=user,job_id=job_id);db.add(item);db.commit();db.refresh(item);return {'id':item.id,'status':item.status}
@app.get('/applications')
def list_applications(user:User,db:DB):
 p=ensure_profile(db,user);entries=db.scalars(select(Application).where(Application.user_id==user).order_by(Application.updated_at.desc())).all();return [{'id':a.id,'status':a.status,'notes':a.notes,'updated_at':a.updated_at.isoformat(),'job':job_dict(db.get(Job,a.job_id),p)} for a in entries]
@app.patch('/applications/{application_id}')
def update_application(application_id:int,body:ApplicationUpdate,user:User,db:DB):
 item=db.get(Application,application_id)
 if not item or item.user_id!=user:raise HTTPException(404,'Application not found')
 if body.status not in ALLOWED_STATUSES:raise HTTPException(422,'Invalid application status')
 item.status,item.notes,item.updated_at=body.status,body.notes,datetime.now(timezone.utc);db.commit();return {'id':item.id,'status':item.status}
@app.post('/jobs/{job_id}/application-draft')
async def create_application_draft(job_id:int,user:User,db:DB):
 p=ensure_profile(db,user);job=db.get(Job,job_id)
 if not job:raise HTTPException(404,'Job not found')
 if not p.resume_text.strip():raise HTTPException(422,'Upload your resume first')
 prompt=f'Candidate resume:\n{p.resume_text[:12000]}\n\nJob title: {job.title}\nCompany: {job.company}\nJob description:\n{job.description[:7500]}'
 try:output=await groq_json('You are a truthful career application assistant. Based ONLY on the resume, return JSON with keys summary, cover_letter, strengths (array of strings), gaps (array of strings). Do not fabricate experience, credentials or accomplishments. Do not invent contact details. Cover letter must be ready for human review.',prompt)
 except Exception as exc:log.warning('Draft generation failed: %s',type(exc).__name__);raise HTTPException(503,'Groq is temporarily unavailable') from None
 if not output:raise HTTPException(503,'GROQ_API_KEY is not configured')
 return {'job_id':job_id,'draft':output,'requires_review':True,'submitted':False}
@app.get('/stats')
def stats(user:User,db:DB):
 applications=db.scalars(select(Application).where(Application.user_id==user)).all();statuses={s:sum(a.status==s for a in applications) for s in ALLOWED_STATUSES};return {'total_jobs':len(db.scalars(select(Job.id)).all()),'applications':len(applications),'interviews':statuses['interview'],'offers':statuses['offer'],'by_status':statuses}
