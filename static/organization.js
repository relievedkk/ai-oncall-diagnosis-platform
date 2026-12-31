/* Identity and service scope. Policy is always enforced on the server. */
window.OnCallOrganization = (() => {
    'use strict';

    function node(tag, text, css) {
        const item = document.createElement(tag);
        if (css) item.className = css;
        if (text != null) item.textContent = text;
        return item;
    }

    function button(text, run) {
        const item = node('button', text);
        item.type = 'button';
        item.onclick = run;
        return item;
    }

    function render(panel, controller, data) {
        const user = controller.app.currentUser;
        const admin = user.role === 'admin';
        const role = ({admin: '平台管理员', operator: '值班员', viewer: '只读成员'})[user.role] || user.role;
        const card = node('section', null, 'org-card');
        const profile = node('div', null, 'org-profile');
        const name = user.display_name || user.username;
        const text = node('div');
        text.append(node('h2', name), node('p', '@' + user.username + ' · ' + role));
        profile.append(node('span', Array.from(name)[0], 'org-avatar'), text);
        card.append(profile);
        const facts = node('dl');
        for (const [label, value] of [
            ['账号登录方式', data.sso_account ? '企业单点登录' : '本地账号'],
            ['企业身份源', data.sso_enabled ? '已启用 OIDC' : '未启用'],
            ['服务可见范围', data.restricted ? '所属团队' : '部署内全部服务'],
            ['团队隔离', data.enabled ? '已启用' : '未启用']
        ]) {
            const field = node('div');
            field.append(node('dt', label), node('dd', value));
            facts.append(field);
        }
        card.append(facts);
        const scope = node('section', null, 'org-card');
        scope.append(node('h2', data.enabled ? (data.restricted ? '我的团队' : '团队目录') : '服务访问范围'));
        if (data.enabled && !data.teams.length) {
            scope.append(node('p', '当前账号尚未分配团队，请联系管理员绑定服务后再查看告警。'));
        }
        if (!data.enabled) {
            scope.append(node('p', '当前成员共享自动告警。个人手动诊断仍按创建账号隔离。'),
                button('查看服务目录', () => controller.navigate('services')));
        }
        for (const team of data.teams) {
            const row = node('div', null, 'org-team');
            const heading = node('div', null, 'org-team-title');
            heading.append(node('h3', team.name), node('span', team.member_count + ' 位成员 · ' + team.services.length + ' 个服务'));
            const links = node('div', null, 'org-links');
            for (const service of team.services) {
                links.append(button(service, () => controller.navigate('services/' + encodeURIComponent(service))));
            }
            row.append(heading, links);
            if (team.members?.length) {
                const members = node('details');
                members.append(node('summary', '查看成员账号'), node('p', team.members.join('、')));
                row.append(members);
            }
            scope.append(row);
        }
        const help = node('section', null, 'org-card');
        help.append(node('h2', '权限说明'));
        const hints = [
            data.restricted ? '可查看团队服务的自动告警、监控、复盘与诊断质量。全局巡检、共享知识库、自由对话和处置审批仅供全局账号使用。'
                : '可查看全部服务的自动告警。个人诊断仍遵循任务归属限制。',
            ['operator', 'admin'].includes(user.role) ? '可认领任务、写交接记录并参与复盘。认领和复核不会直接执行处置。'
                : '当前账号只能查看授权任务，不能修改交接记录和复盘。'
        ];
        if (admin) hints.push('管理员通过服务器上的组织目录配置团队与身份映射。修改目录后需同步重启各 API 实例。');
        if (data.sso_account) hints.push('退出工作台只会结束本地会话。使用公用电脑时，请同时退出企业身份平台。');
        const list = node('ul');
        for (const hint of hints) list.append(node('li', hint));
        help.append(list);
        panel.replaceChildren(card, scope, help);
    }

    function mount(root, controller) {
        const panel = node('div', null, 'org-page');
        root.replaceChildren(panel);
        let active = true;
        async function load() {
            panel.replaceChildren(node('p', '正在读取组织与权限…'));
            try {
                const app = controller.app;
                const response = await app.authFetch('/api/organization', {
                    cache: 'no-store', credentials: 'same-origin', headers: app.getRequestHeaders()
                });
                app.ensureAuthenticated(response);
                if (!response.ok) throw new Error('Unavailable');
                const data = await response.json();
                if (active && app.isIdentityCurrent()) render(panel, controller, data);
            } catch {
                if (active && controller.app.isIdentityCurrent()) {
                    panel.replaceChildren(node('p', '暂时无法读取权限信息。'), button('重新加载', load));
                }
            }
        }
        load();
        return () => { active = false; };
    }

    return {mount};
})();
