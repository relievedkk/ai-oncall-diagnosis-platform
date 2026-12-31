/* Read-only catalog, impact graph and real Prometheus samples. */
(() => {
    'use strict';
    const titles = {
        up: '抓取可达', request_rate: '每秒请求', latency_p95: 'P95 延迟',
        error_rate: '错误率', cpu: 'CPU · 单核', memory: '内存'
    };
    const states = {
        no_data: '无数据', stale: '末次缺样', no_traffic: '无流量', partial: '数据不完整',
        invalid: '数据格式异常', timeout: '查询超时', unavailable: '查询失败'
    };
    const failures = new Set(['timeout', 'unavailable', 'invalid', 'partial']);
    const windows = new WeakMap();
    const fmt = (n, digits = 2) => n.toLocaleString('zh-CN', {maximumFractionDigits: digits});
    const time = seconds => new Date(seconds * 1000).toLocaleTimeString('zh-CN', {hour12: false});
    function value(metric, data) {
        if (!data) return '未配置';
        if (data.status !== 'available') return states[data.status] || '不可用';
        const n = data.latest;
        if (metric === 'up') return data.up_targets + ' / ' + data.current_series;
        if (metric === 'memory') return n >= 1073741824 ? fmt(n / 1073741824) + ' GiB' : fmt(n / 1048576) + ' MiB';
        if (metric === 'latency_p95') return fmt(1000 * n) + ' ms';
        if (metric === 'error_rate') return fmt(n * 100, 4) + '%';
        if (metric === 'cpu') return fmt(n) + '%';
        return fmt(n, 4);
    }

    // Traverse reverse edges once. Cycles never include the focus in its own impact set.
    function upstream(services, name) {
        const reverse = new Map(services.map(s => [s.name, []]));
        for (const service of services) {
            for (const dep of service.depends_on) reverse.get(dep)?.push(service.name);
        }
        const seen = new Set([name]);
        const queue = [name];
        for (const current of queue) {
            for (const next of reverse.get(current) || []) {
                if (!seen.has(next)) { seen.add(next); queue.push(next); }
            }
        }
        return {direct: reverse.get(name) || [], all: queue.slice(1)};
    }

    function el(tag, cls, text) {
        const item = document.createElement(tag);
        if (cls) item.className = 'om-' + cls;
        if (text != null) item.textContent = text;
        return item;
    }
    const note = text => el('p', 'note', text);
    function button(text, fn, cls = 'btn') {
        const item = el('button', cls, text);
        item.type = 'button';
        item.onclick = fn;
        return item;
    }

    function graph(items, selected, go, controller) {
        const section = el('section', 'card');
        const title = el('div', 'head');
        const impact = upstream(items, selected.name);
        title.append(el('h2', null, '服务依赖'), note('仅展示目录中声明的可见关系'));
        const map = new Map(items.map(item => [item.name, item]));
        const grid = el('div', 'graph');
        function side(caption, ids, components = []) {
            const col = el('div', 'branch');
            col.append(el('h3', null, caption));
            if (!ids.length && !components.length) col.append(note('暂无可见依赖'));
            for (const id of ids) {
                const item = map.get(id);
                const b = button('', () => go(id), 'node');
                b.append(el('strong', null, item.display_name), el('span', item.active ? 'danger' : 'hint',
                    item.active ? item.active + ' 条告警' : id));
                col.append(b);
            }
            if (components.length) {
                const box = el('div', 'components');
                box.append(el('span', 'hint', '外部组件 · 未采集状态'));
                for (const component of components) box.append(el('span', 'tag', component));
                col.append(box);
            }
            return col;
        }
        const center = el('div', 'focal');
        center.append(el('h3', null, selected.display_name),
            el('div', 'code', selected.name),
            el('span', selected.active ? 'danger' : 'hint', '未恢复 ' + selected.active + ' 条 · 严重 ' + selected.critical + ' 条'),
            note('负责人 ' + (selected.owner || '未登记')),
            button('查看诊断任务', () => controller.filterService(selected.name), 'link'),
            button('查看诊断质量', () => {
                controller.reviewFilters = {service:selected.name,days:30,state:'all',offset:0};
                controller.navigate('insights');
            }, 'link'));
        const arrow = show => el('span', 'edge', show ? '→' : '');
        grid.append(side('上游调用方', impact.direct), arrow(impact.direct.length), center,
            arrow(selected.depends_on.length + selected.components.length),
            side('下游依赖', selected.depends_on, selected.components));
        section.append(title, grid);
        if (impact.all.length) {
            const details = el('details', 'impact');
            details.append(el('summary', null, '可能受影响的上游 · ' + impact.all.length + ' 个服务（含间接调用方）'));
            for (const id of impact.all) details.append(button(id, () => go(id), 'link'));
            section.append(details);
        }
        return section;
    }

    function spark(points) {
        const ns = 'http://www.w3.org/2000/svg';
        const values = points.filter(Number.isFinite);
        const svg = document.createElementNS(ns, 'svg');
        svg.setAttribute('viewBox', '0 0 150 38');
        svg.setAttribute('preserveAspectRatio', 'none');
        svg.setAttribute('aria-hidden', 'true');
        if (!values.length) return svg;
        const low = Math.min(...values), high = Math.max(...values);
        const path = document.createElementNS(ns, 'path');
        let d = '', gap = true;
        points.forEach((n, index) => {
            if (!Number.isFinite(n)) { gap = true; return; }
            const x = 3 + 144 * index / (points.length - 1);
            const y = high === low ? 19 : 34 - (n - low) / (high - low) * 30;
            d += (gap ? 'M' : 'L') + x + ' ' + y + 'l0 0 ';
            gap = false;
        });
        path.setAttribute('d', d);
        svg.append(path);
        return svg;
    }

    function measurements(data) {
        const section = el('section', 'readings');
        const title = el('div', 'head');
        title.append(el('h2', null, '监控指标'), note('Prometheus · ' + time(data.start) + ' – ' +
            time(data.end) + ' · 每 ' + data.step + ' 秒'));
        section.append(title);
        const row = el('div', 'metrics');
        for (const [key, label] of Object.entries(titles)) {
            const m = data.metrics[key];
            const tile = el('div', 'metric');
            const hasError = failures.has(m?.status) || (key === 'up' && m?.latest === 0);
            tile.append(el('span', 'hint', label), el('strong', hasError ? 'danger' : null, value(key, m)));
            const change = m?.recent_change;
            if (m?.status === 'available' && Number.isFinite(change?.change_percent)) {
                const n = change.change_percent;
                tile.append(note('近 3 点中位数较前 ' + change.baseline_points + ' 点 ' +
                    (n > 0 ? '+' : '') + fmt(n) + '%'));
            }
            if (m?.partial_slots || m?.missing_slots) {
                tile.append(note('缺样 ' + (m.missing_slots || 0) + ' 点 · 部分目标缺样 ' + (m.partial_slots || 0) + ' 点'));
            }
            if (m?.points?.some(Number.isFinite)) {
                const chart = spark(m.points);
                const details = el('details', 'samples');
                const n = m.current_series;
                details.append(el('summary', null, (n < m.series ? n + '/' + m.series + ' 条序列 · ' : '') + '采样明细'));
                const series = el('div', 'sample-list');
                m.points.forEach((v, i) => {
                    const at = time(data.start + i * data.step);
                    const raw = v == null ? '缺样' : String(v);
                    series.append(el('div', null, at + '  ' + raw));
                });
                details.append(series);
                tile.append(chart, details);
            }
            row.append(tile);
        }
        section.append(row);
        if (Object.values(data.metrics).some(m => m?.is_demo)) {
            section.append(note('本窗口含演练数据，仅用于功能体验，不能据此确认生产故障。'));
        }
        if (Object.values(data.metrics).some(m => failures.has(m.status))) {
            section.append(note('部分监控查询未完成，请检查 Prometheus 连通性、指标表达式与返回规模。'));
        }
        section.append(note('抓取可达显示当前成功数 / 有样本的目标数。多序列延迟与错误率取最大值，其余用量求和。曲线缺口表示缺样，明细为聚合原值。'));
        return section;
    }

    function resources(data, controller) {
        const row = el('div', 'split');
        const alerts = el('section', 'card');
        alerts.append(el('h2', null, '未恢复告警 · ' + data.active));
        if (!data.active) alerts.append(note('未收到仍在触发的告警记录。'));
        if (data.active > data.alerts.length) alerts.append(note('仅展示最近 ' + data.alerts.length + ' 条'));
        for (const alert of data.alerts) {
            const b = button('', () => controller.navigate('job/' + alert.diagnosis_id), 'alert');
            const when = new Date(alert.created_at).toLocaleString('zh-CN', {hour12: false});
            b.append(el('strong', null, alert.alert_name || alert.diagnosis_id),
                el('span', 'hint', [alert.severity, alert.instance, when].filter(Boolean).join(' · ')));
            alerts.append(b);
        }
        const rules = el('div', 'mapping');
        rules.append(note('监控作业 ' + data.job + ' · 日志主题' + (data.logs_configured ? '已映射' : '未配置')),
            note('登记的告警规则 ' + (data.rules.join('、') || '暂无')));
        alerts.append(rules);
        const book = el('section', 'card');
        book.append(el('h2', null, '应急手册'));
        const steps = el('ol');
        for (const line of data.runbook) steps.append(el('li', null, line));
        book.append(data.runbook.length ? steps : note('请服务负责人在目录中补充处置步骤。'));
        row.append(alerts, book);
        return row;
    }

    function mount(root, controller, param) {
        let live = true, ticket = 0;
        const {app} = controller;
        const panel = el('div', 'panel');
        const head = el('div', 'toolbar');
        const select = el('select'), period = el('select');
        select.setAttribute('aria-label', '选择服务');
        period.setAttribute('aria-label', '监控时间窗');
        for (const [minutes, text] of [[15, '近 15 分钟'], [60, '近 1 小时'], [360, '近 6 小时']]) {
            period.add(new Option(text, minutes));
        }
        period.value = windows.get(controller) || '15';
        const go = id => controller.navigate('services/' + encodeURIComponent(id));
        select.onchange = () => go(select.value);
        period.onchange = () => { windows.set(controller, period.value); load(); };
        const refresh = button('刷新数据', () => load());
        const count = el('span', 'hint');
        const graphBox = el('div'), body = el('div', 'body');
        body.setAttribute('aria-live', 'polite');
        head.append(select, count, period, refresh);
        panel.append(head, graphBox, body);
        root.replaceChildren(panel);

        async function read(path) {
            const response = await app.authFetch('/api/observability/services' + path, {
                headers: app.getRequestHeaders(), credentials: 'same-origin', cache: 'no-store'
            });
            app.ensureAuthenticated(response);
            if (!response.ok) throw new Error(String(response.status));
            return response.json();
        }
        async function load() {
            const t = ++ticket;
            const current = () => live && t === ticket && app.isIdentityCurrent();
            refresh.disabled = true;
            select.disabled = true;
            count.textContent = '';
            graphBox.replaceChildren();
            body.replaceChildren(note('正在读取服务目录…'));
            try {
                const {services} = await read('');
                if (!current()) return;
                select.replaceChildren();
                for (const s of services) {
                    select.add(new Option(s.display_name + (s.active ? ' · ' + s.active + ' 条告警' : ''), s.name));
                }
                if (!services.length) {
                    body.replaceChildren(note('当前没有可见的服务，请核对目录登记和团队权限。'));
                    return;
                }
                count.textContent = services.length + ' 个可见服务';
                select.disabled = false;
                const chosen = param ? services.find(s => s.name === param) : services.find(s => s.active) || services[0];
                if (!chosen) {
                    select.selectedIndex = -1;
                    body.replaceChildren(note('该服务不存在或不可见，请重新选择服务。'));
                    return;
                }
                select.value = chosen.name;
                graphBox.append(graph(services, chosen, go, controller));
                body.replaceChildren(note('正在读取 Prometheus 采样…'));
                const detail = await read('/' + encodeURIComponent(chosen.name) + '?minutes=' + period.value);
                if (current()) body.replaceChildren(measurements(detail), resources(detail, controller));
            } catch (error) {
                if (current()) body.replaceChildren(note(error.message === '429' ? '查询频繁，请稍后重试。' :
                    '无法加载服务数据，请核对目录、权限和连接后刷新。'));
            } finally {
                if (current()) refresh.disabled = false;
            }
        }
        load();
        return () => { live = false; panel.remove(); };
    }

    if (typeof window !== 'undefined') window.OnCallObservability = {mount};
    if (typeof module !== 'undefined') module.exports = {upstream, value};
})();
