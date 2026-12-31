/* Read-only public replay results. A selected comparison file never leaves this tab. */
const OnCallPublicSignals = (() => {
    'use strict';
    const format = n => n.toLocaleString('zh-CN');
    const maxBytes = 512 * 1024;
    const count = n => Number.isSafeInteger(n) && n >= 0;
    const hex = s => typeof s === 'string' && /^[a-f0-9]{64}$/.test(s);
    const fields = (data, keys) => keys.every(k => count(data?.[k]));
    const calendarDate = value => typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value) &&
        Number.isFinite(Date.parse(value)) && new Date(value).toISOString().slice(0,10) === value;
    const sources = {
        metrics: ['NAB · AWS CloudWatch', 'https://github.com/numenta/NAB/tree/master/data/realAWSCloudwatch'],
        logs: ['Loghub · Blue Gene/L', 'https://github.com/logpai/loghub/tree/master/BGL'],
        events: ['Google Cloud · 服务历史', 'https://status.cloud.google.com/'],
        http: ['Zenodo · 原始数据', 'https://zenodo.org/records/18895701']
    };
    function check(report) {
        const m = report?.metrics, l = report?.logs, e = report?.events;
        if (report?.schema !== 'public-signals-v1' || report?.scope !== 'public' ||
            report?.production_eligible !== false || !hex(report?.digest) ||
            !['manifest_sha256','incident_sha256','projection_sha256'].every(k => hex(report?.source?.[k])) ||
            !['nab_revision','loghub_revision'].every(k => typeof report.source[k] === 'string' &&
                /^[a-f0-9]{40}$/.test(report.source[k])) ||
            ![m,l,e].every(d => typeof d?.passed === 'boolean') ||
            report.passed !== [m,l,e].every(d => d.passed)) return false;
        const stats = ['rows','windows','eligible_windows','eligible_points','outside_points','single_hits',
            'median_hits','single_outside','median_outside','duplicate_rows','conflicting_instants','irregular_intervals'];
        const series = s => fields(s, stats) && s.single_hits <= s.eligible_windows &&
            s.median_hits <= s.eligible_windows && s.eligible_windows <= s.windows &&
            s.single_outside <= s.outside_points && s.median_outside <= s.outside_points &&
            s.outside_points <= s.eligible_points && s.eligible_points <= s.rows &&
            s.conflicting_instants <= s.duplicate_rows && s.duplicate_rows < s.rows && s.irregular_intervals < s.rows;
        const cpuStats = ['cpu_windows','cpu_gaps','cpu_points','cpu_series'];
        if (!series(m) || !fields(m,[...cpuStats,'threshold_percent']) ||
            !Array.isArray(m.series) || m.series_count !== m.series.length || !m.series_count || m.series_count > 100 ||
            !m.series.every(s => series(s) && typeof s.name === 'string' && /^[A-Za-z0-9_-]{1,100}$/.test(s.name) &&
                (s.name.includes('_cpu_utilization_') ? fields(s,cpuStats) && s.cpu_points===s.rows && s.cpu_series===1 :
                cpuStats.every(k => !(k in s)))) ||
            new Set(m.series.map(s=>s.name)).size !== m.series.length ||
            ![...stats,...cpuStats].every(k => m.series.reduce((a,s)=>a+(s[k]??0),0) === m[k])) return false;
        if (!fields(l,['rows','labeled_alerts','matched_alerts','severity_matches','non_alert_matches',
            'missed_alerts','pattern_count','largest_pattern','excluded_count']) ||
            l.matched_alerts+l.missed_alerts !== l.labeled_alerts ||
            l.matched_alerts+l.non_alert_matches !== l.severity_matches ||
            l.severity_matches+l.excluded_count !== l.rows || l.labeled_alerts > l.rows ||
            l.pattern_count > l.severity_matches || l.largest_pattern > l.severity_matches ||
            !l.level_counts || typeof l.level_counts !== 'object' || Array.isArray(l.level_counts) ||
            !Object.entries(l.level_counts).every(([k,v])=>['ERROR','FATAL','CRITICAL'].includes(k) && count(v)) ||
            Object.values(l.level_counts).reduce((sum,v)=>sum+v,0) !== l.severity_matches) return false;
        const checks=['deduplicated','isolated_periods','late_reuses','resolved','outbox','correct_queue'];
        return fields(e,['cycles','distinct_products','incident_count','active_excluded',...checks]) &&
            e.distinct_products > 0 && e.distinct_products <= e.cycles && e.cycles <= 5000 &&
            checks.every(k=>e[k]<=e.cycles) && typeof e.one_delivery_each === 'boolean' &&
            Array.isArray(e.days) && e.days.length === e.incident_count && e.incident_count > 0 &&
            e.incident_count <= 2000 && e.days.every((d,i) => calendarDate(d?.date) &&
                (!i || d.date >= e.days[i-1].date) && ['low','medium','high'].includes(d?.severity) &&
                count(d?.products) && d.products > 0 && d.products <= e.distinct_products) &&
            e.first_date === e.days[0].date && e.last_date === e.days.at(-1).date &&
            e.days.reduce((n,d)=>n+d.products,0) === e.cycles &&
            (!e.passed || (e.one_delivery_each && checks.every(k=>e[k]===e.cycles)));
    }
    function sorted(value, depth=0) {
        if (depth > 8) throw new Error('报告嵌套层级异常。');
        if (Array.isArray(value)) return value.map(v => sorted(v,depth+1));
        if (value !== null && typeof value === 'object') {
            return Object.fromEntries(Object.keys(value).sort().map(k=>[k, sorted(value[k],depth+1)]));
        }
        return value;
    }
    async function verify(report, {bundled=false}={}) {
        if (!check(report)) throw new Error('内容不符合公开回放报告格式。');
        return verifyDigest(report,{bundled});
    }
    const codeBands = ['1xx','2xx','3xx','4xx','5xx'];
    function checkHttp(data) {
        const source = data?.source;
        if (data?.schema !== 'public-http-v1' || data.scope !== 'public' ||
            data.passed !== true || data.production_eligible !== false || !hex(data.digest) ||
            source?.doi !== '10.5281/zenodo.18895701' || source.author !== 'Grzegorz Chodak' ||
            source.license !== 'CC BY 4.0' || !hex(source.sha256) || !hex(data.minutes_sha256) ||
            !fields(data,['minimum_minute','peak_minute']) || data.minimum_minute > data.peak_minute ||
            data.start !== '2025-12-07T00:00:03+01:00' || data.end_inclusive !== '2025-12-08T00:00:02+01:00' ||
            data.minute_count !== 1440 || !Array.isArray(data.hours) || data.hours.length !== 24) return false;
        const keys = ['total','closed_444','closed_499'];
        const valid = block => fields(block,keys) && fields(block.classes,codeBands) &&
            block.total > 0 && block.total <= 10000000 &&
            codeBands.reduce((n,band)=>n+block.classes[band],0) === block.total &&
            block.closed_444+block.closed_499 <= block.classes['4xx'];
        return valid(data.day) && data.hours.every(h=>valid(h) &&
                h.total >= data.minimum_minute*60 && h.total <= data.peak_minute*60) &&
            keys.every(key => data.hours.reduce((n,h)=>n+h[key],0) === data.day[key]) &&
            codeBands.every(key => data.hours.reduce((n,h)=>n+h.classes[key],0) === data.day.classes[key]);
    }
    async function verifyHttp(data, {bundled=false}={}) {
        if (!checkHttp(data)) throw new Error('请求量与状态码统计不一致。');
        return verifyDigest(data,{bundled});
    }
    function compareHttp(a,b) {
        if (!checkHttp(a) || !checkHttp(b)) throw new Error('请选择 HTTP 回放报告。');
        if (a.minutes_sha256 !== b.minutes_sha256 || a.source.sha256 !== b.source.sha256) {
            return '原始数据或分钟统计的版本不同，无法直接比较。';
        }
        return a.digest===b.digest ? 'HTTP 回放结果完全一致，24 个时段的统计均相符。' :
            'HTTP 统计存在差异，请核对每小时的请求量和状态码。';
    }
    function httpRatio(sample, includeClosed) {
        const bad = sample.classes['5xx'] + (includeClosed ? sample.closed_444+sample.closed_499 : 0);
        return (sample.total-bad)*100/sample.total;
    }
    function checkDelivery(d, signals) {
        const e = signals?.events;
        if (!check(signals) || d?.schema !== 'public-delivery-v1' ||
            d.scope !== 'public' || d.production_eligible !== false ||
            d.workflow !== 'offline-fixture' || !hex(d.digest) ||
            d.projection_sha256 !== signals.source.projection_sha256 ||
            !fields(d,['cycles','notifications','broker_deliveries','recovery_first','reports',
                'completed','duplicate_ignored','published','remaining','reclaimed','model_calls']) ||
            !fields(d.routes,['critical','default'])) return false;
        const critical = e.days.reduce((n,x)=>n+(x.severity==='high' ? x.products : 0),0);
        const early = e.days.reduce((n,x,i)=>n+(i%2===0 ? x.products : 0),0);
        return d.cycles === e.cycles && d.notifications === d.cycles*5 &&
            d.recovery_first === early && d.routes.critical === critical &&
            d.routes.critical+d.routes.default === d.cycles &&
            d.broker_deliveries === d.cycles+1 && d.duplicate_ignored === 1 &&
            d.completed === d.cycles && d.published === d.cycles && d.reports === d.cycles &&
            d.reclaimed > 0 && d.reclaimed <= d.cycles && !d.remaining && !d.model_calls;
    }
    async function verifyDelivery(d, signals) {
        if (!checkDelivery(d,signals)) throw new Error('队列演练记录与事件快照不匹配。');
        return verifyDigest(d,{bundled:true});
    }
    async function verifyDigest(report,{bundled}) {
        if (!globalThis.crypto?.subtle && !bundled) {
            throw new Error('此浏览器环境无法校验报告摘要，请通过 HTTPS 或本机地址打开。');
        }
        if (globalThis.crypto?.subtle) {
            const {digest, ...payload} = report;
            const data = new TextEncoder().encode(JSON.stringify(sorted(payload)));
            const hash = await crypto.subtle.digest('SHA-256', data);
            const actual = [...new Uint8Array(hash)].map(n => n.toString(16).padStart(2,'0')).join('');
            if (actual !== digest) throw new Error('报告摘要与内容不一致，请重新生成报告。');
        }
        return report;
    }
    function compare(a,b) {
        if (!check(a) || !check(b)) throw new Error('请选择公开数据回放报告。');
        if (JSON.stringify(sorted(a.source)) !== JSON.stringify(sorted(b.source))) {
            return '两次使用的数据版本不同。请使用相同的快照复验。';
        }
        if (JSON.stringify(sorted(a)) === JSON.stringify(sorted(b))) return a.passed
            ? '两次报告完全一致，数据版本与检查结果均相同。' : '两次报告一致，但均有未通过的检查。';
        if (!b.passed) return '复验存在未通过的检查，请核对指标、日志和告警生命周期。';
        if (a.metrics.threshold_percent !== b.metrics.threshold_percent) return '两次变化阈值不同，暂不比较提示数量。';
        return '数据版本一致，结果有变化。三点中位数覆盖窗口 ' + a.metrics.median_hits + ' → ' +
            b.metrics.median_hits + '，窗口外提示点 ' + format(a.metrics.median_outside) + ' → ' +
            format(b.metrics.median_outside) + '，日志分组 ' + a.logs.pattern_count + ' → ' +
            b.logs.pattern_count + '，完成恢复 ' + a.events.resolved + ' → ' + b.events.resolved + '。';
    }

    function node(tag, cls, ...content) {
        const el = document.createElement(tag);
        if (cls) el.className = cls;
        el.append(...content);
        return el;
    }
    const note = s => node('p','op-note',s);
    const row = (...items) => node('div','op-row',...items);
    const stack = (...items) => node('div','bf-stack',...items);
    const text = n => node('strong','',String(n));
    const title = s => node('h2','',s);
    function button(label, fn, cls='oc-secondary') {
        const b = node('button',cls,label);
        b.type='button';
        b.onclick=fn;
        return b;
    }
    function source(key) {
        const [label,url] = sources[key];
        const a = node('a','op-link',label+' ↗');
        a.href=url; a.target='_blank'; a.rel='noopener noreferrer';
        return a;
    }
    function bar(label, value, maximum) {
        const n = node('meter','sg-meter');
        n.setAttribute('aria-label',label);
        n.max = maximum || 1;
        n.value = value;
        return node('div','sg-bar',node('span','',label),n,
            text(maximum ? format(value)+' / '+format(maximum) : '无样本'));
    }
    function pair(s,n) {
        return node('div','sg-pair',node('span','',s),text(format(n)));
    }
    function group(titleText,...rows) {
        return node('section','sg-group',node('h3','',titleText),...rows);
    }
    const columns = (...sections) => node('div','sg-columns',...sections);
    function showMetrics(m) {
        const picker = node('select');
        picker.setAttribute('aria-label','选择监控序列');
        picker.add(new Option('全部 '+m.series_count+' 条监控序列',''));
        m.series.forEach((s,i)=>picker.add(new Option(s.name,String(i))));
        const content = node('div','bf-stack');
        content.setAttribute('aria-live','polite');
        function update() {
            const s = picker.value === '' ? m : m.series[Number(picker.value)];
            const ratio = n => s.outside_points ? (100*n/s.outside_points).toFixed(1)+'%' : '无样本';
            content.replaceChildren(
                columns(
                    group('覆盖的标注窗口',bar('单点',s.single_hits,s.windows),bar('三点中位数',s.median_hits,s.windows),
                        note('其中 '+s.eligible_windows+' 个窗口有可计算的连续样本。')),
                    group('窗口外达到阈值的采样点',bar('单点',s.single_outside,s.outside_points),
                        bar('三点中位数',s.median_outside,s.outside_points),
                        note('占窗口外可比较点的 '+ratio(s.single_outside)+' 和 '+ratio(s.median_outside)+'。'))
                ),
                node('div','sg-quality', pair('采样点',s.rows),pair('重复行',s.duplicate_rows),
                    pair('数值冲突时刻',s.conflicting_instants), pair('不规则间隔',s.irregular_intervals))
            );
        }
        picker.onchange=update;
        update();
        return stack(row(node('div','op-tools',picker),source('metrics')), content,
            note('用此前 24 个点的中位数作基线，比较最新一点与最近三点中位数。变化达到 '+m.threshold_percent+
                '% 时记一次提示。缺采或基线为零时不计算。提示仅供排查，窗口外提示点不等于误报事件。'),
            note('CPU 读取验证覆盖 '+format(m.cpu_points)+' 个真实点和 '+format(m.cpu_windows)+
                ' 个查询窗口，包含 '+m.cpu_gaps+' 个缺采时刻。'));
    }
    function showHttp(report) {
        if (!report) return stack(title('HTTP 请求'),note('未能读取或核对电商统计，其他回放仍可使用。请刷新后重试。'));
        const picker=node('select');
        picker.setAttribute('aria-label','查看 HTTP 请求时段');
        const hh = i => String(i).padStart(2,'0');
        const stamp = i => hh(i)+':00:03';
        const period = i => stamp(i)+' – '+(i===23?'次日 ':'')+hh((i+1)%24)+':00:02';
        picker.add(new Option('全天 · 24 小时',''));
        report.hours.forEach((_,i)=>picker.add(new Option(period(i),String(i))));
        const peak=Math.max(...report.hours.map(h=>h.total));
        const peakHour=report.hours.findIndex(h=>h.total===peak);
        const jump=button('定位流量高峰',()=>{
            picker.value=picker.value==='' ? String(peakHour) : '';
            update();
        });
        const bars=node('div','sg-hour-bars');
        bars.setAttribute('role','img');
        bars.setAttribute('aria-label','每小时请求量。峰值时段从 '+stamp(peakHour)+' 开始，共 '+format(peak)+' 次。可用时段选择器查看每小时的明细。');
        report.hours.forEach((h,i)=>{
            const client=node('span','sg-hour-client');
            const column=node('span','sg-hour',client);
            column.style.height=100*h.total/peak+'%';
            client.style.height=100*h.classes['4xx']/h.total+'%';
            column.title=period(i)+' · '+format(h.total)+' 次，其中 4xx '+format(h.classes['4xx'])+' 次';
            bars.append(column);
        });
        const axis=node('div','sg-hour-axis',...['00','06','12','18','24'].map(h=>node('span','',h)));
        const legend=node('div','sg-hours-key',node('span','','其他状态'),node('span','','4xx'));
        const summary=node('div','sg-hour-summary');
        const stats=node('div','sg-columns');
        const detail=node('div','sg-http-numbers',summary,stats);
        detail.setAttribute('aria-live','polite');
        detail.setAttribute('aria-atomic','true');
        const toggle=node('input');
        toggle.type='checkbox';
        const trial=node('strong','sg-percent');
        trial.setAttribute('aria-live','polite');
        const trialHint=note('');
        const percent=n=>n.toLocaleString('zh-CN',{maximumFractionDigits:2})+'%';
        const current=()=>picker.value===''?report.day:report.hours[Number(picker.value)];
        function measure(){
            const h=current();
            trial.textContent=percent(httpRatio(h,toggle.checked));
            trialHint.textContent=toggle.checked?
                '假设除了 5xx，也将 444 和 499 计为失败。仅在本页试算，不改动服务目标。':
                '默认只把 5xx 计为失败。这一比例无法说明每次请求都收到了成功响应。';
        }
        function update() {
            const all=picker.value==='', h=current(), codes=h.classes;
            [...bars.children].forEach((bar,i)=>{
                bar.classList.toggle('sg-hour-active',!all && Number(picker.value)===i);
            });
            jump.textContent=all?'定位流量高峰':'返回全天';
            summary.replaceChildren(text((all?'全天':'该时段')+'共 '+format(h.total)+' 次请求'),
                note('2xx 占 '+percent(codes['2xx']*100/h.total)+' · 4xx 占 '+percent(codes['4xx']*100/h.total)));
            stats.replaceChildren(group('响应状态',pair('2xx 成功',codes['2xx']),pair('3xx 重定向',codes['3xx']),
                    pair('4xx 记录',codes['4xx']),pair('5xx 服务端错误',codes['5xx'])),
                group('4xx 明细',pair('444',h.closed_444),pair('499',h.closed_499),
                    pair('其余 4xx',codes['4xx']-h.closed_444-h.closed_499),
                    note('444 和 499 的含义取决于网关配置，不能只凭状态码判定故障原因。')));
            measure();
        }
        picker.onchange=update;
        toggle.onchange=measure;
        update();
        const license=node('a','op-link','CC BY 4.0 ↗');
        license.href='https://creativecommons.org/licenses/by/4.0/';
        license.target='_blank'; license.rel='noopener noreferrer';
        return stack(row(title('电商请求与 HTTP 可用性'),source('http')),
            row(node('div','op-tools',picker,jump),node('div','sg-plot-caption',note('每小时请求量 · 峰值 '+format(peak)+' 次'),legend)),
            node('div','sg-day-plot',bars,axis),
            note('2025 年 12 月 7 日 · UTC+1 · 从 00:00:03 开始的连续 24 小时。每分钟 '+format(report.minimum_minute)+' 至 '+format(report.peak_minute)+' 次请求。'),
            detail,
            node('div','sg-trial',row(node('label','sg-trial-toggle',toggle,'将 444、499 也算作失败'),node('div','sg-trial-value',note('试算可用率'),trial)),trialHint),
            row(note('© 2026 Grzegorz Chodak · 仅保留按分钟和状态码汇总的计数。'),license));
    }
    function showLogs(l) {
        return stack(row(title('日志级别与告警标签'),source('logs')),
            columns(group('按日志级别筛选',pair('错误级别匹配',l.severity_matches),
                pair('原始标签为告警',l.matched_alerts),pair('原始标签为非告警',l.non_alert_matches)),
                group('同类消息归并',pair('消息分组',l.pattern_count),pair('最大分组条数',l.largest_pattern),
                    pair('未匹配的告警',l.missed_alerts))),
            note('先按服务和 ERROR、FATAL、CRITICAL 筛选，再用原始标签复核。重复消息仍保留证据，组数不能用作事故数。'),
            note('数据仅用于研究和功能验证。报告不包含日志正文。'));
    }
    function deliveryDetails(signals, save) {
        const content = stack();
        const view = node('details','sg-details',
            node('summary','','查看队列中断与乱序恢复演练'),content);
        let ready = false, loading = false;
        view.ontoggle = async () => {
            if (!view.open || ready || loading) return;
            loading = true;
            const status=note('正在读取隔离演练记录…');
            status.setAttribute('role','status');
            content.replaceChildren(status);
            try {
                const d = await verifyDelivery(await readReport('/static/public-delivery-v1.json'),signals);
                content.replaceChildren(
                    note('以下为同一批云事件在隔离的 PostgreSQL、RabbitMQ 和 Celery 中的实测记录。演练用固定报告代替模型，未调用生产服务。'),
                    columns(group('通知顺序',pair('模拟通知',d.notifications),
                        pair('恢复先到的周期',d.recovery_first),pair('严重队列任务',d.routes.critical),
                        pair('默认队列任务',d.routes.default)),
                        group('中断后恢复',pair('Worker 收到投递',d.broker_deliveries),
                            pair('跳过重复执行',d.duplicate_ignored),pair('完成并保存报告',d.reports),
                            pair('队列剩余消息',d.remaining))),
                    note('模拟消息已确认、发布状态尚未写回时进程中断。让锁提前过期后，两名发布者重新领取了 '+
                        format(d.reclaimed)+' 条记录。每个告警周期只执行一次。'),
                    row(note('独立演练 · 不计入上方离线报告'),
                        button('导出演练记录',()=>save(d,'public-delivery-'+d.digest.slice(0,12)+'.json'))));
                ready = true;
            } catch {
                status.textContent='演练记录缺失或与当前快照不匹配。可收起后重试，离线回放结果不受影响。';
            } finally { loading = false; }
        };
        return view;
    }
    async function readReport(path) {
        const ctrl = new AbortController();
        const timeout = setTimeout(()=>ctrl.abort(),10000);
        try {
            const response = await fetch(path,{cache:'no-store',credentials:'omit',redirect:'error',signal:ctrl.signal});
            if (!response.ok) throw new Error('暂时无法读取回放报告。');
            const data = await response.text();
            if (data.length > maxBytes || new TextEncoder().encode(data).length > maxBytes) {
                throw new Error('回放报告超出大小限制。');
            }
            return JSON.parse(data);
        } finally { clearTimeout(timeout); }
    }
    function showEvents(signals, save) {
        const e=signals.events;
        const list = node('details','sg-details',node('summary','','查看 '+e.incident_count+' 起事件的时间与影响范围'));
        for (const d of e.days) list.append(row(node('time','',d.date),
            note(({high:'高',medium:'中',low:'低'})[d.severity]+'等级 · '+d.products+' 个受影响产品')));
        return stack(row(title('告警生命周期'),source('events')),
            columns(group('触发与投递',pair('受影响产品种类',e.distinct_products),
                pair('重投复用原任务',e.deduplicated),pair('待投递记录',e.outbox)),
                group('恢复与隔离',pair('独立告警周期',e.isolated_periods),pair('正确恢复',e.resolved),
                    pair('迟到通知复用原任务',e.late_reuses))),
            note('每起事件按受影响产品拆分，模拟重投、恢复、重复恢复和迟到通知。记录只存入隔离仓库，不向线上队列发布。'),
            list,deliveryDetails(signals,save));
    }
    async function render(save, initial='metrics') {
        const [d,http] = await Promise.all([
            readReport('/static/public-signals-v1.json').then(value=>verify(value,{bundled:true})),
            readReport('/static/public-http-v1.json').then(value=>verifyHttp(value,{bundled:true})).catch(()=>null)
        ]);
        const {metrics:m,logs:l,events:e} = d;
        const file = node('input');
        file.type='file'; file.accept='.json,application/json'; file.hidden=true;
        const status=node('div','op-note');
        status.setAttribute('role','status');
        const compareButton = button('比对本地报告',()=>file.click());
        if (!globalThis.crypto?.subtle) {
            compareButton.disabled=true;
            status.textContent='当前环境未校验摘要。请通过 HTTPS 或本机地址打开后比对报告。';
        }
        file.onchange=async()=>{
            const f=file.files?.[0];
            if (!f) return;
            file.value='';
            if (!f.size || f.size>maxBytes) {
                status.textContent='请选择不超过 512 KiB 的 JSON 报告。'; return;
            }
            try {
                const local=JSON.parse(await f.text());
                status.textContent=local?.schema==='public-http-v1' ?
                    compareHttp(http,await verifyHttp(local)) : compare(d,await verify(local));
            } catch {
                status.textContent='报告格式或摘要不匹配，请选择由公开回放命令生成的 JSON 文件。';
            }
        };
        const download=button('导出报告',()=>{});
        const heading = row(node('div','op-buttons',title('公开数据回放'),node('span','rr-tag '+(d.passed && http?'good':'warn'),
                d.passed && http?'功能检查通过':'待核查')),
            node('div','op-buttons',compareButton,download,file));
        const body = node('div','sg-body');
        const tabs = node('div','rr-tabs');
        tabs.setAttribute('role','group');
        tabs.setAttribute('aria-label','回放数据类别');
        const pages = [['监控时序',()=>showMetrics(m),'metrics'],['系统日志',()=>showLogs(l),'logs'],
            ['云服务事件',()=>showEvents(d,save),'events'],['HTTP 请求',()=>showHttp(http),'http']];
        function select(index, updateLink=false) {
            [...tabs.children].forEach((b,i)=>b.setAttribute('aria-pressed',String(i===index)));
            const key=pages[index][2], separate=key==='http';
            if (updateLink) {
                if (globalThis.crypto?.subtle) status.textContent='';
                history.replaceState(history.state,'','#field/signals'+(index?'/'+key:''));
            }
            const report=separate?http:d;
            download.disabled=!report;
            download.textContent=separate?'导出 HTTP 报告':'导出报告';
            download.onclick=report?()=>save(report,(separate?'public-http-':'public-signals-')+report.digest.slice(0,12)+'.json'):null;
            body.replaceChildren(pages[index][1]());
        }
        pages.forEach(([name],i)=>tabs.append(button(name,()=>select(i,true),'rr-tab')));
        select(Math.max(0,pages.findIndex(page=>page[2]===initial)));
        const details = node('details','sg-details',node('summary','','数据版本与复验方法'),
            note('下载仅在首次运行时需要网络。比较报告在本机完成，不上传文件。'),
            node('pre','bf-code','python -m app.evaluation.public_signals fetch --frozen-history\npython -m app.evaluation.public_signals run --frozen-history --verify static/public-signals-v1.json'),
            note('报告摘要 · SHA-256'),node('code','bf-code',d.digest));
        if (http) details.append(note('HTTP 请求使用随项目提供的分钟统计，可完全离线复验。加 --check-source 可从 Zenodo 重新核对原始数据。'),
            node('pre','bf-code','python -m app.evaluation.public_http --verify static/public-http-v1.json'),
            note('HTTP 报告摘要 · SHA-256'),node('code','bf-code',http.digest));
        const stat=(label,value)=>stack(note(label),text(format(value)));
        return node('div','op-stack sg-public',heading,status,
            node('div','rr-stats bf-stats',stat('监控采样点',m.rows),stat('系统日志',l.rows),
                stat('公开事件',e.incident_count),http?stat('HTTP 请求',http.day.total):stat('回放周期',e.cycles)),
            node('section','op-card bf-card',tabs,body),details);
    }
    return {render,check,verify,compare,checkDelivery,verifyDelivery,checkHttp,verifyHttp,compareHttp,httpRatio};
})();
if (typeof window !== 'undefined') window.OnCallPublicSignals = OnCallPublicSignals;
if (typeof module !== 'undefined') module.exports = OnCallPublicSignals;
