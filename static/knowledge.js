/* Shared document management. File names and previews are always plain text. */
(function (scope) {
    'use strict';

    const states = {
        indexed: ['已核对', '当前上传版本与数据库的索引提交记录一致。'],
        legacy: ['待核对', '已登记索引版本，缺少此文件的版本凭据。请由管理员核对。'],
        pending: ['待协调', '当前文件与数据库记录尚未匹配。请先刷新，再检查是否需要重建索引。'],
        unknown: ['状态未知', '数据库暂不可用，当前无法核对索引。'],
        template: ['示例手册', '仅供阅读。请核对适用环境，再决定是否加入共享知识库。']
    };
    const idPattern = /^[0-9a-f]{64}$/;

    function size(bytes) {
        if (bytes < 1024) return bytes + ' B';
        if (bytes < 1048576) return (bytes / 1024).toFixed(1) + ' KB';
        return (bytes / 1048576).toFixed(1) + ' MB';
    }

    function mutation(item) {
        if (item.template) return item.can_upload && item.status === 'template' ? 'publish' : null;
        return item.can_rebuild && item.status !== 'unknown' ? 'rebuild' : null;
    }

    function node(tag, text, cls) {
        const el = document.createElement(tag);
        if (cls) el.className = cls;
        if (text !== undefined) el.textContent = text;
        return el;
    }

    function button(label, action, cls = 'kb-action') {
        const el = node('button', label, cls);
        el.type = 'button';
        el.onclick = action;
        return el;
    }

    function select(label, values) {
        const field = node('select');
        field.setAttribute('aria-label', label);
        for (const [key, title] of Object.entries(values)) field.add(new Option(title, key));
        return field;
    }

    function mount(root, controller, param = '') {
        const app = controller.app;
        const view = node('div', undefined, 'kb-center');
        const header = node('div', undefined, 'kb-head');
        const summary = node('div', undefined, 'kb-subtitle');
        const refresh = button('刷新', () => load(selected));
        const file = node('input');
        file.type = 'file';
        file.hidden = true;
        file.accept = '.md,.txt,.docx,.pdf';
        const upload = button('上传文档', () => file.click(), 'kb-action kb-main');
        upload.hidden = true;
        header.append(summary, refresh, upload, file);
        const notify = node('div', '', 'kb-notice');
        notify.setAttribute('role', 'status');
        const health = node('div', '', 'kb-health');
        const body = node('div', undefined, 'kb-columns');
        const catalog = node('section', undefined, 'kb-card');
        const form = node('form', undefined, 'kb-filter');
        const query = node('input');
        query.type = 'search';
        query.placeholder = '搜索文档名或示例标题';
        query.setAttribute('aria-label', '搜索知识文档');
        query.maxLength = 128;
        query.value = idPattern.test(param) ? '' : (param || '').slice(0, 128);
        const kind = select('文档格式', {all: '全部格式', md: 'Markdown', txt: 'TXT', pdf: 'PDF', docx: 'DOCX'});
        const state = select('索引状态', {
            all: '全部状态', ...Object.fromEntries(Object.entries(states).map(([k, v]) => [k, v[0]]))
        });
        const list = node('div', undefined, 'kb-list');
        const reader = node('section', undefined, 'kb-card kb-reader');
        reader.setAttribute('aria-label', '文档详情');
        const pager = node('footer');
        const limit = 10;
        let offset = 0, generation = 0, detailGeneration = 0, selected = '', disposed = false;
        let timeout, busy = false, maxUpload = 0;
        const current = () => !disposed && app.isIdentityCurrent();
        form.append(query, kind, state);
        catalog.append(form, list, pager);
        body.append(catalog, reader);
        const privacy = node('p', '组织共享空间 · 请勿上传口令、密钥、个人信息或未经授权的原始日志。', 'kb-privacy');
        view.append(header, notify, health, body, privacy);
        root.replaceChildren(view);

        async function request(path, data) {
            const multipart = data instanceof FormData;
            const response = await app.authFetch('/api/' + path, {
                credentials: 'same-origin', cache: 'no-store', method: data ? 'POST' : 'GET',
                headers: app.getRequestHeaders(data && !multipart ? {'Content-Type': 'application/json'} : {}),
                body: multipart ? data : JSON.stringify(data)
            });
            app.ensureAuthenticated(response);
            const payload = await response.json().catch(() => null);
            if (!payload || !response.ok) {
                const messages = {
                    403: '没有访问权限。受团队隔离限制的账号不可使用组织共享知识库。',
                    404: '找不到这份文档，请刷新后重试。',
                    409: '当前版本已变化或原件异常，请刷新核对。',
                    413: '文档或解压后内容超过上限。',
                    422: '请检查文件格式、大小和版本。',
                    429: '请求频繁，请稍后重试。'
                };
                const detail = payload?.detail;
                const message = typeof detail === 'string' ? detail : detail?.message;
                const error = new Error(response.status === 403 ? messages[403] :
                    (message || messages[response.status] || '知识服务暂不可用，请稍后再试。'));
                error.status = response.status;
                error.detail = detail;
                throw error;
            }
            return payload;
        }

        function errorText(error) {
            return error.status ? error.message : '无法连接知识服务，请刷新后核对结果。';
        }

        function renderItem(item) {
            const badge = node('span', states[item.status][0], 'kb-badge kb-' + item.status);
            const row = button('', () => {
                if (!busy) open(item.id, true);
            }, 'kb-row');
            row.dataset.id = item.id;
            const text = node('span');
            text.append(node('strong', item.title || item.filename),
                node('small', item.format.toUpperCase() + ' · ' + size(item.size) + ' · ' +
                    new Date(item.updated_at).toLocaleDateString('zh-CN')));
            row.append(text, badge);
            return row;
        }

        function draw(item) {
            const heading = node('div', undefined, 'kb-reader-heading');
            const title = node('div');
            title.append(node('h2', item.title || item.filename));
            if (item.title) title.append(node('small', item.filename));
            const action = mutation(item);
            heading.append(title);
            if (action) {
                const label = action === 'publish' ? '加入知识库' : '重建索引';
                heading.append(button(label, () => {
                    if (!busy && window.confirm('确定为「' + item.filename + '」执行“' + label + '”？将调用嵌入服务，可能产生费用。')) {
                        save(() => request('knowledge/' + item.id + '/' + action, {revision: item.revision}),
                            item.id, label + '完成，正在核对版本。');
                    }
                }));
            }
            const hint = node('p', states[item.status][1], 'kb-hint');
            const meta = node('div', undefined, 'kb-meta');
            for (const [label, val] of [
                ['文档大小', size(item.size)], ['内容摘要', item.content_hash.slice(0, 12)],
                ['索引版本', item.index_version?.slice(0, 8) || '—']
            ]) {
                const field = node('div');
                const value = node('strong', val);
                if (label !== '文档大小') value.title = (label === '内容摘要' ? item.content_hash : item.index_version) || '';
                field.append(node('small', label), value);
                meta.append(field);
            }
            const preview = node('pre', item.preview.text || '当前文件没有可读文本。');
            preview.tabIndex = 0;
            reader.replaceChildren(heading, hint, meta,
                node('h3', item.preview.truncated ? '文档预览 · 已截取前段内容' : '文档预览'), preview);
        }

        async function open(id, scroll = false) {
            const seq = ++detailGeneration;
            selected = id;
            for (const row of list.querySelectorAll('.kb-row')) {
                row.setAttribute('aria-pressed', String(row.dataset.id === id));
            }
            reader.textContent = '正在读取文档…';
            if (scroll && window.matchMedia('(max-width: 1040px)').matches) reader.scrollIntoView({block: 'start'});
            try {
                const item = await request('knowledge/' + id);
                if (current() && seq === detailGeneration) draw(item);
            } catch (error) {
                if (current() && seq === detailGeneration) reader.textContent = errorText(error);
            }
        }

        async function load(prefer = '') {
            clearTimeout(timeout);
            const seq = ++generation;
            ++detailGeneration;
            const params = new URLSearchParams({q: query.value.trim(), kind: kind.value, state: state.value, offset, limit});
            list.replaceChildren(node('p', '正在读取目录…', 'kb-empty'));
            pager.replaceChildren();
            reader.textContent = '';
            refresh.disabled = true;
            health.textContent = '';
            try {
                const data = await request('knowledge?' + params);
                if (!current() || generation !== seq) return;
                upload.hidden = !data.can_upload;
                maxUpload = data.max_upload_bytes;
                summary.textContent = '文档 ' + data.count + ' 份　已核对 ' + data.indexed + '　待处理 ' + data.attention;
                health.textContent = [
                    !data.ledger_available && '无法读取索引登记记录，部分状态未知。',
                    data.rejected > 0 && data.rejected + ' 份异常清单已隔离，请由管理员检查存储。',
                    data.truncated && '目录超过扫描上限，仅显示部分文档。'
                ].filter(Boolean).join(' ');
                list.replaceChildren(...data.items.map(renderItem));
                if (!data.items.length) {
                    list.append(node('p', data.count ? '未找到匹配文档，请调整筛选条件。' : '暂无文档。', 'kb-empty'));
                }
                const back = button('上一页', () => { offset -= limit; load(); });
                const next = button('下一页', () => { offset += limit; load(); });
                back.disabled = offset === 0;
                next.disabled = offset + limit >= data.total;
                pager.append(node('span', data.total ? (offset + 1) + '–' + (offset + data.items.length) + ' / ' + data.total : '0 份'), back, next);
                selected = prefer || data.items[0]?.id || '';
                if (selected) await open(selected);
                else reader.textContent = data.can_upload ? '上传 Markdown、TXT、PDF 或 DOCX 文件，或调整筛选条件。' : '请选择一份文档。';
            } catch (error) {
                if (!current() || generation !== seq) return;
                upload.hidden = true;
                summary.textContent = '文档目录暂不可用';
                list.replaceChildren(node('p', errorText(error), 'kb-empty'));
                reader.textContent = '请核对权限或稍后刷新。';
            } finally {
                if (current() && generation === seq) refresh.disabled = false;
            }
        }

        async function save(work, id, message) {
            if (busy) return;
            busy = true;
            upload.disabled = true;
            body.inert = true;
            refresh.disabled = true;
            notify.textContent = '正在处理，请勿重复提交…';
            try {
                const result = await work();
                if (!current()) return;
                notify.textContent = message;
                if (!id) {
                    query.value = '';
                    kind.value = state.value = 'all';
                    offset = 0;
                }
                await load(id || result.data.document_id);
            } catch (error) {
                if (!current()) return;
                notify.textContent = errorText(error);
                await load(id);
            } finally {
                busy = false;
                body.inert = false;
                refresh.disabled = upload.disabled = false;
            }
        }

        file.onchange = () => {
            const item = file.files[0];
            file.value = '';
            if (!item || busy) return;
            if (!/\.(md|txt|pdf|docx)$/i.test(item.name) || !item.size || item.size > maxUpload) {
                notify.textContent = '请选择非空的 MD、TXT、PDF 或 DOCX 文档，最大 ' + size(maxUpload) + '。';
                return;
            }
            if (!window.confirm('将「' + item.name + '」加入组织共享知识库？内容将提交给嵌入服务。')) return;
            save(async () => {
                const data = new FormData();
                data.append('file', item);
                data.append('expected_revision', 'new');
                try {
                    return await request('upload', data);
                } catch (error) {
                    if (current() && error.status === 409 && idPattern.test(error.detail?.revision) &&
                        window.confirm('「' + error.detail.filename + '」已存在，是否用所选文件更新当前文档？')) {
                        data.set('expected_revision', error.detail.revision);
                        return request('upload', data);
                    }
                    throw error;
                }
            }, '', '上传完成，正在核对索引版本。');
        };
        const reset = () => { offset = 0; notify.textContent = ''; load(); };
        form.onsubmit = event => { event.preventDefault(); reset(); };
        query.oninput = event => {
            clearTimeout(timeout);
            if (!event.isComposing) timeout = setTimeout(reset, 320);
        };
        kind.onchange = state.onchange = reset;
        load(idPattern.test(param) ? param : '');
        return () => { disposed = true; clearTimeout(timeout); view.remove(); };
    }

    scope.OnCallKnowledge = {mount, size, mutation};
})(typeof window === 'undefined' ? module.exports : window);
