const byId=id=>document.getElementById(id);
function totals(rows){const sums={};for(const row of rows){const digits=row.currency==='JPY'?0:2;const parts=row.amount.split('.');if(!/^\d+$/.test(parts[0])||(parts[1]||'').length>digits)throw new Error('金额精度错误');const minor=BigInt(parts[0])*10n**BigInt(digits)+BigInt((parts[1]||'').padEnd(digits,'0')||'0');sums[row.currency]=(sums[row.currency]||0n)+minor;}return Object.fromEntries(Object.entries(sums).map(([currency,minor])=>{const digits=currency==='JPY'?0:2;const text=minor.toString().padStart(digits+1,'0');return [currency,digits?text.slice(0,-digits)+'.'+text.slice(-digits):text];}));}
let page=0,rows=[{key:'',currency:'CNY',amount:'',difference:false,reason:''}],reviewed=null;
async function api(path,body){const response=await fetch(path,{method:body?'POST':'GET',headers:{'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});const data=await response.json();if(!response.ok)throw new Error(data.error);return data;}
function invalidate(){reviewed=null;byId('submit').disabled=true;}
function render(){byId('rows').replaceChildren();byId('page').textContent='第 '+(page+1)+' 页，共 '+Math.ceil(rows.length/2)+' 页';
for(let i=page*2;i<Math.min(rows.length,page*2+2);i++){const box=document.createElement('fieldset');const title=document.createElement('legend');title.textContent='明细 '+(i+1);box.append(title);
for(const [field,name] of [['key','流水标识'],['currency','币种'],['amount','未清金额'],['difference','存在差异'],['reason','差异说明']]){const label=document.createElement('label');label.textContent=name;const input=document.createElement(field==='currency'?'select':'input');input.dataset.index=i;input.dataset.field=field;
if(field==='currency'){for(const value of ['CNY','USD','JPY']){const option=document.createElement('option');option.value=value;option.textContent=value;input.append(option);}}
if(field==='difference'){input.type='checkbox';input.checked=rows[i][field];}else input.value=rows[i][field];
if(field==='reason'){input.required=rows[i].difference;input.disabled=!rows[i].difference;}
input.addEventListener('change',()=>{rows[i][field]=field==='difference'?input.checked:input.value;invalidate();if(field==='difference'||field==='currency')render();});label.append(input);box.append(label);}byId('rows').append(box);}}
function payload(){return {request_id:byId('request_id').value,party:byId('party').value,cutoff:byId('cutoff').value,source_digest:byId('source_digest').value,rows:structuredClone(rows)};}
byId('login').onclick=async()=>{try{await api('/login',{user:byId('user').value,password:byId('password').value});byId('session').textContent='已登录';}catch(e){byId('session').textContent=e.message;}};
byId('add').onclick=()=>{rows.push({key:'',currency:'CNY',amount:'',difference:false,reason:''});page=Math.floor((rows.length-1)/2);invalidate();render();};
byId('previous').onclick=()=>{page=Math.max(0,page-1);render();};byId('next').onclick=()=>{page=Math.min(Math.ceil(rows.length/2)-1,page+1);render();};
byId('review').onclick=()=>{reviewed=payload();const sums=totals(rows);byId('preview').textContent=JSON.stringify({application:reviewed,totals:sums},null,2);byId('submit').disabled=false;};
for(const id of ['request_id','party','cutoff','source_digest'])byId(id).addEventListener('change',invalidate);
byId('submit').onclick=async()=>{byId('submit').disabled=true;try{const r=await api('/submit',reviewed);byId('result').textContent='回执 '+r.receipt+' 摘要 '+r.digest;}catch(e){byId('result').textContent='提交结果需核实：'+e.message;}};
byId('lookup').onclick=async()=>{const r=await api('/receipt?request_id='+encodeURIComponent(byId('lookup_id').value));byId('receipt').textContent=JSON.stringify(r,null,2);};render();
