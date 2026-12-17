const {test}=require("node:test");
const assert=require("node:assert/strict");
const {parsePacket,fillContact}=require("./popup");
test("accepts only valid versioned basic contact packets",()=>{
  const value=parsePacket(JSON.stringify({version:1,name:" Test User ",email:"test@example.org",phone:"123",password:"never export"}));
  assert.deepEqual(value,{name:"Test User",email:"test@example.org",phone:"123"});
  assert.throws(()=>parsePacket('{"version":2}'));
  assert.throws(()=>parsePacket('{"version":1,"name":"Test","email":"invalid","phone":""}'));
});
test("fills only empty visible recognized contact fields",()=>{
  class Input {
    constructor(name,type="text",value="",options={}) {Object.assign(this,{name,id:"",type,_value:value,autocomplete:"",form:{},disabled:false,readOnly:false,events:[],...options})}
    get value(){return this._value} set value(v){this._value=v}
    getClientRects(){return this.hidden?[]:[{}]}
    closest(){return null} dispatchEvent(e){this.events.push(e.type)}
  }
  const inputs=[new Input("name"),new Input("email","email"),new Input("phone","tel","existing"),new Input("password","password"),new Input("agree","checkbox"),new Input("phone","tel","",{hidden:true}),new Input("country"),new Input("first_name"),new Input("last_name")];
  global.document={querySelectorAll:()=>inputs};global.getComputedStyle=()=>({visibility:"visible"});global.HTMLInputElement=Input;
  assert.equal(fillContact({name:"Sam Example",email:"test@example.org",phone:"123"}),4);
  assert.deepEqual(inputs.map(i=>i.value),["Sam Example","test@example.org","existing","","","","","Sam","Example"]);
  assert.deepEqual(inputs[0].events,["input","change"]);
});
