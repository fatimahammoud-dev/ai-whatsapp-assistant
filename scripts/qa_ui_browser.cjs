/* Run only against the isolated QA preview. Login is entered interactively. */
const {chromium}=require('@playwright/test');
const fs=require('node:fs');
const path=require('node:path');
const assert=require('node:assert/strict');
const root='http://localhost:8001';
const out=process.argv[2] || path.join(process.cwd(),'qa-ui-evidence');
fs.mkdirSync(out,{recursive:true});
(async()=>{
 const browser=await chromium.launch({channel:'msedge',headless:false});
 try{
 const context=await browser.newContext({viewport:{width:1440,height:900},acceptDownloads:false});
 // Never allow provider authorization or any non-local network request during review.
 await context.route('**/*',route=>new URL(route.request().url()).origin===root?route.continue():route.abort());
 const page=await context.newPage(); const notes=[];
 page.on('pageerror',e=>notes.push('Page JS error: '+e.message));
 const login=await page.goto(root+'/login/');assert.equal(login.status(),200);
 await page.screenshot({path:path.join(out,'login-1440.png'),fullPage:true});
 console.log('Sign in manually as demo_owner in the new Edge window. Do not enter a real account.');
 await page.waitForURL(u=>u.origin===root && !u.pathname.startsWith('/login/'),{timeout:180000});
 await page.locator('.pg-workspace').waitFor();
 assert.match(await page.locator('h1').innerText(),/Dashboard/);
 assert.match(await page.locator('.topbar-user').innerText(),/demo_owner/);
 const nav=page.getByRole('navigation',{name:'Main navigation'});
 const pages=['Dashboard','Conversations','Bookings','Calendar','Customers','Integrations','Settings'];
 const sections=['Business profile','Services & pricing','Working hours','Closures & holidays','Booking policies','Team & permissions','Account security'];
 const urls=[];const sectionUrls=[];
 for(const label of pages){const link=nav.getByRole('link',{name:label,exact:true});const href=await link.getAttribute('href');assert.ok(href);urls.push([label,href]);}
 async function capture(label,width){await page.locator('.pg-workspace').waitFor();assert.equal(await page.locator('.pg-nav').count(),0);const overflow=await page.evaluate(()=>document.documentElement.scrollWidth>window.innerWidth+1);if(overflow)notes.push(`${label} ${width}px: horizontal overflow`);await page.screenshot({path:path.join(out,`${label.toLowerCase().replace(/[^a-z0-9]+/g,'-')}-${width}.png`),fullPage:true});}
 for(const [label,href] of urls){await nav.getByRole('link',{name:label,exact:true}).click();await page.waitForURL(u=>u.pathname===href);assert.equal(await nav.getByRole('link',{name:label,exact:true}).getAttribute('aria-current'),'page');await capture(label,1440);}
 for(const label of sections){await nav.getByRole('link',{name:'Settings',exact:true}).click();const tile=page.locator('.settings-tile').filter({hasText:label});const href=await tile.getAttribute('href');assert.ok(href);sectionUrls.push([label,href]);await tile.click();await page.waitForURL(u=>u.pathname===href);await capture(label,1440);}
 for(const width of [1024,768,390]){await page.setViewportSize({width,height:900});for(const [label,href] of [...urls,...sectionUrls]){const r=await page.goto(root+href);assert.equal(r.status(),200);await capture(label,width);}}
 await page.goto(root+'/dashboard/');await page.getByRole('button',{name:'Open navigation'}).click();assert.equal(await page.locator('[data-sidebar-toggle]').getAttribute('aria-expanded'),'true');await nav.getByRole('link',{name:'Calendar',exact:true}).waitFor({state:'visible'});await page.screenshot({path:path.join(out,'mobile-navigation-390.png')});await page.keyboard.press('Escape');
 await page.locator('[data-sidebar-toggle]').click();await nav.getByRole('link',{name:'Calendar',exact:true}).click();await page.waitForURL('**/workspace/calendar/');
 fs.writeFileSync(path.join(out,'browser-report.txt'),['QA browser navigation completed.',...notes,notes.length?'REVIEW REQUIRED':'No page errors or viewport overflow detected.','No external provider actions or business mutations were tested.'].join('\n'));
 console.log('Browser evidence:',out);if(notes.length)process.exitCode=1;
 }finally{await browser.close();}
})().catch(e=>{console.error('Browser review stopped:',e.message);process.exitCode=1;});
