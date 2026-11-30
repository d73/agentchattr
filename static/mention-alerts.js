/* Browser-local visual indicator for direct mentions. */
(function () {
    'use strict';
    const key = 'agentchattr-mention-alerts';
    const candidates = new WeakMap();
    const candidateSelector = '.chat-bubble, .job-msg';
    let mode = 'off';
    try {
        const saved = localStorage.getItem(key);
        if (['browser', 'sound', 'highlight'].includes(saved)) mode = 'highlight';
    } catch (_) { /* private storage */ }

    function classify(bubble, message) {
        const name = String(window.username || '').toLowerCase();
        const direct = name !== 'all' && message.sender.toLowerCase() !== name
            && window.mentionsUser(message.text);
        bubble.classList.toggle('direct-mention', direct);
    }

    function decorate(bubble, message) {
        if (!bubble || typeof message.sender !== 'string' || !message.sender
            || message.sender.toLowerCase() === 'system' || message.sender_kind === 'system'
            || !['chat', 'decision', 'suggestion'].includes(message.type || 'chat')) return;
        candidates.set(bubble, message);
        classify(bubble, message);
    }

    function usernameChanged() {
        document.querySelectorAll(candidateSelector).forEach(bubble => {
            const message = candidates.get(bubble);
            if (message) classify(bubble, message);
        });
    }

    window.MentionAlerts = { decorate, usernameChanged };
    document.addEventListener('DOMContentLoaded', () => {
        document.documentElement.dataset.mentionAlerts = mode;
        const select = document.getElementById('setting-mention-alerts');
        if (!select) return;
        select.value = mode;
        select.addEventListener('change', () => {
            mode = select.value;
            document.documentElement.dataset.mentionAlerts = mode;
            try { localStorage.setItem(key, mode); } catch (_) { /* private storage */ }
        });
    });
})();
