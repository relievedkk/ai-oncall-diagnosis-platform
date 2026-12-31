/* Local SVG charts. Buckets are rolling UTC intervals, labels use the viewer's time zone. */
const OnCallActivity = (() => {
    'use strict';
    const format = (value) => value.toLocaleString('zh-CN');
    const pad = (value) => String(value).padStart(2, '0');
    const units = [
        [86400, '天'],
        [3600, '小时'],
        [60, '分钟'],
    ];
    function intervalLabel(seconds) {
        const unit = units.find(([n]) => seconds % n === 0);
        return unit ? '每 ' + seconds / unit[0] + ' ' + unit[1] : '每 ' + format(seconds) + ' 秒';
    }
    function axisTop(peak) {
        // Four intervals, with integer ticks even for low-traffic services.
        const base = 10 ** Math.floor(Math.log10(Math.max(1, peak / 4)));
        const step = [1, 2, 2.5, 3, 4, 5, 6, 8, 10].find(
            (n) => n * 4 * base >= peak && Number.isInteger(n * base)
        );
        return 4 * step * base;
    }
    function points(series, status, countGroup, errorStates) {
        if (!series?.bins?.length) return [];
        const start = Date.parse(series.started_at);
        const step = series.interval_seconds * 1000;
        if (!Number.isFinite(start) || !Number.isFinite(step) || step <= 0) return [];
        const failures = status
            ? status
                  .split(',')
                  .filter((s) => errorStates.split(',').includes(s))
                  .join(',')
            : errorStates;
        return series.bins.map((bin, i) => ({
            from: start + i * step,
            to: start + (i + 1) * step,
            count: countGroup(bin, status),
            failed: failures ? countGroup(bin, failures) : 0,
        }));
    }
    function time(ms, day, clock, year = false) {
        const d = new Date(ms);
        return [
            year && d.getFullYear() + '/',
            day && d.getMonth() + 1 + '/' + d.getDate(),
            clock && pad(d.getHours()) + ':' + pad(d.getMinutes()),
        ]
            .filter(Boolean)
            .join(' ')
            .replace('/ ', '/');
    }
    function element(tag, cls, text) {
        const el = document.createElement(tag);
        el.className = cls;
        if (text != null) el.textContent = text;
        return el;
    }
    function vector(name, attrs = {}) {
        const el = document.createElementNS('http://www.w3.org/2000/svg', name);
        for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
        return el;
    }
    function plot(data, top) {
        const svg = vector('svg', {
            viewBox: '0 0 600 120',
            preserveAspectRatio: 'none',
            'aria-hidden': 'true',
        });
        const defs = vector('defs');
        const gradient = vector('linearGradient', { id: 'trendWash', x1: 0, y1: 0, x2: 0, y2: '100%' });
        for (const [offset, opacity] of [
            [0, 0.26],
            [1, 0.02],
        ]) {
            gradient.append(vector('stop', { offset, 'stop-color': 'currentColor', 'stop-opacity': opacity }));
        }
        defs.append(gradient);
        svg.append(defs);
        const line = (key) =>
            data
                .map(
                    (p, i) =>
                        (i ? ' L' : 'M') +
                        ((600 * i) / (data.length - 1)).toFixed(2) +
                        ' ' +
                        (120 * (1 - p[key] / top)).toFixed(2)
                )
                .join('');
        const primary = line('count');
        svg.append(vector('path', { d: primary + ' L600 120 H0 Z', fill: 'url(#trendWash)' }));
        for (const key of ['count', 'failed']) {
            if (key === 'failed' && !data.some((p) => p.failed > 0)) continue;
            svg.append(
                vector('path', {
                    d: key === 'count' ? primary : line(key),
                    class: 'line-' + key,
                    fill: 'none',
                    'vector-effect': 'non-scaling-stroke',
                    'stroke-linejoin': 'round',
                    'stroke-linecap': 'round',
                })
            );
        }
        return svg;
    }
    function draw(host, series, status, countGroup, errorStates) {
        const data = points(series, status, countGroup, errorStates);
        const peak = Math.max(0, ...data.map((p) => p.count));
        const top = axisTop(peak);
        const interval = document.getElementById('trendInterval');
        interval.textContent = data.length ? intervalLabel(series.interval_seconds) : '';
        host.replaceChildren();
        if (data.length < 2 || !peak) {
            const message = element('div', 'chart-empty');
            const symbol = vector('svg', { class: 'oc-icon', 'aria-hidden': 'true' });
            symbol.append(vector('use', { href: '#i-trend' }));
            message.append(symbol, element('span', '', data.length ? '当前范围内没有任务' : '暂无趋势数据'));
            host.append(message);
            return;
        }
        const grid = element('div', 'trend-grid');
        const graph = element('div', 'trend-graph');
        for (let i = 0; i <= 4; i++) {
            const row = element('span', 'axis-y', format(((4 - i) * top) / 4));
            row.setAttribute('aria-hidden', 'true');
            grid.append(row);
        }
        const x = element('div', 'axis-x');
        x.setAttribute('aria-hidden', 'true');
        const span = data.at(-1).to - data[0].from;
        for (let i = 0; i <= 4; i++) {
            const day = span > 86400000;
            x.append(element('span', '', time(data[0].from + (i * span) / 4, day, !day, span >= 31536000000)));
        }
        const cursor = element('div', 'trend-cursor');
        const tip = element('div', 'trend-tooltip');
        const range = element('input', 'trend-range');
        range.type = 'range';
        range.min = 0;
        range.max = data.length - 1;
        range.value = data.length - 1;
        range.setAttribute('aria-label', '任务趋势，按创建时间分组，使用方向键查看各时段');
        const pin = element('span', 'trend-pin');
        cursor.append(pin);
        tip.setAttribute('aria-hidden', 'true');
        const inspect = () => {
            const i = range.valueAsNumber;
            const point = data[i];
            const label = (ms) => time(ms, true, true, span >= 31536000000);
            const date = label(point.from) + ' – ' + label(point.to);
            const count = '创建任务 ' + format(point.count) + '，执行异常 ' + format(point.failed);
            range.setAttribute('aria-valuetext', date + '，' + count);
            tip.replaceChildren(element('span', '', date), element('strong', '', count));
            const position = (i * 100) / (data.length - 1) + '%';
            cursor.style.left = position;
            pin.style.bottom = (point.count * 100) / top + '%';
            tip.style.left = 'clamp(min(50%, 7rem), ' + position + ', max(50%, 100% - 7rem))';
        };
        range.addEventListener('input', inspect);
        range.addEventListener('pointermove', (event) => {
            if (event.pointerType !== 'mouse' || event.buttons) return;
            const box = graph.getBoundingClientRect();
            range.value = Math.round(((event.clientX - box.left) * (data.length - 1)) / box.width);
            inspect();
        });
        range.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') range.blur();
        });
        inspect();
        graph.append(plot(data, top), cursor, tip, range);
        grid.append(graph);
        host.append(grid, x);
    }

    function ring(parts) {
        const svg = vector('svg', { viewBox: '0 0 120 120', 'aria-hidden': 'true' });
        const total = parts.reduce((n, part) => n + part.count, 0);
        const circle = { cx: 60, cy: 60, r: 52, fill: 'none', 'stroke-width': 13 };
        const length = 104 * Math.PI;
        if (!total) svg.append(vector('circle', { ...circle, class: 'ring-base' }));
        let start = 0;
        for (const part of parts) {
            if (!part.count) continue;
            const arc = (length * part.count) / total;
            const gap = part.count === total ? 0 : Math.min(2.5, arc * 0.3);
            svg.append(
                vector('circle', {
                    ...circle,
                    class: 'ring-' + part.tone,
                    transform: 'rotate(-90 60 60)',
                    'stroke-dasharray': arc - gap + ' ' + length,
                    'stroke-dashoffset': -(start + gap / 2),
                })
            );
            start += arc;
        }
        return svg;
    }
    return { points, intervalLabel, axisTop, draw, ring };
})();
if (typeof module !== 'undefined') module.exports = OnCallActivity;
