const {test}=require("node:test");
const assert=require("node:assert/strict");
const vm=require("node:vm");
const fs=require("node:fs");
const path=require("node:path");

test("all workspace views render without real network or browser services",async()=>{
  const root={innerHTML:""},dialog={open:false,innerHTML:"",showModal(){this.open=true},close(){this.open=false}},toast={innerHTML:"",replaceChildren(){}};
  const context=vm.createContext({console,URL,FormData,Date,document:{getElementById:id=>id==="root"?root:id==="job-dialog"?dialog:toast,addEventListener(){}},fetch:async()=>{throw Error("offline test")},setInterval(){},setTimeout(){},clearTimeout(){}});
  vm.runInContext(fs.readFileSync(path.join(__dirname,"../static/app.js"),"utf8"),context);
  await new Promise(resolve=>setImmediate(resolve));
  const rendered=vm.runInContext(`
    state.me={name:"Test Person",email:"test@example.org",profile:{verified:true,skills:["python"],phone:"123",answers:{}},preferences:{roles:["Data Analyst"],locations:["India"],mode:"review",schedule:true,agentic_enabled:true,agent_paused:false,ai_budget:24,preparation_limit:12,auto_boards:[],experience_level:"junior",min_match:65,interval_hours:12,daily_limit:3},sources:{Lever:["example"]},authorized_boards:[],resume_filename:"resume.txt"};
    state.today={readiness:{resume:true,profile:true,sources:true,schedule:true,agents:true,worker:true},runs:[],followups:[],due:0,now:1};
    state.jobs=[{id:1,title:"Data Analyst",company:"Example",location:"India",source:"Manual import",remote:0,description:"Python",url:"https://example.org/job",updated:1,match:{score:80,reasons:["Fit"],matched_skills:["python"],missing_skills:[]}}];
    state.apps=[{id:1,job:state.jobs[0],status:"applied",draft:{},notes:"",follow_up_at:1,last_contact_at:0,attempt_at:0}];
    state.agents={tasks:[],counts:{},signals:[]};
    let results=[];
    for(const [page,label] of views){state.page=page;render();results.push([label,root.innerHTML.includes(label),root.innerHTML.length])}
    details(state.jobs[0]);results.push(["follow-up dialog",dialog.innerHTML.includes("followup-form"),dialog.innerHTML.length]);
    importDialog();results.push(["import dialog",dialog.innerHTML.includes("import-form"),dialog.innerHTML.length]);
    state.page="discover";render();results.push(["global filters",root.innerHTML.includes("Worldwide remote")&&root.innerHTML.includes("Compensation disclosed"),root.innerHTML.length]);
    results;`,context);
  for(const row of rendered){assert.equal(row[1],true,row[0]);assert.ok(row[2]>300,row[0]);}
  assert.equal(rendered.length,10);
});
