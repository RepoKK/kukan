// Talks to the browser's passkey dialog for the login page and the passkey list.
// WebAuthn works with ArrayBuffers and the server with base64url. The browsers'
// own converters (parseRequestOptionsFromJSON, toJSON) are missing on older phones.
(() => {
    const toBytes = (text) => Uint8Array.from(
        atob(text.replace(/-/g, '+').replace(/_/g, '/')), (c) => c.charCodeAt(0));
    const toText = (buffer) => btoa(String.fromCharCode(...new Uint8Array(buffer)))
        .replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');

    class Refused extends Error {}

    async function post(url, data) {
        const response = await fetch(url, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': document.querySelector('[name=csrfmiddlewaretoken]').value,
            },
            body: JSON.stringify(data),
        });
        const isJson = (response.headers.get('Content-Type') || '').startsWith('application/json');
        if (!isJson) throw new Refused('ページを再読み込みしてから、もう一度お試しください。');
        const answer = await response.json();
        if (!response.ok) throw new Refused(answer.error);
        return answer;
    }

    function explain(error) {
        if (error instanceof Refused) return error.message;
        if (error.name === 'NotAllowedError') return 'キャンセルされたか、時間切れになりました。';
        if (error.name === 'InvalidStateError') return 'この端末のパスキーは登録済みです。';
        return `パスキーを使えませんでした（${error.name}）。`;
    }

    const ids = (list) => (list || []).map((item) => ({ ...item, id: toBytes(item.id) }));

    async function logIn(urls) {
        const options = await post(urls.begin, {});
        const credential = await navigator.credentials.get({ publicKey: {
            ...options,
            challenge: toBytes(options.challenge),
            allowCredentials: ids(options.allowCredentials),
        } });
        const { clientDataJSON, authenticatorData, signature, userHandle } = credential.response;
        return post(urls.finish, {
            next: new URLSearchParams(location.search).get('next') || '',
            credential: {
                id: credential.id,
                rawId: toText(credential.rawId),
                type: credential.type,
                response: {
                    clientDataJSON: toText(clientDataJSON),
                    authenticatorData: toText(authenticatorData),
                    signature: toText(signature),
                    userHandle: userHandle ? toText(userHandle) : null,
                },
            },
        });
    }

    async function add(urls, form) {
        const options = await post(urls.begin, { password: form.password.value });
        const credential = await navigator.credentials.create({ publicKey: {
            ...options,
            challenge: toBytes(options.challenge),
            user: { ...options.user, id: toBytes(options.user.id) },
            excludeCredentials: ids(options.excludeCredentials),
        } });
        const { clientDataJSON, attestationObject } = credential.response;
        return post(urls.finish, {
            name: form.elements.name.value,
            credential: {
                id: credential.id,
                rawId: toText(credential.rawId),
                type: credential.type,
                response: {
                    clientDataJSON: toText(clientDataJSON),
                    attestationObject: toText(attestationObject),
                },
            },
        });
    }

    function deviceName() {
        const names = [[/iPhone/, 'iPhone'], [/iPad/, 'iPad'], [/Android/, 'Android'],
                       [/Windows/, 'Windows'], [/Mac/, 'Mac']];
        const found = names.find(([pattern]) => pattern.test(navigator.userAgent));
        return found ? found[1] : '';
    }

    document.addEventListener('DOMContentLoaded', () => {
        const box = document.querySelector('[data-passkey]');
        if (!box) return;
        if (!window.PublicKeyCredential) {
            box.querySelectorAll('[data-passkey-unsupported]').forEach((item) => { item.hidden = false; });
            return;
        }
        const main = box.querySelector('[data-passkey-main]');
        const message = box.querySelector('[data-passkey-error]');
        const button = box.querySelector('[data-passkey-button]');
        const urls = { begin: box.dataset.begin, finish: box.dataset.finish };
        const form = main.closest('form') || main.querySelector('form');
        main.hidden = false;

        async function run(action) {
            message.hidden = true;
            button.disabled = true;
            button.classList.add('is-loading');
            try {
                location.assign((await action()).url);
            } catch (error) {
                message.textContent = explain(error);
                message.hidden = false;
                button.disabled = false;
                button.classList.remove('is-loading');
            }
        }

        if (box.dataset.passkey === 'login') {
            button.addEventListener('click', () => run(() => logIn(urls)));
        } else {
            form.elements.name.value = deviceName();
            form.addEventListener('submit', (event) => {
                event.preventDefault();
                run(() => add(urls, form));
            });
        }
    });
})();
