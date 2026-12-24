// Page : réseau d'abord, copie locale si le réseau manque. Photos : copie locale d'abord.
const C='cuisine-1';
self.addEventListener('install',()=>self.skipWaiting());
self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));
self.addEventListener('fetch',e=>{const u=new URL(e.request.url);if(e.request.method!=='GET'||u.origin!==location.origin)return;
 const garder=r=>{if(r.ok){const c=r.clone();caches.open(C).then(k=>k.put(e.request,c))}return r};
 e.respondWith(u.pathname.startsWith('/img/')?caches.match(e.request).then(r=>r||fetch(e.request).then(garder)):fetch(e.request).then(garder).catch(()=>caches.match(e.request).then(r=>r||Response.error())))});

self.addEventListener('push',e=>{let d={};try{d=e.data.json()}catch{}e.waitUntil(self.registration.showNotification(d.t||'On mange quoi ?',{body:d.b||'',icon:'icone.png',tag:'ce-soir'}))});
self.addEventListener('notificationclick',e=>{e.notification.close();e.waitUntil(self.clients.matchAll({type:'window',includeUncontrolled:true}).then(l=>l[0]?l[0].focus():self.clients.openWindow('./')))});
