// Remplace le stockage de Claude : même interface, données gardées par le serveur, file d'attente si le réseau manque.
(()=>{
const API=/^(localhost|127\.)/.test(location.hostname)?'http://127.0.0.1:8765/cuisine-api':'https://politiscan-qpmd.onrender.com/cuisine-api',KC='cuisine-cle',KF='cuisine-file',KX='cuisine-seul',KE='cuisine-tel',KP='cuisine-notifs';
const lire=k=>{try{return localStorage.getItem(k)}catch{return null}},ecr=(k,v)=>{try{v==null?localStorage.removeItem(k):localStorage.setItem(k,v)}catch{}};
const h=location.hash.slice(1),hc=/^cle=([\w-]{24,64})$/.exec(h)?.[1],hi=/^import=([a-z0-9,-]+)$/.exec(h)?.[1];
let cle=hc||lire(KC);if(hc&&hc!==lire(KC)){ecr(KC,hc);ecr(KF,null)}
if(cle&&!hc&&!hi)history.replaceState(null,'','#cle='+cle);
let file=[];try{file=JSON.parse(lire(KF))||[]}catch{}
// une seule fois par téléphone : ce qui a été noté ici sans partir au serveur est envoyé avant d'afficher sa version
const KR='cuisine-rattrapage';let avant=null;if(!lire(KR))try{avant=JSON.parse(lire('onmangequoi1'))}catch{}
function rattraper(){if(lire(KR))return;for(const c of['stock','liste','prix','produits','recettes','envies','semaine','couple','gouts','avis'])for(const i in avant?.[c]||{}){const x=avant[c][i],y=docs[c]?.[i];if(!x||typeof x!=='object'||!/^[a-z0-9-]{1,90}$/.test(i)||file.some(o=>o[0]===c&&o[1]===i))continue;const z={...y,...x};if(!y||JSON.stringify(z)!==JSON.stringify(y))file.push([c,i,z])}ecr(KF,JSON.stringify(file));ecr(KR,'1');avant=null}
let v='',docs=null,subs={},envoi=false,mort=false,ko=0;
const $=i=>document.getElementById(i),lien=()=>location.origin+location.pathname+'#cle='+cle;
const etat=t=>{const e=$('sync');if(e){e.textContent=t;e.hidden=!t}};
async function api(p,body){const c=new AbortController(),t=setTimeout(()=>c.abort(),75000);try{const r=await fetch(API+p,{method:body?'POST':'GET',cache:'no-store',signal:c.signal,headers:{'X-Cuisine':cle||'',...(body?{'Content-Type':'application/json'}:{})},body:body&&JSON.stringify(body)});if(!r.ok){let m='';try{m=(await r.json()).detail}catch{}throw{code:r.status,m:typeof m==='string'?m:''}}return await r.json()}finally{clearTimeout(t)}}
function diffuser(){if(!docs)return;const d=JSON.parse(JSON.stringify(docs));for(const[c,i,x]of file){d[c]??={};x?d[c][i]=x:delete d[c][i]}
 for(const c in subs)subs[c]({metadata:{fromCache:false},docs:Object.entries(d[c]||{}).map(([id,x])=>({id,data:()=>x}))})}
async function tour(){if(envoi||mort||!cle)return;envoi=true;
 try{while(file.length){const lot=file.slice(0,100);try{await api('/ecrire',{ops:lot,de:lire(KE)||''})}catch(e){if(e.code===422||e.code===413){etat('Une modification a été refusée : '+(e.m||'trop longue'));file.splice(0,lot.length);ecr(KF,JSON.stringify(file));continue}throw e}
   if(docs)for(const[c,i,x]of lot){docs[c]??={};x?docs[c][i]=x:delete docs[c][i]}file.splice(0,lot.length);ecr(KF,JSON.stringify(file))}
  const r=await api('/etat?v='+v);if(r.docs){v=r.v;docs=r.docs;rattraper()}ko=0;etat('');if(r.docs)diffuser()}
 catch(e){ko++;if(e?.code===401){mort=true;etat('Ce lien de cuisine ne marche pas. Redemande le lien complet.')}else etat(docs?'Hors connexion. Vos modifications partiront dès que le réseau revient.':'Connexion à votre cuisine… Ça peut prendre une minute si personne ne l’a ouverte récemment.')}
 envoi=false}
const op=(p,x)=>{const[c,i]=p.split('/');file=file.filter((o,n)=>(envoi&&n<100)||o[0]!==c||o[1]!==i);file.push([c,i,x]);ecr(KF,JSON.stringify(file));tour();return Promise.resolve()};
const db={doc:p=>({set:x=>op(p,x),delete:()=>op(p,null)}),collection:c=>({onSnapshot:f=>{subs[c]=f;if(docs)diffuser();return()=>delete subs[c]}})};
window.claude={use:n=>Promise.resolve(n==='db'&&cle?db:null)};
window.cuisine={cle:()=>cle,seul:()=>lire(KX)||cle,passer:()=>ecr(KX,'1'),
 async creer(code){const r=await api('/creer',{code});cle=r.cle;ecr(KC,cle);ecr(KX,null);let l={};try{l=JSON.parse(lire('onmangequoi1'))||{}}catch{}
  file=[];for(const c of['stock','liste','prix','produits','recettes','envies','semaine','couple','gouts','avis'])for(const i in l[c]||{})file.push([c,i,l[c][i]]);
  if(hi)for(const i of hi.split(','))if(!l.stock?.[i])file.push(['stock',i,{nom:i}]);ecr(KF,JSON.stringify(file));location.hash='cle='+cle;location.reload()},
 async inviter(b){const u=lien();try{if(navigator.share){await navigator.share({title:'On mange quoi ?',text:'Notre cuisine partagée',url:u});return}}catch(e){if(e.name==='AbortError')return}try{await navigator.clipboard.writeText(u);b.textContent='Lien copié'}catch{b.textContent=u}}};
// rappel de 18 h
const b64=x=>Uint8Array.from(atob(x.replace(/-/g,'+').replace(/_/g,'/')+'='.repeat((4-x.length%4)%4)),c=>c.charCodeAt(0));
const iphone=/iPhone|iPad/.test(navigator.userAgent)||(navigator.platform==='MacIntel'&&navigator.maxTouchPoints>1),installe=navigator.standalone||matchMedia('(display-mode:standalone)').matches;
const pref=()=>{try{return{r:true,c:true,...JSON.parse(lire(KP))}}catch{return{r:true,c:true}}};
async function choisir(e){const b=e.target.closest('[data-pref]');if(!b)return;const p=pref(),k=b.dataset.pref;p[k]=!p[k];b.disabled=true;try{const s=await(await navigator.serviceWorker.ready).pushManager.getSubscription();if(s){await api('/abonner',{sub:s.toJSON(),...p,essai:false});ecr(KP,JSON.stringify(p))}await rappel()}catch(x){$('r-txt').textContent=x?.m||'Ça n’a pas marché. Réessaie dans une minute.'}b.disabled=false}
async function rappel(){const b=$('r-on'),t=$('r-txt');if(!b)return;$('rappel').hidden=!cle;const ok='serviceWorker'in navigator&&'PushManager'in window&&'Notification'in window;
 if(!ok){b.hidden=true;t.textContent=iphone&&!installe?'Pour l’activer sur iPhone : dans Safari, touche Partager, « Sur l’écran d’accueil », puis ouvre l’appli depuis son icône et reviens ici.':'Ce navigateur ne gère pas les notifications.';return}
 const s=await navigator.serviceWorker.getRegistration().then(r=>r?.pushManager.getSubscription()).catch(()=>null);ecr(KE,s?s.endpoint:null);const p=pref();$('r-opt').hidden=!s;document.querySelectorAll('#r-opt button').forEach(x=>{const o=!!p[x.dataset.pref];x.setAttribute('aria-pressed',o);x.textContent=(o?'✓ ':'')+(x.dataset.pref==='r'?'Plat du soir, 18 h':'Articles ajoutés')});b.className=s?'alt':'go';b.hidden=false;b.dataset.on=s?'1':'';b.textContent=s?'Tout couper':'Activer les notifications';t.textContent=s?'Activées sur ce téléphone. Choisis ce que tu veux recevoir :':'Le plat du soir à 18 h, et une alerte quand l’autre ajoute un article aux courses. À activer sur chaque téléphone.'}
async function basculer(){const b=$('r-on'),t=$('r-txt');b.disabled=true;try{
  if(b.dataset.on){const s=await(await navigator.serviceWorker.ready).pushManager.getSubscription();if(s){await api('/desabonner',{sub:s.toJSON()});await s.unsubscribe()}await rappel()}
  else{if(await Notification.requestPermission()!=='granted'){t.textContent='Les notifications sont refusées. Autorise-les dans les réglages du téléphone, puis réessaie.';b.disabled=false;return}
   t.textContent='Activation…';const g=await navigator.serviceWorker.ready,s=await g.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:b64((await api('/cle-push')).cle)}),r=await api('/abonner',{sub:s.toJSON(),...pref()});await rappel();t.textContent=r.ok?'Activées. Une notification d’essai vient de partir.':'Activées, mais l’essai n’est pas parti. La prochaine arrivera normalement.'}
 }catch(e){t.textContent=e?.m||'Ça n’a pas marché. Réessaie dans une minute.'}b.disabled=false}
addEventListener('hashchange',()=>{const n=/^#cle=([\w-]{24,64})$/.exec(location.hash)?.[1];if(n&&n!==cle)location.reload()});
let n=0;setInterval(()=>{n++;if(!document.hidden&&(ko<3||n%5===0))tour()},4000);addEventListener('online',tour);document.addEventListener('visibilitychange',()=>{if(!document.hidden)tour()});
document.addEventListener('DOMContentLoaded',()=>{tour();rappel();$('r-on').onclick=basculer;$('r-opt').onclick=choisir;$('b-lien').onsubmit=e=>{e.preventDefault();const k=/cle=([\w-]{24,64})/.exec($('b-url').value)?.[1];if(k){location.hash='cle='+k;location.reload()}else $('b-msg').textContent='Ce lien n’est pas complet : il doit contenir « cle= ».'};if(!window.cuisine.seul())$('bienvenue').hidden=false;$('invite').hidden=!cle;$('solo').hidden=!!cle;
 $('b-form').onsubmit=async e=>{e.preventDefault();const b=$('b-go');b.disabled=true;$('b-msg').textContent='Création… ça peut prendre une minute si le serveur dormait.';try{await window.cuisine.creer($('b-code').value)}catch(x){$('b-msg').textContent=x?.m||'Le serveur ne répond pas. Réessaie dans une minute.';b.disabled=false}};
 $('b-solo').onclick=()=>{window.cuisine.passer();$('bienvenue').hidden=true};$('b-inv').onclick=e=>window.cuisine.inviter(e.currentTarget);$('b-re').onclick=()=>{$('bienvenue').hidden=false}});
const courses=()=>document.querySelector('nav [data-tab=courses]')?.click();
if('serviceWorker'in navigator)navigator.serviceWorker.addEventListener('message',e=>{if(e.data==='courses')courses()});
if(new URLSearchParams(location.search).get('o')==='courses')addEventListener('load',()=>{history.replaceState(null,'',location.pathname+location.hash);courses()});
if('serviceWorker'in navigator&&location.protocol==='https:')navigator.serviceWorker.register('sw.js').catch(()=>{});
})();
