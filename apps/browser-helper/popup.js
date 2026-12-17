"use strict";
const allowedHosts = new Set(["jobs.lever.co","jobs.eu.lever.co","boards.greenhouse.io","job-boards.greenhouse.io","boards.eu.greenhouse.io","job-boards.eu.greenhouse.io","jobs.ashbyhq.com"]);
function parsePacket(raw) {
  const obj = JSON.parse(raw);
  if (!obj || obj.version !== 1 || typeof obj.name !== "string" || typeof obj.email !== "string" || typeof obj.phone !== "string") throw new Error("Paste the contact packet copied from Mission Control.");
  const data = {name:obj.name.trim(),email:obj.email.trim(),phone:obj.phone.trim()};
  if (!data.name || data.name.length > 200 || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(data.email) || data.email.length > 254 || data.phone.length > 60) throw new Error("Contact packet is invalid.");
  return data;
}
function fillContact(data) {
  // This function is serialized by Chromium and runs in the active tab only.
  const names = data.name.split(/\s+/);
  const fields = {
    name:data.name, fullname:data.name, applicantname:data.name, firstname:names.length>1?names[0]:"", lastname:names.length>1?names.slice(1).join(" "):"",
    email:data.email, emailaddress:data.email, applicantemail:data.email, phone:data.phone, phonenumber:data.phone, applicantphone:data.phone, tel:data.phone
  };
  const aliases = {"name":"name","given-name":"firstname","family-name":"lastname","email":"email","tel":"tel"};
  let count=0;
  for (const input of document.querySelectorAll("input")) {
    if (!["text","email","tel"].includes(input.type) || input.value.trim() || input.disabled || input.readOnly || input.getClientRects().length===0 || getComputedStyle(input).visibility!=="visible" || !input.form && !input.closest("[role=form]")) continue;
    const normalize=s=>String(s||"").toLowerCase().replace(/[^a-z]/g,"");
    const key=aliases[input.autocomplete] || [input.name,input.id].map(normalize).find(x=>Object.hasOwn(fields,x)) || (input.type==="email"?"email":input.type==="tel"?"tel":"");
    const value=fields[key];
    if (!value) continue;
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value").set.call(input,value);
    input.dispatchEvent(new Event("input",{bubbles:true}));input.dispatchEvent(new Event("change",{bubbles:true}));count++;
  }
  return count;
}
if (typeof document !== "undefined") {
  const button=document.getElementById("fill"),status=document.getElementById("status"),packet=document.getElementById("packet");
  button.addEventListener("click",async()=>{
    button.disabled=true;status.textContent="";
    try {
      const data=parsePacket(packet.value);
      const [tab]=await chrome.tabs.query({active:true,currentWindow:true});
      const url=new URL(tab.url);
      if(url.protocol!=="https:" || !allowedHosts.has(url.hostname)) throw new Error("Open a supported Lever, Greenhouse or Ashby application page first.");
      const [result]=await chrome.scripting.executeScript({target:{tabId:tab.id},func:fillContact,args:[data]});
      const count=result?.result||0;
      status.textContent=count?("Filled "+count+" field(s). Verify every value, especially your name."):"No recognized empty contact fields found. Fill the form manually.";
      packet.value="";
    } catch(error) {status.textContent=error instanceof Error?error.message:"Unable to fill this form."}
    finally{button.disabled=false}
  });
}
if (typeof module !== "undefined") module.exports={parsePacket,fillContact};
