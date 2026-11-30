// Run with: node --test tests/browser/mention_alerts.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const root = path.join(__dirname, '../..');
const source = fs.readFileSync(path.join(root, 'static/mention-alerts.js'), 'utf8');
const chat = fs.readFileSync(path.join(root, 'static/chat.js'), 'utf8');
const matcherStart = chat.indexOf('function mentionsUser(text) {');
const matcher = chat.slice(matcherStart, chat.indexOf('\nfunction ', matcherStart + 1));

function setup(saved, username = 'Derek') {
    const writes = [];
    const bubbles = [];
    const events = {};
    const choices = ['off', 'highlight'].map(value => ({
        value, checked: false, addEventListener(type, fn) { this[type] = fn; },
    }));
    const window = { username };
    const document = {
        documentElement: { dataset: {} },
        addEventListener: (type, fn) => { events[type] = fn; },
        querySelector: selector => choices.find(choice => selector.endsWith(`[value="${choice.value}"]`)),
        querySelectorAll: selector => selector.startsWith('input') ? choices : bubbles,
        createElement: () => ({ setAttribute(name, value) { this[name] = value; } }),
    };
    const context = vm.createContext({ window, document, username, localStorage: {
        getItem: () => saved,
        setItem: (key, value) => writes.push([key, value]),
    } });
    vm.runInContext(matcher + source, context);
    events.DOMContentLoaded();
    const api = window.MentionAlerts;
    return {
        choices,
        writes,
        mode: () => document.documentElement.dataset.mentionAlerts,
        rename(name) {
            context.username = window.username = name;
            api.usernameChanged();
        },
        bubble(message) {
            const bubble = { classList: { toggle: (_, on) => { bubble.direct = on; } } };
            const header = {
                badge: null,
                appendChild(badge) {
                    this.badge = badge;
                    badge.remove = () => { this.badge = null; };
                },
            };
            bubbles.push(bubble);
            api.decorate(bubble, header, { sender: 'Claude', type: 'chat', ...message });
            return { bubble, header };
        },
    };
}

test('loads legacy and current modes without writing and persists only new choices', () => {
    for (const [stored, mode] of [
        ['browser', 'highlight'], ['sound', 'highlight'], ['highlight', 'highlight'],
        ['off', 'off'], [null, 'off'], ['unknown', 'off'],
    ]) {
        const state = setup(stored);
        assert.equal(state.mode(), mode);
        assert.equal(state.choices.find(choice => choice.value === mode).checked, true);
        assert.deepEqual(state.writes, []);
        state.choices[0].change();
        state.choices[1].change();
        assert.equal(state.mode(), 'highlight');
        assert.deepEqual(state.writes, [
            ['agentchattr-mention-alerts', 'off'], ['agentchattr-mention-alerts', 'highlight'],
        ]);
    }
});

test('matches complete direct mentions from others using shared matching', () => {
    const state = setup('off');
    for (const message of [
        { text: 'Hello, @DEREK!' }, { text: '(@Derek)', type: undefined }, { text: '@Derek', type: 'decision' },
    ]) {
        const { bubble, header } = state.bubble(message);
        assert.equal(bubble.direct, true);
        assert.equal(header.badge.textContent, '@');
        assert.equal(header.badge.title, 'Directly mentions you');
        assert.equal(header.badge['aria-label'], 'Directly mentions you');
    }
    for (const message of [
        ...['@Derek2', '@Derek-1', '@Derek_more', 'mail@Derek', '@@Derek', '@all'].map(text => ({ text })),
        { text: '@Derek', sender: 'DEREK' }, { text: '@Derek', sender: 'system' },
        { text: '@Derek', sender_kind: 'system', type: 'decision' }, { text: '@Derek', type: 'join' },
    ]) {
        const { bubble, header } = state.bubble(message);
        assert.ok(!bubble.direct, JSON.stringify(message));
        assert.equal(header.badge, null);
    }
    assert.equal(setup('highlight', 'all').bubble({ text: '@all' }).bubble.direct, false);
});

test('reclassifies mounted bubbles when the room username changes', () => {
    const state = setup('highlight', 'Derek');
    const previous = state.bubble({ text: '@Derek check this' });
    const current = state.bubble({ text: '@José check this' });
    state.rename('José');
    assert.equal(previous.bubble.direct, false);
    assert.equal(previous.header.badge, null);
    assert.equal(current.bubble.direct, true);
    assert.equal(current.header.badge.textContent, '@');
});
