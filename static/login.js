(() => {
    // Remove the legacy browser-stored machine credential from earlier versions.
    try { sessionStorage.removeItem('aiOnCallApiKey'); } catch { /* Storage is optional. */ }

    const form = document.getElementById('loginForm');
    const username = document.getElementById('username');
    const password = document.getElementById('password');
    const remember = document.getElementById('remember');
    const error = document.getElementById('loginError');
    const button = document.getElementById('loginButton');
    const toggle = document.getElementById('togglePassword');

    const showError = (message) => {
        error.textContent = message || '';
        if (message) form.setAttribute('aria-describedby', 'loginError');
        else form.removeAttribute('aria-describedby');
    };

    if (window.location.search && new URLSearchParams(window.location.search).get('sso') === 'failed') {
        showError('企业登录失败或已过期，请重新登录或联系管理员。');
        history.replaceState(null, '', '/login');
    }
    fetch('/api/auth/sso', {cache: 'no-store', credentials: 'same-origin'})
        .then(r => r.ok ? r.json() : null)
        .then(data => {
            const sso = document.getElementById('ssoLogin');
            if (sso) sso.hidden = !data?.enabled;
        })
        .catch(() => {});

    const setLoading = (loading) => {
        button.disabled = loading;
        form.setAttribute('aria-busy', String(loading));
        button.querySelector('span').textContent = loading ? '正在验证…' : '登录工作台';
    };

    form.addEventListener('input', () => { if (error.textContent) showError(''); });
    toggle.addEventListener('click', () => {
        const visible = password.type === 'text';
        password.type = visible ? 'password' : 'text';
        toggle.setAttribute('aria-label', visible ? '显示密码' : '隐藏密码');
    });

    form.addEventListener('submit', async (event) => {
        event.preventDefault();
        if (button.disabled) return;
        showError('');
        if (!username.value.trim() || !password.value) {
            showError(!username.value.trim() ? '请输入账号' : '请输入密码');
            (!username.value.trim() ? username : password).focus();
            return;
        }

        setLoading(true);
        try {
            const response = await fetch('/api/auth/login', {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    username: username.value.trim(),
                    password: password.value,
                    remember: remember.checked
                })
            });
            if (response.ok) {
                const payload = await response.json();
                try {
                    localStorage.setItem('aiOnCallAuthState', JSON.stringify({
                        userId: payload.user.id,
                        version: `${Date.now()}-${Math.random()}`
                    }));
                } catch (storageError) { /* Login remains available when storage is disabled. */ }
                window.location.replace('/');
                return;
            }
            if (response.status === 429) {
                showError('尝试次数过多，请稍后再试');
                return;
            }
            const payload = await response.json().catch(() => ({}));
            if (response.status >= 500) {
                showError('认证服务暂时不可用，请稍后重试。');
            } else {
                showError(typeof payload.detail === 'string' ? payload.detail : '登录失败，请检查账号和密码。');
                password.focus();
            }
        } catch (requestError) {
            showError('无法连接认证服务，请检查网络后重试。');
        } finally {
            setLoading(false);
        }
    });

    fetch('/api/auth/me', { credentials: 'same-origin' })
        .then((response) => {
            if (response.ok) window.location.replace('/');
        })
        .catch(() => {});
})();
