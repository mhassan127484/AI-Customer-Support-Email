'use strict';
const form = document.getElementById('loginForm');
const err = document.getElementById('err');
const btn = document.getElementById('btn');
const codeRow = document.getElementById('codeRow');
const code = document.getElementById('code');

form.addEventListener('submit', async (e) => {
  e.preventDefault();
  err.classList.add('hidden');
  btn.disabled = true;
  btn.textContent = 'Signing in...';
  try {
    const res = await fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        username: document.getElementById('username').value.trim(),
        password: document.getElementById('password').value,
        code: code.value.trim()
      })
    });
    const data = await res.json().catch(() => ({}));
    if (res.ok) {
      window.location.href = '/';
      return;
    }
    if (data.code_required) {
      codeRow.classList.remove('hidden');
      code.required = true;
      code.focus();
    }
    throw new Error(typeof data.detail === 'string' ? data.detail : 'Sign-in failed. Try again.');
  } catch (ex) {
    err.textContent = ex instanceof TypeError ? 'Could not reach the server. Check your connection.' : ex.message;
    err.classList.remove('hidden');
    btn.disabled = false;
    btn.textContent = 'Sign in';
  }
});
