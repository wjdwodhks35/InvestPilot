const el=id=>document.getElementById(id);
let busy=false;
async function api(method='GET',data){const response=await fetch('/api/settings/toss'+(method==='TEST'?'/test':''),{method:method==='TEST'?'POST':method,headers:{'Content-Type':'application/json'},body:data?JSON.stringify(data):undefined,cache:'no-store'});if(response.status===401){location.href='/login';throw Error('로그인이 필요합니다.')}const result=await response.json();if(!response.ok)throw Error(typeof result.detail==='string'?result.detail:'설정을 처리하지 못했습니다.');return result;}
let formDirty=false;
el('toss-form').addEventListener('input',()=>formDirty=true);
function show(s){
 const source=s.config_source==='environment'?'서버 환경설정(.env / 환경변수) 사용 중':s.config_source==='saved_account'?'내 계정에 저장된 설정 사용 중'+(s.configured?'':' · 인증정보 미설정'):s.configured?'인증정보 저장됨':'인증정보 미설정';
 const storage=s.storage_error||(!s.storage_ready?'암호화 키 미설정: 화면에서 키 저장·변경은 사용할 수 없습니다. 환경설정의 키로 조회·연결 테스트는 가능합니다.':'');
 el('status').textContent=source+' · Client ID '+(s.client_id_set?'설정됨':'미설정')+' · Secret '+(s.client_secret_set?'설정됨':'미설정')+' · 계좌 '+(s.account_set?'저장됨':'미설정')+' · 시세 '+(s.connected?'연결됨':s.stream_enabled?'연결 대기':'꺼짐')+(storage?' · '+storage:'');
 el('client-id').placeholder=s.client_id_set?'이미 설정됨 · 변경할 때만 입력':'Client ID 입력';
 el('client-secret').placeholder=s.client_secret_set?'이미 설정됨 · 변경할 때만 입력':'Client Secret 입력';
 if(!formDirty)el('stream-enabled').checked=s.stream_enabled;
 el('save').disabled=!s.storage_ready;
 el('load-accounts').disabled=!s.configured||!!s.storage_error;
 el('test').disabled=!s.configured||!!s.storage_error;
 el('disconnect').disabled=!s.storage_ready||!s.configured;
}

async function action(fn){if(busy)return;busy=true;el('toss-form').querySelectorAll('button').forEach(b=>b.disabled=true);try{await fn();}catch(e){el('message').textContent=e.message;}finally{busy=false;try{show(await api());}catch(e){el('message').textContent=e.message;}}}
el('toss-form').onsubmit=e=>{e.preventDefault();action(async()=>{const data={client_id:el('client-id').value.trim()||null,client_secret:el('client-secret').value||null,account_seq:el('account-seq').value.trim()||null,stream_enabled:el('stream-enabled').checked};try{formDirty=false;show(await api('PUT',data));el('message').textContent='설정을 저장했습니다. 연결 테스트로 인증을 확인하세요.';}finally{el('client-secret').value='';el('account-seq').value='';}});};
el('test').onclick=()=>action(async()=>{el('message').textContent=(await api('TEST')).message;});
el('load-accounts').onclick=()=>action(async()=>{const response=await fetch('/api/broker/accounts',{cache:'no-store'});const result=await response.json();if(!response.ok)throw Error(typeof result.detail==='string'?result.detail:'계좌 조회 실패');el('accounts').replaceChildren();const blank=document.createElement('option');blank.value='';blank.textContent='계좌를 선택하세요';el('accounts').append(blank);result.forEach((a,i)=>{const option=document.createElement('option');option.value=a.account_seq;option.textContent=(i+1)+'번 계좌 · '+a.account_type;el('accounts').append(option);});el('accounts-label').hidden=false;el('message').textContent=result.length?'계좌를 선택한 뒤 저장하세요.':'조회된 계좌가 없습니다.';});
el('accounts').onchange=()=>{el('account-seq').value=el('accounts').value;};
el('disconnect').onclick=()=>{if(!confirm('저장된 토스 연결 정보를 해제할까요?'))return;action(async()=>{show(await api('DELETE'));el('toss-form').reset();formDirty=false;el('accounts').replaceChildren();el('accounts-label').hidden=true;el('message').textContent='토스 연결을 해제했습니다.';});};
api().then(s=>{show(s);if(s.configured&&!s.storage_error)el('load-accounts').click();}).catch(e=>el('message').textContent=e.message);
setInterval(()=>{if(!busy)api().then(show).catch(e=>el('message').textContent=e.message);},10000);

async function loadUsers(){const response=await fetch('/api/auth/users',{cache:'no-store'});if(response.status===403)return;if(!response.ok)return;const users=await response.json();el('user-management').hidden=false;el('user-list').replaceChildren();users.forEach(u=>{const item=document.createElement('li');item.textContent=u.username+(u.admin?' · 관리자':'');el('user-list').append(item);});}
el('user-form').onsubmit=async e=>{e.preventDefault();el('add-user').disabled=true;try{const response=await fetch('/api/auth/users',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:el('new-username').value.trim(),password:el('new-password').value})});const result=await response.json();if(!response.ok)throw Error(typeof result.detail==='string'?result.detail:'계정 추가 실패');el('user-message').textContent='새 계정을 추가했습니다.';el('user-form').reset();await loadUsers();}catch(err){el('user-message').textContent=err.message;}finally{el('new-password').value='';el('add-user').disabled=false;}};
loadUsers().catch(()=>{});

let outboundIP='';
el('check-ip').onclick=async()=>{el('check-ip').disabled=true;el('copy-ip').hidden=true;outboundIP='';el('ip-result').textContent='서버 IP 확인 중…';try{const response=await fetch('/api/settings/outbound-ip',{cache:'no-store'});if(response.status===401){location.href='/login';return;}const result=await response.json();if(!response.ok)throw Error(result.detail||'IP 확인 실패');outboundIP=result.ip;el('ip-result').textContent='현재 서버 발신 IP: '+outboundIP+' · 확인 시각: '+new Date(result.checked_at*1000).toLocaleTimeString();el('copy-ip').hidden=false;}catch(e){el('ip-result').textContent=e.message;}finally{el('check-ip').disabled=false;}};
el('copy-ip').onclick=async()=>{try{await navigator.clipboard.writeText(outboundIP);el('ip-result').textContent='IP를 복사했습니다: '+outboundIP;}catch(e){el('ip-result').textContent='아래 IP를 직접 복사하세요: '+outboundIP;}};

let tgBusy=false,tgPoll=null,tgPollUntil=0;
async function tgApi(method='GET',path='',data){const response=await fetch('/api/settings/telegram'+path,{method,headers:{'Content-Type':'application/json'},body:data?JSON.stringify(data):undefined,cache:'no-store'});if(response.status===401){location.href='/login';throw Error('로그인이 필요합니다.')}const result=await response.json();if(!response.ok){const error=Error(typeof result.detail==='string'?result.detail:'텔레그램 설정을 처리하지 못했습니다.');error.status=response.status;throw error;}return result;}
function tgShow(s){
 el('telegram').hidden=false;
 const source=s.source==='saved'?'연결됨'+(s.chat_label?' · '+s.chat_label+' 채팅':''):s.source==='environment'?'서버 환경변수로 연결됨':s.token_saved?'토큰 저장됨':'연결 안 됨';
 const bot=s.bot_username?' · 봇 @'+s.bot_username:'';
 const wait=s.waiting_for_message?' · 봇 메시지 대기 중':'';
 const storage=s.storage_error||(!s.storage_ready?'암호화 키 미설정: 화면에서 저장할 수 없습니다. 환경변수 방식은 사용할 수 있습니다.':'');
 el('tg-status').textContent='알림 '+source+bot+wait+(storage?' · '+storage:'');
 el('tg-token').placeholder=s.token_saved?'이미 저장됨 · 새 봇으로 바꿀 때만 입력':'123456789:ABC…';
 el('tg-save').disabled=tgBusy||!s.storage_ready;
 el('tg-test').disabled=tgBusy||!s.enabled;
 el('tg-disconnect').disabled=tgBusy||!s.token_saved;
 el('tg-detect').hidden=!s.waiting_for_message;el('tg-detect').disabled=tgBusy;
 el('tg-wait').hidden=!s.waiting_for_message;
 const shortcut=el('tg-bot-shortcut'),link=el('tg-bot-link');
 shortcut.hidden=!s.bot_link;
 if(s.bot_link)link.href=s.bot_link;
 else link.removeAttribute('href');
 link.textContent=s.bot_username?'내 봇 열기 (@'+s.bot_username+')':'내 봇 열기';
 if(s.waiting_for_message&&!tgPoll)tgStartPolling();
 if(!s.waiting_for_message)tgStopPolling();
}
function tgStopPolling(){if(tgPoll){clearInterval(tgPoll);tgPoll=null;}}
function tgStartPolling(){tgStopPolling();tgPollUntil=Date.now()+180000;el('tg-wait-note').textContent='메시지를 기다리는 중…';tgPoll=setInterval(()=>{if(Date.now()>tgPollUntil){tgStopPolling();el('tg-wait-note').textContent='자동 확인을 멈췄습니다. 메시지를 보낸 뒤 채팅 다시 찾기를 누르세요.';return;}if(!tgBusy)tgDetect(false);},3000);}
async function tgDetect(manual){try{const s=await tgApi('POST','/detect');tgShow(s);if(s.found)el('tg-message').textContent='텔레그램 채팅을 연결했습니다. 봇이 확인 메시지를 보냈습니다.';else if(manual)el('tg-message').textContent='아직 봇이 받은 메시지가 없습니다. 봇에게 메시지를 보낸 뒤 다시 시도하세요.';}catch(e){el('tg-message').textContent=e.message;if(!manual)tgStopPolling();}}
async function tgAction(fn){if(tgBusy)return;tgBusy=true;el('tg-form').querySelectorAll('button').forEach(b=>b.disabled=true);try{await fn();}catch(e){el('tg-message').textContent=e.message;}finally{tgBusy=false;try{tgShow(await tgApi());}catch(e){el('tg-message').textContent=e.message;}}}
el('tg-form').onsubmit=e=>{e.preventDefault();const token=el('tg-token').value.trim();if(!token){el('tg-message').textContent='봇 토큰을 붙여넣으세요.';return;}tgAction(async()=>{try{tgShow(await tgApi('PUT','',{bot_token:token}));el('tg-message').textContent='토큰을 확인했습니다. 이제 봇에게 메시지를 한 번 보내세요.';tgStartPolling();}finally{el('tg-token').value='';}});};
el('tg-detect').onclick=()=>tgAction(async()=>{if(!tgPoll)tgStartPolling();await tgDetect(true);});
el('tg-test').onclick=()=>tgAction(async()=>{el('tg-message').textContent=(await tgApi('POST','/test')).message;});
el('tg-disconnect').onclick=()=>{if(!confirm('화면에서 저장한 텔레그램 연결을 해제할까요?'))return;tgAction(async()=>{tgStopPolling();tgShow(await tgApi('DELETE'));el('tg-message').textContent='텔레그램 연결을 해제했습니다.';});};
tgApi().then(tgShow).catch(e=>{if(e.status!==403){el('telegram').hidden=false;el('tg-message').textContent=e.message;}});

let mdBusy=false;
async function mdApi(method='GET',path='',data){const response=await fetch('/api/settings/market-data'+path,{method,headers:{'Content-Type':'application/json'},body:data?JSON.stringify(data):undefined,cache:'no-store'});if(response.status===401){location.href='/login';throw Error('로그인이 필요합니다.')}const result=await response.json();if(!response.ok){const error=Error(typeof result.detail==='string'?result.detail:'수급 데이터 설정을 처리하지 못했습니다.');error.status=response.status;throw error;}return result;}
const mdSourceText={settings:'화면에 저장됨',environment:'서버 환경변수 사용',none:'미설정'};
function mdShow(s){
 el('market-data').hidden=false;
 const scan=s.scan_error?` · 최근 조회 실패: ${s.scan_error}`:s.scan_running?' · 데이터를 받는 중':s.scan_at?` · ${new Date(s.scan_at).toLocaleString('ko-KR',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'})} 조회, 후보 풀 ${s.candidates}개`:'';
 el('md-status').textContent=(s.configured?'수급 기반 후보 켜짐':'키 3개를 모두 넣으면 수급 기반 후보가 켜집니다. 그 전에는 거래대금 상위 15개로 후보를 찾습니다.')+scan+(s.storage_error?' · '+s.storage_error:!s.storage_ready?' · 설정 암호화 키(INVESTPILOT_SETTINGS_KEY)가 필요합니다.':'');
 for(const [field,id] of [['krx_api_key','md-krx'],['kis_app_key','md-kis-key'],['kis_app_secret','md-kis-secret']])el(id).placeholder=mdSourceText[s.keys[field]]+(s.keys[field]==='none'?'':' · 바꿀 때만 입력');
 el('md-save').disabled=mdBusy||!s.storage_ready;
 el('md-test').disabled=mdBusy||Object.values(s.keys).every(v=>v==='none');
 el('md-disconnect').disabled=mdBusy||!Object.values(s.keys).includes('settings');
}
async function mdAction(fn){if(mdBusy)return;mdBusy=true;el('md-form').querySelectorAll('button').forEach(b=>b.disabled=true);try{await fn();}catch(e){el('md-message').textContent=e.message;}finally{mdBusy=false;try{mdShow(await mdApi());}catch(e){el('md-message').textContent=e.message;}}}
el('md-form').onsubmit=e=>{e.preventDefault();const data={krx_api_key:el('md-krx').value.trim(),kis_app_key:el('md-kis-key').value.trim(),kis_app_secret:el('md-kis-secret').value.trim()};if(!Object.values(data).some(Boolean)){el('md-message').textContent='저장할 키를 입력하세요.';return;}mdAction(async()=>{try{mdShow(await mdApi('PUT','',data));el('md-message').textContent='키를 저장했습니다. 연결 테스트로 확인하세요.';}finally{['md-krx','md-kis-key','md-kis-secret'].forEach(id=>el(id).value='');}});};
el('md-test').onclick=()=>mdAction(async()=>{const s=await mdApi('POST','/test');mdShow(s);el('md-message').textContent=Object.values(s.results).map(r=>(r.ok?'성공: ':'실패: ')+r.message).join(' · ');});
el('md-disconnect').onclick=()=>{if(!confirm('화면에서 저장한 수급 데이터 키를 삭제할까요?'))return;mdAction(async()=>{mdShow(await mdApi('DELETE'));el('md-message').textContent='저장한 키를 삭제했습니다.';});};
mdApi().then(mdShow).catch(e=>{if(e.status!==403){el('market-data').hidden=false;el('md-message').textContent=e.message;}});
