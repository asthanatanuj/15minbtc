'use strict';
const form = document.getElementById('login');
const password = document.getElementById('password');
document.getElementById('show').addEventListener('click', event => {
  const show = password.type === 'password';
  password.type = show ? 'text' : 'password';
  event.target.textContent = show ? 'Hide' : 'Show';
  event.target.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
});
form.addEventListener('submit', async event => {
  event.preventDefault();
  const button = form.querySelector('[type=submit]');
  const error = document.getElementById('error');
  button.disabled = true; error.textContent = '';
  try {
    const response = await fetch('/api/login', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({username:form.username.value, password:password.value}), signal:AbortSignal.timeout(15000)});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'Unable to sign in.');
    password.value = ''; window.location.replace('/' + window.location.hash);
  } catch (exc) { error.textContent = exc.name === 'TimeoutError' ? 'Connection timed out. Please try again.' : exc instanceof TypeError ? 'Could not connect to your workspace. Please try again.' : exc.message; }
  finally { button.disabled = false; }
});
