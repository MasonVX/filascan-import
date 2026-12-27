// Run with playwright-core and the FilaMan frontend checkout available.
const { chromium } = require('playwright-core');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const frontend = process.env.FILAMAN_FRONTEND || '../filaman-system/frontend';
const css = fs.readFileSync(process.env.FILAMAN_CSS || path.join(frontend,'src/styles/global.css'),'utf8');
const tokens = css.match(/(?:^:root|^html\[data-theme="(?:light|brand|dark)"\])\s*\{[^}]*\}/gm);
assert.equal(tokens.length,4);
const fonts = [400,500,600,700].map(w =>
  '@font-face{font-family:"Space Grotesk";font-weight:'+w+';src:url("/'+w+'.woff2")}').join('\n');

(async () => {
  const browser = await chromium.launch({channel:'chrome',headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1080,height:840}});
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    let standalone = false;
    let saved;
    let profileLanguage = 'en';
    const cleanupRequests = [];
    let cleanupRows = [
      {filament_id:612,name:'Cyan',field:'diameter_mm',before:5.29462817e-315,after:1.75,
        spool_id:null,spool_ids:[29,30],token:'selected-diameter',known_signature:true},
      {filament_id:612,name:'Cyan',field:'spool_width_mm',before:11.489999771118164,after:null,
        spool_id:29,spool_ids:[29],token:'unselected-width',known_signature:true},
      {filament_id:618,name:'Dark Red',field:'spool_width_mm',before:11.489999771118164,after:null,
        spool_id:55,spool_ids:[55],protected:true,known_signature:true}
    ];
    let releaseLateStyles;
    const lateStylesReady = new Promise(resolve => { releaseLateStyles = resolve; });
    await page.route('**/*', route => {
      const url = new URL(route.request().url()), p = url.pathname;
      if (p === '/') return route.fulfill({contentType:'text/html',body:
        '<html data-theme="dark"><style>'+tokens.join('\n')+
        'body{margin:0}iframe{display:block;width:100%;height:100vh;border:0}</style>'+
        '<script>localStorage.setItem("theme","light")</script>'+
        '<iframe id="plugin-frame" sandbox="allow-same-origin allow-scripts allow-forms allow-popups allow-downloads allow-popups-to-escape-sandbox" src="http://test.local/plugin-page/spool_scanner_plugin"></iframe>'});
      if (p === '/plugin-page/spool_scanner_plugin') return route.fulfill({path:'spool_scanner_plugin/page.html',contentType:'text/html'});
      if (p === '/plugin-fonts.css') return standalone ? route.fulfill({status:404}) :
        route.fulfill({body:fonts,contentType:'text/css'});
      if (p === '/late-theme.css') return lateStylesReady.then(() => route.fulfill({
        contentType:'text/css', body:'html:root[data-theme="dark"]{--accent:#226688}'
      }));
      if (p.endsWith('.woff2')) return route.fulfill({contentType:'font/woff2',path:path.join(
        frontend,'node_modules/@fontsource/space-grotesk/files/space-grotesk-latin-'+p.slice(1,4)+'-normal.woff2')});
      if (p === '/api/v1/me') return route.fulfill({json:{language:profileLanguage}});
      if (p === '/api/v1/filascan-import/cleanup') {
        const method = route.request().method();
        cleanupRequests.push(method);
        if (method === 'GET') return route.fulfill({json:{checked:2,imports_checked:0,rows:cleanupRows}});
        const {tokens} = route.request().postDataJSON();
        assert.deepEqual(tokens,['selected-diameter']);
        cleanupRows = cleanupRows.filter(row=>!tokens.includes(row.token));
        return route.fulfill({json:{applied:tokens.length}});
      }
      if (p === '/api/v1/filascan-import/config') {
        if (route.request().method() === 'PUT') {
          saved = route.request().postDataJSON();
          return route.fulfill({json:{}});
        }
        return route.fulfill({json:{devices:[
          {id:1,name:'Scanner',is_active:true,allowed:false},
          {id:2,name:'Offline',is_active:false,allowed:false}
        ]}});
      }
      return route.fulfill({status:204});
    });
    await page.goto('http://test.local/');
    const frame = page.frames().find(f=>f.url().includes('plugin-page'));
    await frame.locator('[data-device-id="1"]').check();
    assert(await frame.locator('[data-device-id="2"]').isDisabled());
    await frame.evaluate(() => document.fonts.ready);
    assert(await frame.evaluate(() => [...document.fonts].some(f=>f.family.includes('Space Grotesk') && f.status==='loaded')));
    for (const theme of ['dark','brand','light','dark']) {
      const expected = await page.evaluate(theme => {
        document.documentElement.dataset.theme = theme;
        const style = getComputedStyle(document.documentElement);
        const probe = document.createElement('span');
        document.body.append(probe);
        const colors = ['--bg','--bg-elevated','--text','--accent'].map(key=>{
          probe.style.color = style.getPropertyValue(key).trim();
          return getComputedStyle(probe).color;
        });
        probe.remove();
        return colors;
      },theme);
      await frame.waitForFunction(t=>document.documentElement.dataset.theme===t,theme);
      const actual = await frame.evaluate(() => {
        const color = (selector,prop='backgroundColor')=>getComputedStyle(document.querySelector(selector))[prop];
        return [color('body'),color('.card'),color('body','color'),color('#save')];
      });
      assert.deepEqual(actual,expected,theme);
      assert(await frame.locator('[data-device-id="1"]').isChecked());
    }
    // Stylesheet loaded after mounting, with no change to the host theme.
    const accent = () => frame.locator('#save').evaluate(el=>getComputedStyle(el).backgroundColor);
    const initialAccent = await accent();
    await page.evaluate(() => {
      const link = document.createElement('link');
      link.rel = 'stylesheet';
      link.href = '/late-theme.css';
      document.head.append(link);
    });
    try {
      assert.equal(await accent(),initialAccent);
    } finally { releaseLateStyles(); }
    await frame.waitForFunction(()=>getComputedStyle(document.querySelector('#save')).backgroundColor==='rgb(34, 102, 136)');
    await page.evaluate(()=>document.documentElement.style.setProperty('--accent','#ad39ef'));
    await frame.waitForFunction(()=>getComputedStyle(document.querySelector('#save')).backgroundColor==='rgb(173, 57, 239)');
    await frame.locator('#save').click();
    await frame.getByText('Selection saved.').waitFor();
    assert.deepEqual(saved,{allowed_device_ids:[1]});
    await frame.getByRole('heading', {name:'Spool Scanner',exact:true}).waitFor();
    assert.equal(await frame.title(),'Spool Scanner · FilaMan');
    await frame.getByRole('heading', {name:'Data cleanup'}).waitFor();
    assert.equal(await frame.locator('[data-lang]').count(),0);
    profileLanguage = 'de-DE';
    await page.reload();
    const german = page.frameLocator('#plugin-frame');
    await german.getByText('Autorisierte Geräte').waitFor();
    await german.getByRole('heading', {name:'Spool Scanner',exact:true}).waitFor();
    assert.equal(await german.locator('html').evaluate(el=>el.ownerDocument.title),'Spool Scanner · FilaMan');
    await german.getByRole('heading', {name:'Datenbereinigung'}).waitFor();
    await german.getByRole('button', {name:'Importe prüfen'}).click();
    await german.getByText('Davon Profile mit Importmerkmalen 0', {exact:false}).waitFor();
    await german.getByText('Cyan (#612) · Verknüpfte Spulen #29, #30', {exact:false}).waitFor();
    await german.getByText('→ 1,75', {exact:false}).waitFor();
    await german.getByText('Dark Red (#618) · Spule #55', {exact:false}).waitFor();
    await german.getByText('Mit FilaMan-DB verknüpft', {exact:false}).waitFor();
    assert.equal(await german.locator('#findings input').count(),2);
    assert.equal(await german.locator('#findings input:checked').count(),0);
    const apply = german.getByRole('button', {name:'Auswahl übernehmen'});
    await german.locator('input[value="selected-diameter"]').check();
    assert(await apply.isDisabled());
    const downloadReady = page.waitForEvent('download');
    await german.getByRole('button', {name:'Vorschau mit Originalwerten sichern'}).click();
    assert.match((await downloadReady).suggestedFilename(),/^spool-scanner-\d+\.json$/);
    await apply.click();
    const dialog = german.getByRole('dialog', {name:'Korrekturen übernehmen?'});
    await dialog.getByText('Ausgewählte Änderungen: 1').waitFor();
    await dialog.getByRole('button', {name:'Abbrechen'}).click();
    await dialog.waitFor({state:'hidden'});
    assert.deepEqual(cleanupRequests,['GET']);
    await apply.click();
    await dialog.getByRole('button', {name:'Änderungen bestätigen'}).click();
    await german.getByText('Übernommen 1').waitFor();
    await german.getByText('Hinweise und Vorschläge 2', {exact:false}).waitFor();
    assert.deepEqual(cleanupRequests,['GET','POST','GET']);
    await page.setViewportSize({width:360,height:720});
    assert(await german.locator('html').evaluate(el=>el.scrollWidth <= innerWidth));
    profileLanguage = 'en';
    cleanupRows = [];
    await page.reload();
    await german.getByRole('button', {name:'Check imports'}).click();
    await german.getByText('None of the checked issues were found.', {exact:false}).waitFor();
    assert(await german.getByRole('button', {name:'Apply selection'}).isDisabled());
    assert.deepEqual(cleanupRequests,['GET','POST','GET','GET']);
    standalone = true;
    await page.goto('http://test.local/plugin-page/spool_scanner_plugin');
    await page.locator('[data-device-id="1"]').waitFor();
    assert.deepEqual(await page.evaluate(()=>[
      document.documentElement.dataset.theme,getComputedStyle(document.body).backgroundColor,document.fonts.size
    ]), ['light','rgb(248, 246, 241)',0]);
    // A different origin cannot read the host and must retain the local palette.
    await page.goto('http://other.test/');
    const cross = page.frames().find(f=>f.url().includes('plugin-page'));
    await cross.locator('[data-device-id="1"]').waitFor();
    assert.deepEqual(await cross.evaluate(()=>[
      document.documentElement.dataset.theme,getComputedStyle(document.body).backgroundColor
    ]), ['light','rgb(248, 246, 241)']);
    assert.deepEqual(errors,[]);
    console.log('Theme sync, fonts, profile language and opt-in cleanup passed');
  } finally { await browser.close(); }
})().catch(err=>{console.error(err); process.exitCode=1;});
