// AI OnCall 智能运维诊断平台前端应用
class AIOnCallApp {
    constructor(currentUser) {
        this.apiBaseUrl = '/api';
        this.currentUser = currentUser;
        this.historyStorageKey = `chatHistories:user:${currentUser.id}`;
        this.initializeIdentity();
        this.currentMode = 'quick'; // 'quick' 或 'stream'
        this.sessionId = this.generateSessionId();
        this.isStreaming = false;
        this.currentChatHistory = []; // 当前对话的消息历史
        this.chatHistories = this.loadChatHistories(); // 所有历史对话
        this.isCurrentChatFromHistory = false; // 标记当前对话是否是从历史记录加载的
        
        this.initializeElements();
        this.bindEvents();
        this.updateUI();
        this.initMarkdown();
        this.checkAndSetCentered();
        this.renderChatHistory();
        if (!currentUser.restricted) this.resumePendingDiagnosis();
        this.workspace = new OnCallWorkspace.Controller(this);
    }

    // 初始化Markdown配置
    initMarkdown() {
        // 等待 marked 库加载完成
        const checkMarked = () => {
            if (typeof marked !== 'undefined') {
                try {
                    // 配置marked选项
                    marked.setOptions({
                        breaks: true,  // 支持GFM换行
                        gfm: true,     // 启用GitHub风格的Markdown
                        headerIds: false,
                        mangle: false
                    });

                    // 配置代码高亮
                    if (typeof hljs !== 'undefined') {
                        marked.setOptions({
                            highlight: function(code, lang) {
                                if (lang && hljs.getLanguage(lang)) {
                                    try {
                                        return hljs.highlight(code, { language: lang }).value;
                                    } catch (err) {
                                        console.error('代码高亮失败:', err);
                                    }
                                }
                                return code;
                            }
                        });
                    }
                } catch (e) {
                    console.error('Markdown 配置失败:', e);
                }
            } else {
                // 如果 marked 还没加载，等待一段时间后重试
                setTimeout(checkMarked, 100);
            }
        };
        checkMarked();
    }

    // 安全地渲染 Markdown：Marked 只负责转换，DOMPurify 负责清除不可信 HTML。
    renderMarkdown(content) {
        if (!content) return '';
        
        if (typeof marked === 'undefined' || typeof DOMPurify === 'undefined') {
            console.warn('Markdown 安全渲染依赖未加载，使用纯文本显示');
            return this.escapeHtml(content);
        }
        
        try {
            const html = marked.parse(content);
            return DOMPurify.sanitize(html, {
                USE_PROFILES: { html: true },
                ALLOW_DATA_ATTR: false,
                FORBID_TAGS: ['img', 'video', 'source', 'audio', 'picture', 'track', 'style', 'iframe', 'object', 'embed', 'form', 'input', 'button', 'textarea', 'select', 'option', 'meta', 'link'],
                FORBID_ATTR: ['style']
            });
        } catch (e) {
            console.error('Markdown 渲染失败:', e);
            return this.escapeHtml(content);
        }
    }

    // 高亮代码块
    highlightCodeBlocks(container) {
        if (typeof hljs !== 'undefined' && container) {
            try {
                container.querySelectorAll('pre code').forEach((block) => {
                    if (!block.classList.contains('hljs')) {
                        hljs.highlightElement(block);
                    }
                });
            } catch (e) {
                console.error('代码高亮失败:', e);
            }
        }
    }

    // 初始化DOM元素
    initializeElements() {
        // 侧边栏元素
        this.sidebar = document.querySelector('.sidebar');
        this.newChatBtn = document.getElementById('newChatBtn');
        this.aiOpsSidebarBtn = document.getElementById('aiOpsSidebarBtn');
        this.healthInspectionBtn = document.getElementById('healthInspectionBtn');
        
        // 输入区域元素
        this.messageInput = document.getElementById('messageInput');
        this.sendButton = document.getElementById('sendButton');
        this.toolsBtn = document.getElementById('toolsBtn');
        this.toolsMenu = document.getElementById('toolsMenu');
        this.uploadFileItem = document.getElementById('uploadFileItem');
        this.modeSelectorBtn = document.getElementById('modeSelectorBtn');
        this.modeDropdown = document.getElementById('modeDropdown');
        this.currentModeText = document.getElementById('currentModeText');
        this.fileInput = document.getElementById('fileInput');
        this.currentUserName = document.getElementById('currentUserName');
        this.currentUserRole = document.getElementById('currentUserRole');
        this.currentUserAvatar = document.getElementById('currentUserAvatar');
        this.logoutBtn = document.getElementById('logoutBtn');
        this.usageDialog = document.getElementById('usageDialog');
        this.deleteDialog = document.getElementById('deleteDialog');
        if (this.currentUser?.role === 'admin' && !this.currentUser.restricted && this.logoutBtn?.parentNode) {
            const usageButton = document.createElement('button');
            usageButton.type = 'button';
            usageButton.className = 'usage-summary-btn';
            usageButton.innerHTML = `
                <svg class="usage-summary-icon" viewBox="0 0 24 24" fill="none" aria-hidden="true">
                    <path d="M4 4v16h16M9 15v-4m5 4V7m5 8v-6" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/>
                </svg>
                <span>使用统计</span>
                <svg class="usage-summary-arrow" viewBox="0 0 24 24" fill="none" aria-hidden="true">
                    <path d="m9 6 6 6-6 6" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/>
                </svg>`;
            usageButton.setAttribute('aria-haspopup', 'dialog');
            usageButton.onclick = () => {
                this.workspace?.menu(false);
                this.usageDialog.showModal();
                this.showUsageSummary();
            };
            this.logoutBtn.parentNode.insertBefore(usageButton, this.logoutBtn);
        }
        
        // 聊天区域元素
        this.chatMessages = document.getElementById('chatMessages');
        this.loadingOverlay = document.getElementById('loadingOverlay');
        this.chatContainer = document.querySelector('.chat-container');
        this.welcomeGreeting = document.getElementById('welcomeGreeting');
        this.chatHistoryList = document.getElementById('chatHistoryList');

        this.renderCurrentUser();
        
        // 初始化时检查是否需要居中
        this.checkAndSetCentered();
    }

    // 绑定事件监听器
    bindEvents() {
        // 新建对话
        if (this.newChatBtn) {
            this.newChatBtn.addEventListener('click', () => this.newChat());
        }
        
        // AI Ops按钮
        if (this.aiOpsSidebarBtn) {
            this.aiOpsSidebarBtn.addEventListener('click', () => this.triggerAIOps());
        }
        if (this.healthInspectionBtn) {
            this.healthInspectionBtn.addEventListener('click', () => {
                this.workspace?.navigate('assistant');
                if (this.isStreaming) return;
                this.newChat(true);
                this.sendMessage('主动检查所有服务的存活状态、CPU、内存、延迟、错误率和近期异常日志');
            });
        }
        
        // 模式选择下拉菜单
        if (this.modeSelectorBtn) {
            this.modeSelectorBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                this.closeToolsMenu();
                this.toggleModeDropdown();
            });
        }
        
        // 下拉菜单项点击
        const dropdownItems = document.querySelectorAll('.dropdown-item');
        dropdownItems.forEach(item => {
            item.addEventListener('click', (e) => {
                const mode = item.getAttribute('data-mode');
                this.selectMode(mode);
                this.closeModeDropdown();
                this.modeSelectorBtn.focus();
            });
        });
        
        // 点击外部关闭下拉菜单
        document.addEventListener('click', (e) => {
            if (!this.modeSelectorBtn.contains(e.target) && 
                !this.modeDropdown.contains(e.target)) {
                this.closeModeDropdown();
            }
        });
        
        // 发送消息
        if (this.sendButton) {
            this.sendButton.addEventListener('click', () => this.sendMessage());
        }
        
        if (this.messageInput) {
            this.messageInput.addEventListener('input', () => this.resizeComposer());
            this.messageInput.addEventListener('keydown', (e) => {
                if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
                    e.preventDefault();
                    this.sendMessage();
                }
            });
        }
        
        // 工具按钮和菜单
        if (this.toolsBtn) {
            this.toolsBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                this.closeModeDropdown();
                this.toggleToolsMenu();
            });
        }
        
        // 工具菜单项点击事件
        if (this.uploadFileItem) {
            this.uploadFileItem.addEventListener('click', () => {
                if (this.fileInput) {
                    this.fileInput.click();
                }
                this.closeToolsMenu();
                this.toolsBtn.focus();
            });
        }
        
        // 点击外部关闭工具菜单
        document.addEventListener('click', (e) => {
            if (this.toolsBtn && this.toolsMenu && 
                !this.toolsBtn.contains(e.target) && 
                !this.toolsMenu.contains(e.target)) {
                this.closeToolsMenu();
            }
        });
        
        if (this.fileInput) {
            this.fileInput.addEventListener('change', (e) => this.handleFileSelect(e));
        }

        for (const trigger of [this.modeSelectorBtn, this.toolsBtn]) {
            if (!trigger) continue;
            const area = trigger.parentElement;
            const close = () => trigger === this.toolsBtn ? this.closeToolsMenu() : this.closeModeDropdown();
            area.addEventListener('focusout', e => { if (!area.contains(e.relatedTarget)) close(); });
            area.addEventListener('keydown', e => {
                if (e.key !== 'Escape' || trigger.getAttribute('aria-expanded') !== 'true') return;
                e.stopPropagation();
                close();
                trigger.focus();
            });
        }

        if (this.logoutBtn) {
            this.logoutBtn.addEventListener('click', () => this.logout());
        }
    }

    renderCurrentUser() {
        const roleNames = { admin: '系统管理员', operator: '运维人员', viewer: '只读用户' };
        const displayName = this.currentUser.display_name || this.currentUser.username;
        if (this.currentUserName) this.currentUserName.textContent = displayName;
        if (this.currentUserRole) this.currentUserRole.textContent = roleNames[this.currentUser.role] || this.currentUser.role;
        if (this.currentUserAvatar) this.currentUserAvatar.textContent = displayName.slice(0, 1).toUpperCase();
    }

    initializeIdentity() {
        this.identityInvalidated = false;
        this.requestControllers = new Set();
        this.activeReaders = new Set();
        try {
            let state = localStorage.getItem('aiOnCallAuthState');
            const previousUser = state ? JSON.parse(state).userId : null;
            // Login may already have published the next account's identity.
            // Remove other accounts' task state even when no previous tab is open.
            for (let i = localStorage.length - 1; i >= 0; i--) {
                const key = localStorage.key(i);
                if (key?.startsWith('oncallDiagnosis:user:') && key !== `oncallDiagnosis:user:${this.currentUser.id}`) {
                    localStorage.removeItem(key);
                }
            }
            if (!state || previousUser !== this.currentUser.id) {
                if (previousUser != null) localStorage.removeItem(`oncallDiagnosis:user:${previousUser}`);
                state = JSON.stringify({userId: this.currentUser.id, version: `${Date.now()}-${Math.random()}`});
                localStorage.setItem('aiOnCallAuthState', state);
            }
            this.identityVersion = state;
        } catch (error) {
            // Storage may be disabled. The session still uses server authentication.
            this.identityVersion = null;
        }
        window.addEventListener('storage', event => {
            if ((event.key === 'aiOnCallAuthState' || event.key === null) &&
                event.newValue !== this.identityVersion) this.invalidateIdentity();
        });
        window.addEventListener('focus', () => this.isIdentityCurrent());
        window.addEventListener('pageshow', () => this.isIdentityCurrent());
    }

    isIdentityCurrent() {
        if (this.identityInvalidated) return false;
        if (this.identityVersion != null) {
            try {
                if (localStorage.getItem('aiOnCallAuthState') !== this.identityVersion) {
                    this.invalidateIdentity();
                    return false;
                }
            } catch (error) { /* Storage can become unavailable during a session. */ }
        }
        return true;
    }

    assertIdentityCurrent() {
        if (!this.isIdentityCurrent()) throw new Error('登录状态已变化，请重新登录');
    }

    invalidateIdentity(redirect = true) {
        this.identityInvalidated = true;
        this.workspace?.dispose();
        for (const dialog of [this.usageDialog, this.deleteDialog]) {
            dialog?.close();
            dialog?.replaceChildren();
        }
        if (this.notification) {
            clearTimeout(this.notificationTimer);
            this.notification.textContent = '';
        }
        this.diagnosisClient?.stop(true);
        for (const controller of this.requestControllers || []) controller.abort();
        this.requestControllers?.clear();
        for (const reader of this.activeReaders || []) {
            Promise.resolve(reader.cancel()).catch(() => {});
        }
        this.activeReaders?.clear();
        this.chatHistories = [];
        this.currentChatHistory = [];
        for (const element of [this.chatMessages, this.chatHistoryList]) {
            if (element) element.innerHTML = '';
        }
        for (const element of [this.currentUserName, this.currentUserRole, this.currentUserAvatar]) {
            if (element) element.textContent = '';
        }
        for (const element of [this.messageInput, this.sendButton, this.fileInput, this.logoutBtn]) {
            if (element) element.disabled = true;
        }
        if (redirect) window.location.replace('/login');
    }

    async authFetch(url, options = {}) {
        this.assertIdentityCurrent();
        const controller = new AbortController();
        this.requestControllers?.add(controller);
        let response;
        try {
            response = await fetch(url, {...options, signal: controller.signal});
            this.assertIdentityCurrent();
        } catch (error) {
            this.requestControllers?.delete(controller);
            throw error;
        }
        if (!response.body || !response.ok) {
            this.requestControllers?.delete(controller);
        }
        // Cookies may change while a body or stream is still being received.
        return new Proxy(response, {get: (target, property) => {
            if (property === 'json') return async () => {
                try {
                    const data = await target.json();
                    this.assertIdentityCurrent();
                    return data;
                } finally {
                    this.requestControllers?.delete(controller);
                }
            };
            if (property === 'body' && target.body) return new Proxy(target.body, {
                get: (body, key) => {
                    if (key === 'getReader') return () => {
                        this.assertIdentityCurrent();
                        const reader = body.getReader();
                        this.activeReaders?.add(reader);
                        return new Proxy(reader, {get: (stream, field) => {
                            if (field === 'read') return async () => {
                                this.assertIdentityCurrent();
                                const chunk = await stream.read();
                                this.assertIdentityCurrent();
                                if (chunk.done) {
                                    this.activeReaders?.delete(reader);
                                    this.requestControllers?.delete(controller);
                                }
                                return chunk;
                            };
                            if (field === 'releaseLock') return () => {
                                this.activeReaders?.delete(reader);
                                this.requestControllers?.delete(controller);
                                controller.abort();
                                return stream.releaseLock();
                            };
                            return typeof stream[field] === 'function' ? stream[field].bind(stream) : stream[field];
                        }});
                    };
                    return typeof body[key] === 'function' ? body[key].bind(body) : body[key];
                }
            });
            return typeof target[property] === 'function' ? target[property].bind(target) : target[property];
        }});
    }

    getRequestHeaders(headers = {}) {
        this.assertIdentityCurrent();
        const csrfToken = this.getCookie('oncall_csrf');
        if (csrfToken) {
            return { ...headers, 'X-CSRF-Token': csrfToken };
        }
        return headers;
    }

    getCookie(name) {
        const prefix = `${encodeURIComponent(name)}=`;
        const item = document.cookie.split('; ').find(cookie => cookie.startsWith(prefix));
        return item ? decodeURIComponent(item.substring(prefix.length)) : '';
    }

    ensureAuthenticated(response) {
        this.assertIdentityCurrent();
        if (response.status === 401) {
            this.invalidateIdentity();
            throw new Error('登录状态已失效，请重新登录');
        }
    }

    async logout() {
        if (!this.isIdentityCurrent()) return;
        const headers = this.getRequestHeaders();
        if (this.logoutBtn) this.logoutBtn.disabled = true;
        try {
            localStorage.removeItem(this.historyStorageKey);
            localStorage.setItem('aiOnCallAuthState', JSON.stringify({userId: null, version: `${Date.now()}-${Math.random()}`}));
        } catch (error) { /* Cache cleanup is best effort when storage is unavailable. */ }
        this.invalidateIdentity(false);
        try {
            await fetch('/api/auth/logout', {
                method: 'POST',
                credentials: 'same-origin',
                headers,
                keepalive: true
            });
        } finally {
            window.location.replace('/login');
        }
    }

    // 切换工具菜单显示/隐藏
    toggleToolsMenu() {
        if (this.toolsMenu && this.toolsBtn) {
            const wrapper = this.toolsBtn.closest('.tools-btn-wrapper');
            if (wrapper) {
                this.toolsBtn.setAttribute('aria-expanded', String(wrapper.classList.toggle('active')));
            }
        }
    }

    // 关闭工具菜单
    closeToolsMenu() {
        if (this.toolsMenu && this.toolsBtn) {
            const wrapper = this.toolsBtn.closest('.tools-btn-wrapper');
            if (wrapper) {
                wrapper.classList.remove('active');
                this.toolsBtn.setAttribute('aria-expanded', 'false');
            }
        }
    }

    // 新建对话
    newChat(keepDraft = false) {
        if (!this.isIdentityCurrent()) return;
        this.workspace?.navigate('assistant');
        if (this.isStreaming) {
            this.showNotification('请等待当前对话完成后再新建对话', 'warning');
            return;
        }
        
        // 如果当前有对话内容，且不是从历史记录加载的，才保存为新的历史对话
        // 如果是从历史记录加载的，只需要更新该历史记录
        if (this.currentChatHistory.length > 0) {
            if (this.isCurrentChatFromHistory) {
                // 当前对话是从历史记录加载的，更新该历史记录
                this.updateCurrentChatHistory();
            } else {
                // 当前对话是新对话，保存为新的历史对话
                this.saveCurrentChat();
            }
        }
        
        // 停止所有进行中的操作
        this.isStreaming = false;
        
        // 清空输入框
        if (this.messageInput && !keepDraft) {
            this.messageInput.value = '';
        }
        
        // 清空当前对话历史
        this.currentChatHistory = [];
        
        // 重置标记
        this.isCurrentChatFromHistory = false;
        
        // 清空聊天记录
        if (this.chatMessages) {
            this.chatMessages.innerHTML = '';
        }
        
        // 生成新的会话ID
        this.sessionId = this.generateSessionId();
        
        // 重置模式为快速
        this.currentMode = 'quick';
        this.updateUI();
        
        // 重新设置居中样式（确保对话框居中显示）
        this.checkAndSetCentered();
        
        
        // 更新历史对话列表
        this.renderChatHistory();
    }
    
    // 保存当前对话到历史记录（新建）
    saveCurrentChat() {
        if (!this.isIdentityCurrent()) return;
        if (this.currentChatHistory.length === 0) {
            return;
        }
        
        // 检查是否已存在相同ID的历史记录
        const existingIndex = this.chatHistories.findIndex(h => h.id === this.sessionId);
        if (existingIndex !== -1) {
            // 如果已存在，更新而不是新建
            this.updateCurrentChatHistory();
            return;
        }
        
        // 获取对话标题（使用第一条用户消息的前30个字符）
        const firstUserMessage = this.currentChatHistory.find(msg => msg.type === 'user');
        const title = firstUserMessage ? 
            (firstUserMessage.content.substring(0, 30) + (firstUserMessage.content.length > 30 ? '...' : '')) : 
            '新对话';
        
        const chatHistory = {
            id: this.sessionId,
            title: title,
            messages: [...this.currentChatHistory],
            createdAt: new Date().toISOString(),
            updatedAt: new Date().toISOString()
        };
        
        // 添加到历史记录列表的开头
        this.chatHistories.unshift(chatHistory);
        
        // 限制历史记录数量（最多保存50条）
        if (this.chatHistories.length > 50) {
            this.chatHistories = this.chatHistories.slice(0, 50);
        }
        
        // 保存到localStorage
        this.saveChatHistories();
    }
    
    // 更新当前对话的历史记录
    updateCurrentChatHistory() {
        if (!this.isIdentityCurrent()) return;
        if (this.currentChatHistory.length === 0) {
            return;
        }
        
        const existingIndex = this.chatHistories.findIndex(h => h.id === this.sessionId);
        if (existingIndex === -1) {
            // 如果不存在，调用保存方法
            this.saveCurrentChat();
            return;
        }
        
        // 更新现有的历史记录
        const history = this.chatHistories[existingIndex];
        history.messages = [...this.currentChatHistory];
        history.updatedAt = new Date().toISOString();
        
        // 如果标题需要更新（第一条消息改变了）
        const firstUserMessage = this.currentChatHistory.find(msg => msg.type === 'user');
        if (firstUserMessage) {
            const newTitle = firstUserMessage.content.substring(0, 30) + (firstUserMessage.content.length > 30 ? '...' : '');
            if (history.title !== newTitle) {
                history.title = newTitle;
            }
        }
        
        // 保存到localStorage
        this.saveChatHistories();
    }
    
    // 加载历史对话列表
    loadChatHistories() {
        if (!this.isIdentityCurrent()) return [];
        try {
            const stored = localStorage.getItem(this.historyStorageKey);
            return stored ? JSON.parse(stored) : [];
        } catch (e) {
            console.error('加载历史对话失败:', e);
            return [];
        }
    }
    
    // 保存历史对话列表到localStorage
    saveChatHistories() {
        if (!this.isIdentityCurrent()) return;
        try {
            localStorage.setItem(this.historyStorageKey, JSON.stringify(this.chatHistories));
        } catch (e) {
            console.error('保存历史对话失败:', e);
        }
    }
    
    // 渲染历史对话列表
    renderChatHistory() {
        if (!this.isIdentityCurrent()) return;
        if (!this.chatHistoryList) {
            return;
        }
        
        this.chatHistoryList.innerHTML = '';
        
        if (this.chatHistories.length === 0) {
            return;
        }
        
        this.chatHistories.forEach((history, index) => {
            const historyItem = document.createElement('div');
            historyItem.className = 'history-item';
            historyItem.dataset.historyId = history.id;
            
            historyItem.innerHTML = `
                <button type="button" class="history-item-content">
                    <svg class="history-item-icon" viewBox="0 0 24 24" fill="none" aria-hidden="true">
                        <path d="M20 11.5a7.5 7.5 0 0 1-7.5 7.5H8l-4 2v-6.5A7.5 7.5 0 0 1 11.5 4h1a7.5 7.5 0 0 1 7.5 7.5Z" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>
                        <path d="M8 9h8M8 13h5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>
                    </svg>
                    <span class="history-item-title">${this.escapeHtml(history.title)}</span>
                </button>
                <button class="history-item-delete" type="button" aria-haspopup="dialog" title="删除对话">
                    <svg viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
                        <path d="M18 6L6 18M6 6L18 18" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
                    </svg>
                </button>
            `;
            historyItem.querySelector('.history-item-content').title = history.title;
            
            // 点击历史项加载对话
            historyItem.addEventListener('click', (e) => {
                if (!e.target.closest('.history-item-delete')) {
                    this.loadChatHistory(history.id);
                }
            });
            
            // 删除历史对话
            const deleteBtn = historyItem.querySelector('.history-item-delete');
            deleteBtn.setAttribute('aria-label', '删除对话 ' + history.title);
            deleteBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                if (!this.isIdentityCurrent()) return;
                const dialog = this.deleteDialog;
                document.getElementById('deletePrompt').textContent = '删除后将无法恢复“' + history.title + '”。';
                dialog.returnValue = '';
                dialog.addEventListener('close', () => {
                    if (dialog.returnValue === 'delete' && this.isIdentityCurrent()) this.deleteChatHistory(history.id);
                }, {once: true});
                dialog.showModal();
            });
            
            this.chatHistoryList.appendChild(historyItem);
        });
    }
    
    // 加载历史对话
    async loadChatHistory(historyId) {
        if (!this.isIdentityCurrent()) return;
        this.workspace?.navigate('assistant');
        const history = this.chatHistories.find(h => h.id === historyId);
        if (!history) {
            return;
        }
        
        // 如果当前有对话内容，且不是同一个对话，先保存
        if (this.currentChatHistory.length > 0 && this.sessionId !== historyId) {
            if (this.isCurrentChatFromHistory) {
                // 如果当前对话也是从历史记录加载的，更新它
                this.updateCurrentChatHistory();
            } else {
                // 如果当前对话是新对话，保存为新历史
                this.saveCurrentChat();
            }
        }
        
        try {
            // 从后端获取会话历史
            const response = await this.authFetch(`/api/chat/session/${historyId}`, {
                credentials: 'same-origin',
                headers: this.getRequestHeaders()
            });
            this.ensureAuthenticated(response);
            if (response.ok) {
                const data = await response.json();
                const backendHistory = data.history || [];
                
                // 更新会话ID
                this.sessionId = history.id;
                this.isCurrentChatFromHistory = true;
                
                // 清空并重新渲染消息
                if (this.chatMessages) {
                    this.chatMessages.innerHTML = '';
                    
                    // 如果后端有历史记录，使用后端的
                    if (backendHistory.length > 0) {
                        this.currentChatHistory = backendHistory.map(msg => ({
                            type: msg.role === 'user' ? 'user' : 'assistant',
                            content: msg.content,
                            timestamp: msg.timestamp
                        }));
                        backendHistory.forEach(msg => {
                            // 后端返回格式: {role: "user|assistant", content: "...", timestamp: "..."}
                            const messageType = msg.role === 'user' ? 'user' : 'assistant';
                            this.addMessage(messageType, msg.content, false, false);
                        });
                    } else {
                        // 否则使用localStorage的历史记录
                        this.currentChatHistory = [...history.messages];
                        history.messages.forEach(msg => {
                            this.restoreMessage(msg);
                        });
                    }
                }
            } else {
                // 如果后端请求失败，使用localStorage的历史记录
                console.warn('从后端加载历史失败，使用本地缓存');
                this.sessionId = history.id;
                this.currentChatHistory = [...history.messages];
                this.isCurrentChatFromHistory = true;
                
                if (this.chatMessages) {
                    this.chatMessages.innerHTML = '';
                    history.messages.forEach(msg => {
                        this.restoreMessage(msg);
                    });
                }
            }
        } catch (error) {
            if (!this.isIdentityCurrent()) return;
            console.error('加载会话历史失败:', error);
            // 出错时使用localStorage的历史记录
            this.sessionId = history.id;
            this.currentChatHistory = [...history.messages];
            this.isCurrentChatFromHistory = true;
            
            if (this.chatMessages) {
                this.chatMessages.innerHTML = '';
                history.messages.forEach(msg => {
                    this.restoreMessage(msg);
                });
            }
        }
        
        // 更新UI
        this.checkAndSetCentered();
        this.renderChatHistory();
    }
    
    // 删除历史对话
    async deleteChatHistory(historyId) {
        try {
            // 调用后端API清空会话
            const response = await this.authFetch('/api/chat/clear', {
                method: 'POST',
                credentials: 'same-origin',
                headers: this.getRequestHeaders({
                    'Content-Type': 'application/json',
                }),
                body: JSON.stringify({
                    session_id: historyId
                })
            });
            this.ensureAuthenticated(response);

            if (!response.ok) {
                throw new Error('清空会话失败');
            }

            const result = await response.json();
            
            if (result.status === 'success') {
                // 从本地存储中删除
                this.chatHistories = this.chatHistories.filter(h => h.id !== historyId);
                this.saveChatHistories();
                this.renderChatHistory();
                
                // 如果删除的是当前对话，清空当前对话
                if (this.sessionId === historyId) {
                    this.currentChatHistory = [];
                    if (this.chatMessages) {
                        this.chatMessages.innerHTML = '';
                    }
                    this.sessionId = this.generateSessionId();
                    this.checkAndSetCentered();
                }
                
                this.showNotification('会话已清空', 'success');
            } else {
                throw new Error(result.message || '清空会话失败');
            }
        } catch (error) {
            console.error('删除历史对话失败:', error);
            this.showNotification('删除失败: ' + error.message, 'error');
        }
    }

    // 切换模式下拉菜单
    toggleModeDropdown() {
        if (this.modeSelectorBtn && this.modeDropdown) {
            const wrapper = this.modeSelectorBtn.closest('.mode-selector-wrapper');
            if (wrapper) {
                this.modeSelectorBtn.setAttribute('aria-expanded', String(wrapper.classList.toggle('active')));
            }
        }
    }

    // 关闭模式下拉菜单
    closeModeDropdown() {
        if (this.modeSelectorBtn && this.modeDropdown) {
            const wrapper = this.modeSelectorBtn.closest('.mode-selector-wrapper');
            if (wrapper) {
                wrapper.classList.remove('active');
                this.modeSelectorBtn.setAttribute('aria-expanded', 'false');
            }
        }
    }

    // 选择模式
    selectMode(mode) {
        if (this.isStreaming) {
            this.showNotification('请等待当前对话完成后再切换模式', 'warning');
            return;
        }
        
        this.currentMode = mode;
        this.updateUI();
    }

    resizeComposer() {
        const input = this.messageInput;
        if (!input?.style) return;
        input.style.height = 'auto';
        input.style.height = input.scrollHeight + 'px';
        const counter = document.getElementById('composeCount');
        if (counter) counter.textContent = input.value.length + ' / ' + input.maxLength;
    }

    // 更新UI
    updateUI() {
        if (!this.isIdentityCurrent()) return;
        // 更新模式选择器显示
        if (this.currentModeText) {
            const modeNames = {
                'quick': '快速',
                'stream': '流式'
            };
            this.currentModeText.textContent = modeNames[this.currentMode] || '快速';
        }
        
        // 更新下拉菜单选中状态
        const dropdownItems = document.querySelectorAll('.dropdown-item');
        dropdownItems.forEach(item => {
            const mode = item.getAttribute('data-mode');
            item.setAttribute('aria-pressed', String(mode === this.currentMode));
            if (mode === this.currentMode) {
                item.classList.add('active');
            } else {
                item.classList.remove('active');
            }
        });
        
        // 更新发送按钮状态
        if (this.sendButton) {
            this.sendButton.disabled = this.isStreaming;
        }
        if (this.healthInspectionBtn) this.healthInspectionBtn.disabled = this.isStreaming;
        if (this.aiOpsSidebarBtn) this.aiOpsSidebarBtn.disabled = this.isStreaming;
        
        // 更新输入框状态
        if (this.messageInput) {
            this.messageInput.disabled = this.isStreaming;
            this.resizeComposer();
        }
    }

    // 生成随机会话ID
    generateSessionId() {
        const userPrefix = `user_${this.currentUser.id}`;
        if (globalThis.crypto && typeof globalThis.crypto.randomUUID === 'function') {
            return `${userPrefix}_${globalThis.crypto.randomUUID()}`;
        }
        const randomBytes = new Uint8Array(16);
        globalThis.crypto.getRandomValues(randomBytes);
        return `${userPrefix}_${Array.from(randomBytes, byte => byte.toString(16).padStart(2, '0')).join('')}`;
    }

    // 发送消息
    async sendMessage(preset = '') {
        if (!this.isIdentityCurrent()) return;
        const message = preset || this.messageInput?.value.trim() || '';
        
        if (!message) {
            this.showNotification('请输入消息内容', 'warning');
            return;
        }

        if (this.isStreaming) {
            this.showNotification('请等待当前对话完成', 'warning');
            return;
        }

        // 显示用户消息
        this.addMessage('user', message);
        
        // 清空输入框
        if (this.messageInput && !preset) {
            this.messageInput.value = '';
        }

        // 设置发送状态
        this.isStreaming = true;
        this.updateUI();

        try {
            if (this.currentMode === 'quick') {
                await this.sendQuickMessage(message);
            } else if (this.currentMode === 'stream') {
                await this.sendStreamMessage(message);
            }
        } catch (error) {
            if (!this.isIdentityCurrent()) return;
            if (!preset && this.messageInput && !this.messageInput.value) {
                this.messageInput.value = message;
            }
            const reason = error.chatHint || '对话中断，请检查连接后重试。';
            this.addMessage('assistant', reason, false, false);
        } finally {
            this.isStreaming = false;
            this.updateUI();
            
            // 保存当前会话，包含尚未切换过的新对话
            if (this.currentChatHistory.length > 0) {
                this.updateCurrentChatHistory();
                this.renderChatHistory(); // 更新历史对话列表显示
            }
        }
    }

    chatFailure(status, data = {}) {
        // Do not render proxy HTML, exception details or untrusted JSON as Markdown.
        const error = new Error('Chat request failed');
        const code = data?.error_code;
        if (status === 413 || code === 'context_limit') {
            error.chatHint = '问题或查询结果过长。请先查一个服务，或缩短查询时间范围后重试。';
        } else if (code === 'shared_model_quota_exceeded' || status === 429) {
            const wait = Number(data?.retry_after);
            const retry = Number.isInteger(wait) && wait > 0 ? wait + ' 秒后' : '稍后';
            error.chatHint = (code === 'shared_model_quota_exceeded' ? '模型额度暂时用完，请' : '请求过于频繁，请') + retry + '重试。';
        } else if (status === 422) {
            error.chatHint = '请检查问题内容和长度后重试。';
        } else {
            error.chatHint = '对话服务暂时不可用，请稍后重试。';
        }
        return error;
    }

    async checkChatResponse(response) {
        this.ensureAuthenticated(response);
        if (response.ok) return;
        let data;
        try { data = (await response.json())?.data; } catch { /* non-JSON response */ }
        throw this.chatFailure(response.status, data);
    }

    // 发送快速消息（普通对话）
    async sendQuickMessage(message) {
        // 添加等待提示消息
        const loadingMessage = this.addLoadingMessage('正在思考...');
        
        try {
            const response = await this.authFetch(`${this.apiBaseUrl}/chat`, {
                method: 'POST',
                credentials: 'same-origin',
                headers: this.getRequestHeaders({
                    'Content-Type': 'application/json',
                }),
                body: JSON.stringify({
                    Id: this.sessionId,
                    Question: message
                })
            });
            await this.checkChatResponse(response);

            const data = await response.json();
            
            // 移除等待提示消息
            if (loadingMessage && loadingMessage.parentNode) {
                loadingMessage.parentNode.removeChild(loadingMessage);
            }
            
            // 统一响应格式：检查 data.code 或 data.message 判断请求是否成功
            if (data.code === 200 || data.message === 'success') {
                const chatResponse = data.data;
                
                if (chatResponse && chatResponse.success) {
                    // 成功：添加实际响应消息（即使 answer 为空也显示）
                    const answer = chatResponse.answer || '（无回复内容）';
                    const element = this.addMessage('assistant', answer);
                    this.attachFeedback(element, chatResponse.interaction_id);
                } else if (chatResponse && chatResponse.errorMessage) {
                    // 业务错误
                    throw this.chatFailure(data.code, chatResponse);
                } else {
                    // 兜底：尝试显示任何可用内容
                    const fallbackAnswer = chatResponse?.answer || chatResponse?.errorMessage || '服务返回了空内容';
                    this.addMessage('assistant', fallbackAnswer);
                }
            } else {
                // HTTP 成功但业务失败
                throw this.chatFailure(data.code, data.data);
            }
        } catch (error) {
            // 出错时也要移除等待提示消息
            if (loadingMessage && loadingMessage.parentNode) {
                loadingMessage.parentNode.removeChild(loadingMessage);
            }
            throw error;
        }
    }

    async sendStreamMessage(message) {
        const response = await this.authFetch(`${this.apiBaseUrl}/chat_stream`, {
            method: 'POST',
            credentials: 'same-origin',
            headers: this.getRequestHeaders({'Content-Type': 'application/json'}),
            body: JSON.stringify({Id: this.sessionId, Question: message})
        });
        await this.checkChatResponse(response);
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        const element = this.addMessage('assistant', '正在分析问题…', true);
        const body = element?.querySelector('.message-content');
        const toolStatus = {
            query_prometheus_alerts: '已查询活跃告警',
            list_monitored_services: '已核对服务目录',
            query_service_logs: '已查询服务日志',
            query_service_metric: '已查询监控指标',
            retrieve_knowledge: '已检索知识库'
        };
        let answer = '';
        let buffer = '';
        try {
            while (true) {
                const {done, value} = await reader.read();
                buffer += decoder.decode(value, {stream: !done});
                const lines = buffer.split('\n');
                buffer = done ? '' : lines.pop();
                for (const line of lines) {
                    if (!line.startsWith('data:')) continue;
                    const raw = line.slice(5).trim();
                    if (!raw) continue;
                    const event = raw === '[DONE]' ? {type: 'done'} : JSON.parse(raw);
                    if (event.type === 'error') throw this.chatFailure(0, event);
                    if (event.type === 'done') {
                        if (!answer.trim()) throw this.chatFailure(503);
                        this.handleStreamComplete(element, answer);
                        this.attachFeedback(element, event.data?.interaction_id);
                        return;
                    }
                    if (event.type === 'tool_call' && !answer && body) {
                        const tool = event.data?.tool;
                        if (Object.hasOwn(toolStatus, tool)) body.textContent = toolStatus[tool] + '，正在分析…';
                    }
                    if (event.type === 'content' && typeof event.data === 'string') {
                        answer += event.data;
                        if (body) {
                            body.innerHTML = this.renderMarkdown(answer);
                            this.scrollToBottom();
                        }
                    }
                }
                // A closed connection without a terminal event is not a complete answer.
                if (done) throw new Error('Interrupted chat stream');
            }
        } catch (error) {
            element?.remove();
            throw error;
        } finally {
            reader.releaseLock();
        }
    }

    async showUsageSummary() {
        const request = Symbol();
        this.usageRequest = request;
        const output = document.getElementById('usageSummary');
        output.textContent = '正在加载使用统计…';
        try {
            const response = await this.authFetch(`${this.apiBaseUrl}/feedback/summary`, {credentials: 'same-origin'});
            this.ensureAuthenticated(response);
            if (!response.ok) throw new Error('summary unavailable');
            const data = await response.json();
            if (!this.isIdentityCurrent() || this.usageRequest !== request) return;
            const rate = value => (value * 100).toFixed(1) + '%';
            const rows = [
                ['参与用户', data.distinct_human_users + ' 人'],
                ['请求记录', data.interactions + ' 次'],
                ['有效反馈', data.feedback_count + ' 条'],
                ['解决比例', data.resolved_rate == null ? '暂无反馈' : rate(data.resolved_rate)],
                ['反馈覆盖率', data.feedback_coverage == null ? '暂无可反馈回答' : rate(data.feedback_coverage)],
                ['回答耗时 P95', data.latency_p95_ms == null ? '暂无完整样本' : (data.latency_p95_ms / 1000).toFixed(1) + ' 秒']
            ];
            const list = document.createElement('dl');
            for (const [name, value] of rows) {
                const term = document.createElement('dt');
                const description = document.createElement('dd');
                term.textContent = name;
                description.textContent = value;
                list.append(term, description);
            }
            output.replaceChildren(list);
        } catch (error) {
            if (!this.isIdentityCurrent() || this.usageRequest !== request) return;
            output.textContent = '暂时无法加载使用统计，请稍后重试。';
        }
    }

    attachFeedback(messageElement, interactionId) {
        if (!messageElement || !interactionId || !this.currentUser) return;
        const controls = document.createElement('div');
        controls.className = 'answer-feedback';
        const label = document.createElement('span');
        label.textContent = '这条回答是否解决了问题？';
        controls.appendChild(label);
        const choices = [['resolved', '已解决'], ['partial', '部分解决'], ['unresolved', '未解决']];
        for (const [resolution, text] of choices) {
            const button = document.createElement('button');
            button.type = 'button';
            button.textContent = text;
            button.onclick = async () => {
                button.disabled = true;
                try {
                    const response = await this.authFetch(`${this.apiBaseUrl}/feedback`, {
                        method: 'POST', credentials: 'same-origin',
                        headers: this.getRequestHeaders({'Content-Type': 'application/json'}),
                        body: JSON.stringify({interaction_id: interactionId, resolution})
                    });
                    this.ensureAuthenticated(response);
                    if (!response.ok) throw new Error('feedback unavailable');
                    await response.json();
                    label.textContent = '反馈已保存，可重新选择';
                } catch (error) {
                    if (!this.isIdentityCurrent()) return;
                    label.textContent = '反馈未保存，请稍后重试';
                } finally {
                    button.disabled = !this.isIdentityCurrent();
                }
            };
            controls.appendChild(button);
        }
        messageElement.appendChild(controls);
    }

    restoreMessage(message) {
        const row = this.addMessage(message.type, message.content, false, false);
        if (message.diagnosisId) {
            this.linkToJob(row, message.diagnosisId);
            this.appendDiagnosisReport(row, message.diagnosisReport);
        }
    }

    linkToJob(row, id) {
        if (!this.workspace || !row || typeof id !== 'string' || !/^[a-zA-Z0-9_-]{1,64}$/.test(id)) return;
        const wrapper = row.querySelector('.message-content-wrapper');
        if (!wrapper || wrapper.querySelector('.oc-link')) return;
        const link = document.createElement('button');
        link.type = 'button';
        link.className = 'oc-link';
        link.textContent = '查看诊断详情与交接记录';
        link.onclick = () => this.workspace.navigate('job/' + id);
        wrapper.appendChild(link);
    }

    // 添加消息到聊天界面
    addMessage(type, content, isStreaming = false, saveToHistory = true) {
        if (!this.isIdentityCurrent()) return null;
        // Older local caches used "bot" for assistant messages.
        if (type === 'bot') type = 'assistant';
        // 检查是否是第一条消息，如果是则移除居中样式
        const isFirstMessage = this.chatMessages && this.chatMessages.querySelectorAll('.message').length === 0;
        
        // 保存消息到当前对话历史（如果不是流式消息且需要保存）
        if (!isStreaming && saveToHistory && content) {
            this.currentChatHistory.push({
                type: type,
                content: content,
                timestamp: new Date().toISOString()
            });
            this.updateCurrentChatHistory();
        }
        
        const messageDiv = document.createElement('div');
        messageDiv.className = `message ${type}${isStreaming ? ' streaming' : ''}`;

        // 如果是assistant消息，添加头像图标
        if (type === 'assistant') {
            const messageAvatar = document.createElement('div');
            messageAvatar.className = 'message-avatar';
            messageAvatar.innerHTML = '<svg class="oc-icon" aria-hidden="true"><use href="#i-spark"/></svg>';
            messageDiv.appendChild(messageAvatar);
        }

        // 创建消息内容包装器
        const messageContentWrapper = document.createElement('div');
        messageContentWrapper.className = 'message-content-wrapper';

        const messageContent = document.createElement('div');
        messageContent.className = 'message-content';
        
        // 如果是assistant消息且不是流式消息，使用Markdown渲染
        if (type === 'assistant' && !isStreaming) {
            messageContent.innerHTML = this.renderMarkdown(content);
            // 高亮代码块
            this.highlightCodeBlocks(messageContent);
        } else {
            // 用户消息或流式消息使用纯文本
            messageContent.textContent = content;
        }

        messageContentWrapper.appendChild(messageContent);
        messageDiv.appendChild(messageContentWrapper);

        if (this.chatMessages) {
            this.chatMessages.appendChild(messageDiv);
            
            // 如果是第一条消息，移除居中样式并添加动画
            if (isFirstMessage && this.chatContainer) {
                this.chatContainer.classList.remove('centered');
            }
            
            this.scrollToBottom();
        }

        return messageDiv;
    }

    // 添加带加载动画的消息
    addLoadingMessage(content) {
        if (!this.isIdentityCurrent()) return null;
        const messageDiv = document.createElement('div');
        messageDiv.className = 'message assistant';

        // 添加头像图标
        const messageAvatar = document.createElement('div');
        messageAvatar.className = 'message-avatar';
        messageAvatar.innerHTML = '<svg class="oc-icon" aria-hidden="true"><use href="#i-spark"/></svg>';
        messageDiv.appendChild(messageAvatar);

        // 创建消息内容包装器
        const messageContentWrapper = document.createElement('div');
        messageContentWrapper.className = 'message-content-wrapper';

        const messageContent = document.createElement('div');
        messageContent.className = 'message-content loading-message-content';
        
        // 创建文本和动画容器
        const textSpan = document.createElement('span');
        textSpan.textContent = content;
        
        // 创建旋转动画图标
        const loadingIcon = document.createElement('span');
        loadingIcon.className = 'loading-spinner-icon';
        loadingIcon.innerHTML = `
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
                <path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm0 18c-4.41 0-8-3.59-8-8s3.59-8 8-8 8 3.59 8 8-3.59 8-8 8z" fill="currentColor" opacity="0.2"/>
                <path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10c1.54 0 3-.36 4.28-1l-1.5-2.6C13.64 19.62 12.84 20 12 20c-4.41 0-8-3.59-8-8s3.59-8 8-8c.84 0 1.64.38 2.18 1l1.5-2.6C13 2.36 12.54 2 12 2z" fill="currentColor"/>
            </svg>
        `;
        
        messageContent.appendChild(textSpan);
        messageContent.appendChild(loadingIcon);
        messageContentWrapper.appendChild(messageContent);
        messageDiv.appendChild(messageContentWrapper);

        if (this.chatMessages) {
            this.chatMessages.appendChild(messageDiv);
            
            // 如果是第一条消息，移除居中样式
            const isFirstMessage = this.chatMessages.querySelectorAll('.message').length === 1;
            if (isFirstMessage && this.chatContainer) {
                this.chatContainer.classList.remove('centered');
            }
            
            this.scrollToBottom();
        }

        return messageDiv;
    }
    
    // 检查并设置居中样式
    checkAndSetCentered() {
        if (this.chatMessages && this.chatContainer) {
            const hasMessages = this.chatMessages.querySelectorAll('.message').length > 0;
            if (!hasMessages) {
                this.chatContainer.classList.add('centered');
            } else {
                this.chatContainer.classList.remove('centered');
            }
        }
    }

    // 滚动到底部
    scrollToBottom() {
        if (this.chatMessages) {
            this.chatMessages.scrollTop = this.chatMessages.scrollHeight;
        }
    }

    // 处理流式传输完成
    handleStreamComplete(assistantMessageElement, fullResponse) {
        if (!this.isIdentityCurrent()) return;
        if (assistantMessageElement) {
            assistantMessageElement.classList.remove('streaming');
            const messageContent = assistantMessageElement.querySelector('.message-content');
            if (messageContent) {
                messageContent.innerHTML = this.renderMarkdown(fullResponse);
                // 高亮代码块
                this.highlightCodeBlocks(messageContent);
            }
        }
        // 保存流式消息到历史记录
        if (fullResponse) {
            this.currentChatHistory.push({
                type: 'assistant',
                content: fullResponse,
                timestamp: new Date().toISOString()
            });
            // 保存当前会话，包含尚未切换过的新对话
            this.updateCurrentChatHistory();
            this.renderChatHistory();
        }
    }

    // 显示通知
    showNotification(message, type = 'info') {
        if (!this.isIdentityCurrent()) return;
        const notification = document.getElementById('notification');
        this.notification = notification;
        clearTimeout(this.notificationTimer);
        notification.className = 'notification ' + type;
        notification.textContent = message;
        this.notificationTimer = setTimeout(() => { notification.textContent = ''; }, type === 'error' ? 7000 : 4000);
    }

    // 处理文件选择
    handleFileSelect(event) {
        const file = event.target.files[0];
        if (file) {
            // 验证文件格式
            if (!this.validateFileType(file)) {
                this.showNotification('只支持上传 TXT、Markdown、PDF 或 DOCX 文件', 'error');
                this.fileInput.value = '';
                return;
            }
            this.uploadFile(file);
        }
    }

    // 验证文件类型
    validateFileType(file) {
        const fileName = file.name.toLowerCase();
        const allowedExtensions = ['.txt', '.md', '.pdf', '.docx'];
        return allowedExtensions.some(ext => fileName.endsWith(ext));
    }

    // 上传文件到知识库
    async uploadFile(file) {
        if (!this.isIdentityCurrent()) return;
        // 再次验证文件类型（双重保险）
        if (!this.validateFileType(file)) {
            this.showNotification('只支持上传 TXT、Markdown、PDF 或 DOCX 文件', 'error');
            return;
        }

        // 与后端保持一致，限制为 10MB。
        const maxSize = 10 * 1024 * 1024;
        if (file.size > maxSize) {
            this.showNotification('文件大小不能超过10MB', 'error');
            return;
        }

        // 锁定前端并显示上传遮罩层
        this.isStreaming = true;
        this.updateUI();
        this.showUploadOverlay(true, file.name);

        try {
            // 创建 FormData
            const formData = new FormData();
            formData.append('file', file);

            // 发送上传请求
            const response = await this.authFetch(`${this.apiBaseUrl}/upload`, {
                method: 'POST',
                credentials: 'same-origin',
                headers: this.getRequestHeaders(),
                body: formData
            });
            this.ensureAuthenticated(response);

            if (!response.ok) {
                throw new Error(`HTTP错误: ${response.status}`);
            }

            const data = await response.json();

            if ((data.code === 200 || data.message === 'success') && data.data) {
                // 在聊天界面显示上传成功消息
                const successMessage = `${file.name} 上传到知识库成功`;
                this.addMessage('assistant', successMessage, false, true);
            } else {
                throw new Error(data.message || '上传失败');
            }
        } catch (error) {
            console.error('文件上传失败:', error);
            this.showNotification('文件上传失败: ' + error.message, 'error');
        } finally {
            // 清空文件输入
            if (this.fileInput) {
                this.fileInput.value = '';
            }
            // 解锁前端
            this.isStreaming = false;
            this.showUploadOverlay(false);
            this.updateUI();
        }
    }

    createDiagnosisClient() {
        let storage;
        try { storage = localStorage; } catch (error) { /* Optional cache. */ }
        return new DiagnosisStream.DiagnosisClient({
            userId: this.currentUser.id,
            baseUrl: this.apiBaseUrl,
            storage,
            fetch: (url, options) => fetch(url, options),
            headers: () => this.getRequestHeaders(),
            isCurrent: () => this.isIdentityCurrent()
        });
    }

    // 恢复订阅只读取原任务；断开连接不会停止后台诊断。
    async resumePendingDiagnosis() {
        if (typeof DiagnosisStream === 'undefined' || !this.isIdentityCurrent()) return;
        this.diagnosisClient = this.createDiagnosisClient();
        const saved = this.diagnosisClient.state;
        if (!saved || saved.done) return;
        this.sessionId = saved.payload?.session_id || this.sessionId;
        const history = this.chatHistories.find(item => item.id === this.sessionId);
        this.currentChatHistory = history ? [...history.messages] : [];
        const element = this.addLoadingMessage('正在恢复后台诊断任务...');
        this.isStreaming = true;
        this.updateUI();
        try {
            await this.sendAIOpsRequest(element, true);
        } catch (error) {
            this.showDiagnosisError(element, error);
        } finally {
            this.isStreaming = false;
            this.updateUI();
        }
    }

    diagnosisPhase(event, progress) {
        if (event.stage === 'job_created') return '任务已接收，等待执行计划';
        if (event.stage === 'attempt_failed') return '本次尝试未完成，等待后台更新';
        if (event.type === 'plan') return event.message || '已生成执行计划';
        if (event.type === 'step_complete') return progress?.stepCount
            ? `本次已完成 ${progress.stepCount} 个排查步骤` : '已完成一个排查步骤';
        if (event.type === 'evidence') return progress?.queryCount
            ? `已收到 ${progress.queryCount} 项查询结果，正在分析` : '已收到查询结果，正在分析';
        if (event.type === 'report') return '报告已生成，正在确认任务结果';
        if (event.type === 'status') return event.message || '正在排查告警';
        return '正在排查告警';
    }

    showDiagnosisError(element, error) {
        // A terminal error can include a useful partial report, already rendered by onUpdate.
        if (!this.isIdentityCurrent() || error.name === 'AbortError' || this.diagnosisClient?.state?.done) return;
        const state = this.diagnosisClient?.state;
        const status = error.status ? `（HTTP ${error.status}）` : '';
        const content = element?.querySelector('.message-content');
        if (!content) return;
        content.classList.remove('loading-message-content');
        content.textContent = state?.diagnosisId
            ? `无法继续接收诊断进度${status}。请在任务详情中确认结果，无需重新提交。`
            : `无法确认诊断任务是否已创建${status}。请检查连接后重试，系统会复用本次请求。`;
        this.linkToJob(element, state?.diagnosisId);
    }

    // 先持久创建任务，再订阅可恢复的 SSE；首次创建结果不确定时复用幂等键。
    async sendAIOpsRequest(loadingMessageElement, resume = false) {
        const client = this.diagnosisClient || (this.diagnosisClient = this.createDiagnosisClient());
        const session = this.sessionId;
        const current = () => this.isIdentityCurrent() && this.sessionId === session;
        const placeholder = this.messageInput?.placeholder;
        let clock;
        client.onUpdate = (state, event) => {
            if (!current()) return;
            if (!state.done) {
                state.phase = this.diagnosisPhase(event, state.progress);
                this.updateAIOpsStreamContent(loadingMessageElement, state.phase, state);
                return;
            }
            const progress = state.progress;
            const details = this.diagnosisSteps(progress);
            const summary = this.diagnosisSummary(progress.diagnosisResult);
            const body = summary || DiagnosisStream.progressText({progress: {...progress, log: ''}}).trim();
            const heading = state.error ? '**诊断未完成，请核对执行记录。**' : '';
            const content = [heading, body].filter(Boolean).join('\n\n') || '诊断已结束，请查看任务详情。';
            const row = this.updateAIOpsMessage(loadingMessageElement, content, details, state.diagnosisId,
                summary ? progress.report : null);
            if (row && summary) this.explainDiagnosisIssues(row, state.diagnosisId, progress.diagnosisResult);
        };
        client.onRetry = delay => {
            if (!current()) return;
            const notice = client.state?.diagnosisId ? '进度连接中断，无需重新提交' : '正在确认任务是否已创建';
            this.updateAIOpsStreamContent(loadingMessageElement, `${notice}，${delay / 1000} 秒后自动重连`, client.state);
        };
        try {
            const pending = resume ? client.resume() : client.start({session_id: session});
            const active = client.state;
            if (active && !active.done) {
                // Persist the original start time alongside the SSE cursor for refresh and reconnect.
                if (!Number.isFinite(active.startedAt)) {
                    active.startedAt = Date.now();
                    client.save();
                }
                this.updateAIOpsStreamContent(loadingMessageElement,
                    active.phase || (resume ? '正在恢复诊断进度' : '正在提交诊断任务'), active);
                const elapsed = loadingMessageElement?.querySelector?.('.diagnosis-elapsed');
                if (elapsed) {
                    const tick = () => {
                        if (!current() || client.state?.done) return;
                        const seconds = Math.max(0, Math.floor((Date.now() - active.startedAt) / 1000));
                        elapsed.textContent = `已用 ${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
                        // The POST can succeed long before the first SSE event.
                        this.linkToJob(loadingMessageElement, client.state?.diagnosisId);
                    };
                    tick();
                    clock = setInterval(tick, 1000);
                }
            }
            // Keep the submit lock, but let people prepare a follow-up while the worker runs.
            if (this.messageInput) {
                this.messageInput.disabled = false;
                this.messageInput.placeholder = '可以先写下追问，诊断结束后再发送';
            }
            const state = await pending;
            if (state?.error) throw new Error(state.error);
        } catch (error) {
            if (error.status === 401) this.invalidateIdentity();
            throw error;
        } finally {
            if (clock != null) clearInterval(clock);
            if (this.messageInput) this.messageInput.placeholder = placeholder;
        }
    }

    diagnosisSteps(progress) {
        return (progress?.log || '').split('\n')
            .map(line => line.replace(/^#{1,6}\s+/, '').trim()).filter(Boolean);
    }

    // Preserve the disclosure and keyboard focus as new events arrive. Never render tool text as HTML.
    updateDiagnosisEvents(row, steps) {
        if (!steps?.length) return;
        const wrapper = row.querySelector('.message-content-wrapper');
        let details = wrapper.querySelector('.diagnosis-events');
        if (!details) {
            details = document.createElement('details');
            details.className = 'diagnosis-events';
            const toggle = document.createElement('summary');
            toggle.textContent = '查看执行记录';
            details.append(toggle, document.createElement('div'));
            wrapper.appendChild(details);
        }
        details.lastElementChild.textContent = steps.join('\n');
    }

    updateAIOpsStreamContent(messageElement, phase, state) {
        if (!this.isIdentityCurrent() || !messageElement) return;
        const content = messageElement.querySelector('.message-content');
        if (!content) return;
        messageElement.classList.add('aiops-message');
        let stage = content.querySelector('.diagnosis-phase');
        if (!stage) {
            stage = document.createElement('strong');
            stage.className = 'diagnosis-phase';
            stage.setAttribute('role', 'status');
            const elapsed = document.createElement('span');
            elapsed.className = 'diagnosis-elapsed';
            elapsed.setAttribute('role', 'timer');
            elapsed.setAttribute('aria-live', 'off');
            content.replaceChildren(stage, elapsed);
        }
        stage.textContent = phase;
        this.linkToJob(messageElement, state?.diagnosisId);
        this.updateDiagnosisEvents(messageElement, this.diagnosisSteps(state?.progress));
    }

    diagnosisSummary(result) {
        const labels = {
            diagnosed: '诊断结论待人工复核', insufficient_evidence: '证据不足',
            budget_exhausted: '诊断预算耗尽', dependency_failed: '诊断依赖失败',
            no_active_alerts: '当前范围无活跃告警'
        };
        if (result?.schema_version !== 1 || !Object.hasOwn(labels, result.outcome)) return '';
        // Treat model fields as text even when they contain Markdown links, HTML or headings.
        const clean = value => typeof value === 'string' ? value.replace(/\s+/g, ' ').trim()
            .replace(/[\\`*_{}\[\]()#+.!|<>~&-]/g, '\\$&') : '';
        const lines = ['## ' + labels[result.outcome], clean(result.summary)];
        const list = (title, values) => {
            if (!Array.isArray(values)) return;
            const items = [...new Set(values.map(clean).filter(Boolean))].slice(0, 3);
            if (items.length) lines.push('**' + title + '**\n' + items.map(text => '- ' + text).join('\n'));
        };
        if (Array.isArray(result.observations)) {
            list('关键观察', result.observations.filter(item =>
                Array.isArray(item?.evidence_refs) && item.evidence_refs.some(ref => typeof ref === 'string' && ref.trim())
            ).map(item => item.text));
        }
        list('待补证据', result.missing_evidence);
        list('诊断限制', result.limitations);
        list('建议检查', result.next_checks);
        return lines.filter(Boolean).join('\n\n');
    }

    async explainDiagnosisIssues(row, id, result) {
        const issues = Array.isArray(result.validation_issues) ? result.validation_issues : [];
        const note = document.createElement('p');
        note.className = 'diagnosis-validation';
        const content = row.querySelector('.message-content');
        if (issues.length) {
            note.textContent = `有 ${issues.length} 条校验提示，请在诊断详情中核对。`;
            content.appendChild(note);
        }
        if (!this.workspace?.api || !/^[a-zA-Z0-9_-]{1,64}$/.test(id) ||
            result.outcome === 'no_active_alerts') return;
        try {
            const job = await this.workspace.api('jobs/' + id);
            if (!this.isIdentityCurrent() || !content.isConnected || job.diagnosis_id !== id) return;
            const readings = OnCallWorkspace.scanReadings(job);
            if (readings.length) {
                const section = document.createElement('section');
                const heading = document.createElement('strong');
                heading.textContent = '诊断时的采样 · 近 15 分钟';
                const list = document.createElement('ul');
                for (const line of readings) {
                    const item = document.createElement('li');
                    item.textContent = line;
                    list.appendChild(item);
                }
                section.append(heading, list);
                content.querySelector('h2')?.after(section);
            }
            const demo = OnCallWorkspace.demoLogIssues({...job, diagnosis_result: result});
            if (!demo.length) return;
            const other = issues.length - demo.length;
            note.textContent = '演练日志仅供参考，未用于确认根因。' +
                (other > 0 ? `另有 ${other} 条校验提示，请在诊断详情中核对。` : '');
        } catch { /* Preserve the neutral warning if full evidence is unavailable. */ }
    }

    appendDiagnosisReport(row, report) {
        if (!row || typeof report !== 'string' || !report.trim()) return;
        const details = document.createElement('details');
        details.className = 'diagnosis-report';
        const toggle = document.createElement('summary');
        toggle.textContent = '查看完整诊断报告';
        const article = document.createElement('article');
        article.className = 'message-content';
        article.innerHTML = this.renderMarkdown(report);
        details.append(toggle, article);
        row.querySelector('.message-content-wrapper').appendChild(details);
    }

    updateAIOpsMessage(messageElement, response, details, diagnosisId = null, diagnosisReport = null) {
        if (!this.isIdentityCurrent()) return;
        const row = messageElement || this.addLoadingMessage('');
        const wrapper = row?.querySelector('.message-content-wrapper');
        const content = wrapper?.querySelector('.message-content');
        if (!content) return;
        row.classList.add('aiops-message');
        content.classList.remove('loading-message-content');
        content.innerHTML = this.renderMarkdown(response);
        this.highlightCodeBlocks(content);
        this.linkToJob(row, diagnosisId);
        this.updateDiagnosisEvents(row, details);
        // Keep the stable link and execution log above a potentially long report.
        wrapper.appendChild(content);
        this.appendDiagnosisReport(row, diagnosisReport);
        if (!diagnosisId || !this.currentChatHistory.some(item => item.diagnosisId === diagnosisId)) {
            this.currentChatHistory.push({
                type: 'assistant', content: response, diagnosisId, diagnosisReport,
                timestamp: new Date().toISOString()
            });
        }
        this.updateCurrentChatHistory();
        if (this.chatMessages) this.chatMessages.scrollTop = 0;
        return row;
    }

    addAIOpsMessage(response, details) {
        return this.updateAIOpsMessage(null, response, details);
    }

    // HTML转义
    escapeHtml(text) {
        const div = document.createElement('div');
        div.textContent = text;
        return div.innerHTML;
    }

    // 触发智能运维（点击智能运维按钮时直接调用）
    async triggerAIOps() {
        if (!this.isIdentityCurrent()) return;
        this.workspace?.navigate('assistant');
        if (this.isStreaming) {
            this.showNotification('请等待当前操作完成', 'warning');
            return;
        }

        // 新建对话
        this.newChat(true);
        
        // 添加"分析中..."的消息（带旋转动画）
        const loadingMessage = this.addLoadingMessage('正在提交诊断任务');
        this.currentAIOpsMessage = loadingMessage; // 保存消息引用用于后续更新
        
        // 设置发送状态
        this.isStreaming = true;
        this.updateUI();

        try {
            await this.sendAIOpsRequest(loadingMessage);
        } catch (error) {
            this.showDiagnosisError(loadingMessage, error);
        } finally {
            this.isStreaming = false;
            this.currentAIOpsMessage = null;
            this.updateUI();
        }
    }

    // 显示/隐藏上传遮罩层
    showUploadOverlay(show, fileName = '') {
        if (this.loadingOverlay) {
            if (show) {
                this.loadingOverlay.style.display = 'flex';
                // 更新文字为上传中
                const loadingText = this.loadingOverlay.querySelector('.loading-text');
                const loadingSubtext = this.loadingOverlay.querySelector('.loading-subtext');
                if (loadingText) loadingText.textContent = '正在上传文件...';
                if (loadingSubtext) loadingSubtext.textContent = fileName ? `上传: ${fileName}` : '请稍候';
                // 防止页面滚动
                document.body.style.overflow = 'hidden';
            } else {
                this.loadingOverlay.style.display = 'none';
                // 恢复页面滚动
                document.body.style.overflow = '';
            }
        }
    }
}

// 初始化应用
document.addEventListener('DOMContentLoaded', async () => {
    try {
        let initialIdentity;
        try { initialIdentity = localStorage.getItem('aiOnCallAuthState'); } catch (error) { /* Optional cache. */ }
        const response = await fetch('/api/auth/me', { credentials: 'same-origin' });
        if (!response.ok) {
            window.location.replace('/login');
            return;
        }
        const currentUser = await response.json();
        currentUser.restricted = response.headers?.get?.('X-OnCall-Scope') === 'team';
        try {
            if (initialIdentity !== localStorage.getItem('aiOnCallAuthState')) {
                window.location.replace('/login');
                return;
            }
        } catch (error) { /* Optional cache. */ }
        new AIOnCallApp(currentUser);
    } catch (error) {
        console.error('读取登录状态失败:', error);
        window.location.replace('/login');
    }
});
