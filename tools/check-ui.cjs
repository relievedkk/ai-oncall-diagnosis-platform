// Offline smoke test for the static client. Playwright is a development-only dependency.
// No service, user session, or local .env is opened by this check.
'use strict';
const assert = require('node:assert/strict');
const path = require('node:path');

function inspectPage() {
    const rgba = new Map();
    const ctx = document.createElement('canvas').getContext('2d', { willReadFrequently: true });
    function parse(color) {
        if (!rgba.has(color)) {
            ctx.clearRect(0, 0, 1, 1);
            ctx.fillStyle = color;
            ctx.fillRect(0, 0, 1, 1);
            const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
            rgba.set(color, [r, g, b, a / 255]);
        }
        return rgba.get(color);
    }
    const blend = (fg, bg) => bg.map((v, i) => fg[3] * fg[i] + (1 - fg[3]) * v);
    function luminance(rgb) {
        return rgb.reduce((l, channel, i) => {
            const c = channel / 255;
            return l + [0.2126, 0.7152, 0.0722][i] * (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
        }, 0);
    }
    const hex = (rgb) =>
        '#' +
        rgb
            .map((v) => Math.round(v).toString(16).padStart(2, '0'))
            .join('')
            .toUpperCase();
    const backgrounds = new Map();
    function background(el) {
        if (!el) return [255, 255, 255];
        if (!backgrounds.has(el)) {
            const color = parse(getComputedStyle(el).backgroundColor);
            backgrounds.set(
                el,
                color[3] === 1 ? color.slice(0, 3) : blend(color, background(el.parentElement))
            );
        }
        return backgrounds.get(el);
    }
    const pairs = {};
    const touch = new Set();
    const overflow = new Set();
    const id = (el) =>
        el.id
            ? '#' + el.id
            : el.localName + (el.className ? '.' + String(el.className).trim().replace(/\s+/g, '.') : '');
    const modal = document.querySelector('dialog[open]');
    function check(el, style, symbol = '') {
        const surface = background(el);
        const bg = symbol ? blend(parse(style.backgroundColor), surface) : surface;
        const fg = blend(parse(style.color), bg);
        const x = luminance(fg);
        const y = luminance(bg);
        const ratio = (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05);
        const key = hex(fg) + '/' + hex(bg);
        pairs[key] ??= { fg: hex(fg), bg: hex(bg), ratio, example: id(el) + symbol };
    }
    for (const el of document.querySelectorAll('body *')) {
        if (
            !(el instanceof HTMLElement) ||
            !el.getClientRects().length ||
            (modal && !modal.contains(el)) ||
            el.closest('[inert]')
        )
            continue;
        const style = getComputedStyle(el);
        if (
            !el.getBoundingClientRect().height ||
            !el.getBoundingClientRect().width ||
            style.visibility !== 'visible'
        )
            continue;
        // A positioned popover may extend beyond its trigger, but must stay inside the viewport.
        const popover = el.matches('.tools-btn-wrapper.active, .mode-selector-wrapper.active')
            ? el.lastElementChild.getBoundingClientRect()
            : null;
        const popoverFits = popover && popover.left >= 0 && popover.right <= innerWidth;
        if (
            !popoverFits &&
            (el.scrollWidth > el.clientWidth + 2 ||
                (el.scrollHeight > el.clientHeight + 2 && style.overflowY === 'hidden')) &&
            !el.matches(
                'input, textarea, select, pre, code, .chat-messages, .message-content table, .app-layout, .sidebar-content, .chat-container, .history-item-title, .account-meta *, .loading-overlay'
            ) &&
            style.clipPath === 'none'
        )
            overflow.add(
                id(el) +
                    ' ' +
                    el.clientWidth +
                    '/' +
                    el.scrollWidth +
                    ' x' +
                    el.clientHeight +
                    '/' +
                    el.scrollHeight
            );
        if (
            el.matches(
                'button,input:not([type=hidden]),textarea,select,summary,a[href],[tabindex="0"],[role=button]'
            ) &&
            !el.closest('details:not([open]) > :not(summary)')
        ) {
            const target = el.matches('input[type=checkbox], input[type=radio]') ? el.labels?.[0] || el : el;
            const rect = target.getBoundingClientRect();
            if (rect.width < 43.99 || rect.height < 43.99)
                touch.add(id(el) + ' ' + Math.floor(rect.width) + 'x' + Math.floor(rect.height));
        }
        if (style.opacity === '0' || style.clipPath !== 'none') continue;
        if (
            [...el.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim()) ||
            el.matches('select,input:not([type=hidden],[type=checkbox],[type=range],[type=radio]),textarea')
        )
            check(el, style);
        if (el.matches('input[placeholder],textarea[placeholder]'))
            check(el, getComputedStyle(el, '::placeholder'), '::placeholder');
        for (const pseudo of ['::before', '::after']) {
            const rule = getComputedStyle(el, pseudo);
            if (!['none', 'normal', '""'].includes(rule.content)) check(el, rule, pseudo);
        }
    }
    return { pairs: Object.values(pairs), touch: [...touch], overflow: [...overflow] };
}

async function smoke() {
    const { chromium } = require('playwright-core');
    const browser = await chromium.launch({
        headless: true,
        channel: process.env.UI_CHROME_CHANNEL || 'chrome',
    });
    const host = 'http://127.0.0.1:59055';
    const assets = path.resolve(__dirname, '..', 'static');
    const issues = [];
    const reports = [];
    const page = await browser.newPage({ locale: 'zh-CN', reducedMotion: 'reduce', serviceWorkers: 'block' });
    page.setDefaultTimeout(8000);
    page.on('pageerror', (e) => issues.push(e.message));
    const job = {
        diagnosis_id: 'ui-fixture',
        created_at: '2026-01-01T10:00:00Z',
        trigger: 'alertmanager',
        alert_status: 'firing',
        status: 'completed',
        service: 'checkout',
        alert_name: '支付接口延迟',
        severity: 'critical',
        handoff_status: 'pending',
    };
    let firstUse = true;
    let signedIn = false;
    let down = false;
    const lab = new Map([
        ['/demo/', 'demo/index.html'],
        ['/demo/app.js', 'demo/app.js'],
        ['/demo/style.css', 'demo/style.css'],
        ['/demo/interface.css', 'interface.css'],
    ]);
    const cases = [
        { id: 'cpu_load', title: 'CPU 随流量上升', service: 'checkout-api' },
        { id: 'no_alerts', title: '无活跃告警', service: 'checkout-api' },
    ];
    let mismatch = false;
    await page.route('**/*', (route) => {
        const req = route.request();
        const { origin, pathname, searchParams } = new URL(req.url());
        if (origin !== host || req.method() !== 'GET') {
            issues.push('unexpected request ' + req.method() + ' ' + origin + pathname);
            return route.abort();
        }
        if (lab.has(pathname)) return route.fulfill({ path: path.join(assets, lab.get(pathname)) });
        if (pathname === '/api/cases') return route.fulfill({ json: { cases } });
        if (pathname === '/api/replay') {
            const strategy = searchParams.get('strategy');
            const record = { metrics: 'cpu=94%' };
            return route.fulfill({
                json: {
                    mode: 'replay',
                    case_id: mismatch ? 'wrong-case' : searchParams.get('case_id'),
                    strategy,
                    diagnosis_result: {
                        outcome: 'insufficient_evidence',
                        summary: '合成重放',
                        observations: [{ text: '<img src=x> 原文', evidence_refs: ['cpu'] }],
                    },
                    evidence: [
                        {
                            evidence_ref: 'cpu',
                            evidence_type: 'metric',
                            result: strategy === 'agent' ? JSON.stringify(record) : record,
                        },
                    ],
                    trace: [{ kind: 'tool', tool: 'query_service_metrics' }],
                    elapsed_seconds: 0.15,
                },
            });
        }
        if (pathname === '/' || pathname === '/login')
            return route.fulfill({ path: path.join(assets, pathname === '/' ? 'index.html' : 'login.html') });
        if (pathname.startsWith('/static/')) {
            const file = path.resolve(assets, pathname.slice(8));
            assert.ok(file.startsWith(assets + path.sep));
            return route.fulfill({ path: file });
        }
        if (pathname === '/api/auth/sso') return route.fulfill({ json: { enabled: true } });
        if (pathname === '/api/auth/me')
            return signedIn
                ? route.fulfill({ json: { id: 1, role: 'admin', display_name: '测试账号' } })
                : route.fulfill({ status: 401, json: {} });
        if (pathname === '/api/aiops/workspace') {
            if (down) return route.fulfill({ status: 503, json: {} });
            assert.equal(searchParams.get('activity'), 'true');
            const match =
                !firstUse && !searchParams.get('q') && searchParams.get('alert_status') !== 'resolved';
            const selected =
                match && (!searchParams.get('status') || searchParams.get('status') === 'completed');
            const counts = match ? { completed: 1 } : {};
            return route.fulfill({
                json: {
                    jobs: selected ? [job] : [],
                    total: +selected,
                    status_counts: counts,
                    activity: {
                        started_at: '2026-01-01T00:00:00Z',
                        interval_seconds: 3600,
                        bins: Array.from({ length: 24 }, (_, i) => (i === 10 ? counts : {})),
                    },
                },
            });
        }
        if (pathname === '/api/aiops/jobs/ui-fixture') return route.fulfill({ json: job });
        if (pathname === '/api/aiops/jobs/ui-fixture/handoff')
            return route.fulfill({ json: { version: 0, allowed_actions: [], events: [], status: 'pending' } });
        issues.push('unhandled request ' + pathname);
        return route.abort();
    });

    async function check(name, widths = [320, 390, 900, 1440]) {
        for (const size of [100, 200])
            for (const width of widths)
                for (const theme of ['light', 'dark']) {
                    await page.setViewportSize({ width, height: 860 });
                    await page.emulateMedia({ colorScheme: theme });
                    await page.evaluate((size) => (document.documentElement.style.fontSize = size + '%'), size);
                    await page.evaluate(
                        () =>
                            new Promise((done) =>
                                requestAnimationFrame(() => requestAnimationFrame(() => done()))
                            )
                    );
                    const result = await page.evaluate(inspectPage);
                    reports.push({ name, size, width, theme, ...result });
                    const label = [name, width, size + '%', theme].join(' ');
                    for (const pair of result.pairs)
                        if (pair.ratio < 4.5) issues.push(label + ' ' + JSON.stringify(pair));
                    if (width < 900)
                        for (const hit of result.touch) issues.push(label + ' small target ' + hit);
                    for (const el of result.overflow) issues.push(label + ' overflow ' + el);
                }
        await page.evaluate(() => (document.documentElement.style.fontSize = '100%'));
    }

    try {
        await page.goto(host + '/login');
        await page.waitForSelector('#ssoLogin');
        await check('login');
        signedIn = true;
        await page.goto(host + '/');
        await page.waitForSelector('.empty-tasks');
        assert.equal(await page.isVisible('#trendPanel'), false);
        await check('first use', [320, 1440]);
        firstUse = false;
        await page.click('#boardRefresh');
        await page.waitForSelector('.oc-job-name');
        await check('dashboard');
        await page.locator('.trend-range').focus();
        await page.keyboard.press('Home');
        const before = await page.getAttribute('.trend-range', 'aria-valuetext');
        await page.keyboard.press('ArrowRight');
        assert.notEqual(before, await page.getAttribute('.trend-range', 'aria-valuetext'));
        await page.click('.oc-job-name');
        await page.waitForSelector('#summarySection h3');
        await check('detail', [320, 1440]);
        await page.keyboard.press('Escape');
        await page.waitForSelector('#jobDetail', { state: 'hidden' });
        await page.click('#filterToggle');
        await page.selectOption('#alertFilter', 'resolved');
        await page.waitForSelector('#boardMessage button');
        await check('no results', [320, 1440]);
        await page.click('#clearFilters');
        await page.waitForSelector('.oc-job-name');
        down = true;
        await page.click('#boardRefresh');
        await page.getByText('无法加载诊断任务', { exact: true }).waitFor();
        down = false;
        await page.click('#boardMessage button');
        await page.waitForSelector('.oc-job-name');
        await page.setViewportSize({ width: 390, height: 844 });
        await page.click('#allPages');
        await check('drawer', [320, 390]);
        await page.keyboard.press('Escape');
        assert.equal(await page.evaluate(() => document.activeElement.id), 'allPages');
        await page.click('[data-jump="assistant"]');
        await check('assistant', [320, 1440]);
        await page.click('#modeSelectorBtn');
        await page.keyboard.press('Escape');
        assert.equal(await page.getAttribute('#modeSelectorBtn', 'aria-expanded'), 'false');
        await page.click('#toolsBtn');
        await check('tool menu', [320, 1440]);
        await page.goto(host + '/demo/');
        await page.waitForSelector('.case-button');
        await check('replay');
        await page.click('#run');
        await page.locator('#observations > details > summary').click();
        assert.equal(await page.textContent('.evidence-info dd'), 'cpu');
        await page.locator('#observations .source summary').click();
        assert.match(await page.locator('.source pre').first().textContent(), /<img src=x>/);
        assert.equal(await page.textContent('.preview'), 'cpu=94%');
        assert.equal(await page.locator('#observations img').count(), 0);
        await page.click('#trace-fold > summary');
        await check('replay evidence', [320, 1440]);
        await page.check('[name=strategy][value=baseline]');
        assert.equal(await page.isHidden('#result'), true);
        await page.click('#run');
        await page.waitForSelector('#result');
        assert.equal(await page.textContent('.preview'), 'cpu=94%');
        await page.check('[name=strategy][value=agent]');
        assert.match(await page.textContent('#result-title'), /Agent/);
        await page.setViewportSize({ width: 390, height: 844 });
        await page.selectOption('#case-picker', 'no_alerts');
        assert.equal(await page.isHidden('#result'), true);
        mismatch = true;
        await page.click('#run');
        await page.getByText(/不匹配/).waitFor();
        assert.equal(await page.isHidden('#result'), true);
        assert.deepEqual(issues, []);
        const pairs = reports.flatMap((r) => r.pairs);
        console.log(
            reports.length +
                ' layouts passed, minimum contrast ' +
                Math.min(...pairs.map((p) => p.ratio)).toFixed(2) +
                ':1'
        );
    } finally {
        await browser.close();
    }
}

module.exports = { inspectPage };
if (require.main === module)
    smoke().catch((error) => {
        console.error(error);
        process.exitCode = 1;
    });
