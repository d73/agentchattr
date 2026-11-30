/* Browser-local visual indicator for direct mentions. */
(function () {
    'use strict';
    const key = 'agentchattr-mention-alerts';
    const candidates = new WeakMap();
    const candidateSelector = '.chat-bubble, .job-msg';
    const label = 'Directly mentions you';
    let mode = 'off';
    try {
        const saved = localStorage.getItem(key);
        if (['browser', 'sound', 'highlight'].includes(saved)) mode = 'highlight';
    } catch (_) { /* private storage */ }

    function applyMode() {
        document.documentElement.dataset.mentionAlerts = mode;
        const choice = document.querySelector(`input[name="mention-alerts"][value="${mode}"]`);
        if (choice) choice.checked = true;
    }

    function classify(bubble, candidate) {
        const { header, message } = candidate;
        const name = String(window.username || '').toLowerCase();
        const direct = name !== 'all' && message.sender.toLowerCase() !== name
            && window.mentionsUser(message.text);
        bubble.classList.toggle('direct-mention', direct);
        if (direct && !candidate.badge) {
            const badge = document.createElement('span');
            badge.className = 'direct-mention-badge';
            badge.textContent = '@';
            badge.title = label;
            badge.setAttribute('role', 'img');
            badge.setAttribute('aria-label', label);
            header.appendChild(badge);
            candidate.badge = badge;
        } else if (!direct && candidate.badge) {
            candidate.badge.remove();
            candidate.badge = null;
        }
    }

    function decorate(bubble, header, message) {
        if (!bubble || !header || typeof message.sender !== 'string' || !message.sender
            || message.sender.toLowerCase() === 'system' || message.sender_kind === 'system'
            || !['chat', 'decision', 'suggestion'].includes(message.type || 'chat')) return;
        const candidate = { header, message, badge: null };
        candidates.set(bubble, candidate);
        classify(bubble, candidate);
    }

    function usernameChanged() {
        document.querySelectorAll(candidateSelector).forEach(bubble => {
            const candidate = candidates.get(bubble);
            if (candidate) classify(bubble, candidate);
        });
    }

    window.MentionAlerts = { decorate, usernameChanged };
    document.addEventListener('DOMContentLoaded', () => {
        document.querySelectorAll('input[name="mention-alerts"]').forEach(choice => {
            choice.addEventListener('change', () => {
                mode = choice.value;
                try { localStorage.setItem(key, mode); } catch (_) { /* private storage */ }
                applyMode();
            });
        });
        applyMode();
    });
})();
