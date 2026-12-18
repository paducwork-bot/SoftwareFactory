// Local, immutable operations. Never evaluate caller-provided JS or navigate to live URLs.
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
const require = createRequire(import.meta.url);
const [op, provider] = process.argv.slice(2);
const data = JSON.parse(readFileSync(0, 'utf8'));
const root = '/Volumes/WD_BLACK/System/';
async function browser() {
  const webkit = provider === 'webkit';
  const old = provider === 'chromium-1234';
  const pkg = old ? 'dittu/node_modules/playwright' : '9router/node_modules/playwright-core';
  const pw = require(root + 'Tools/' + pkg);
  const engine = webkit ? pw.webkit : pw.chromium;
  const executablePath = root + 'Caches/playwright/' + (webkit ? 'webkit-2405/pw_run.sh' :
    provider.replace('chromium-', 'chromium_headless_shell-') + '/chrome-headless-shell-mac-arm64/chrome-headless-shell');
  const ctx = await engine.launchPersistentContext(process.env.SF_ACTION_PROFILE, {
    executablePath, headless: true, offline: true, serviceWorkers: 'block', javaScriptEnabled: false,
    viewport: {width: data.width, height: 800}, timeout: 9000, acceptDownloads: false,
    args: webkit ? [] : ['--disable-background-networking', '--disable-extensions', '--use-mock-keychain']
  });
  try {
    await ctx.route('**/*', r => r.abort());
    const page = ctx.pages()[0] || await ctx.newPage();
    page.setDefaultTimeout(2500);
    await page.setContent('<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; form-action \'none\'; base-uri \'none\'">' + data.html);
    const loc = page.locator('css=' + data.selector);
    const count = await loc.count();
    const visible = count > 0 && await loc.first().isVisible();
    if (visible && data.click) {
      const checkbox = await loc.first().evaluate(el => el.tagName === 'INPUT' && el.type === 'checkbox');
      if (!checkbox || !await loc.first().isEnabled()) return {invalid_input: true};
      try { await loc.first().click({timeout: 1500}); }
      catch (e) {
        if (e.name === 'TimeoutError') return {invalid_input: true};
        throw e;
      }
    }
    const checked = data.click && visible ? await loc.first().isChecked() : null;
    return {count, visible, checked};
  } finally { await ctx.close(); }
}
function transform() {
  const seen = new Set();
  switch (op) {
    case 'events': return data.flatMap((s,i) => seen.has(s) ? [] : (seen.add(s), [i]));
    case 'duplicates': return data.flatMap((s,i) => seen.has(s) ? [i] : (seen.add(s), []));
    case 'contract': return data.flatMap(([a,b],i) => a === b ? [] : [i]);
    case 'pixels': return data.reduce((n,[a,b]) => n + Number(a !== b),0);
    case 'har': return [...new Set(data)].sort();
    case 'latency': return data.sort((a,b)=>a-b)[Math.ceil(data.length*0.95)-1];
    default: throw Error('unsupported operation');
  }
}
process.stdout.write(JSON.stringify(op === 'browser' ? await browser() : transform()));
