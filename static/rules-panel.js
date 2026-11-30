// rules-panel.js -- Rules sidebar panel: render, CRUD, drag/drop, badges
// Extracted from chat.js PR 5.  Reads shared state via window.* bridges.

'use strict';

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const RULE_MAX_CHARS = 160;
const RULE_REASON_MAX_CHARS = 240;
const RULE_ROLE_LIMIT = 20;
const RULE_ROLE_LINE_BREAK = /[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/;

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function autoGrowTextarea(el) {
    el.style.height = 'auto';
    el.style.height = el.scrollHeight + 'px';
}

function setupCharCounter(textareaId, counterId) {
    const ta = document.getElementById(textareaId);
    const counter = document.getElementById(counterId);
    if (!ta || !counter) return;

    function update() {
        autoGrowTextarea(ta);
        const len = ta.value.length;
        counter.textContent = `${len}/${RULE_MAX_CHARS}`;
        counter.classList.toggle('over', len >= RULE_MAX_CHARS);
    }
    ta.addEventListener('input', update);
    update();
}

// ---------------------------------------------------------------------------
// Setup
// ---------------------------------------------------------------------------

function setupRuleForm() {
    // Form is now inline via showCreateRule(), no persistent elements to set up
}

// ---------------------------------------------------------------------------
// State (local to rules-panel)
// ---------------------------------------------------------------------------

let _expandedRulesGroupKey = null;
let _draggedRuleId = null;
let _seenRuleIds = new Set();
let _ruleRosterRoles = new Map();

function refreshRuleRoster(agents, status) {
    const next = new Map(Object.keys(agents)
        .map(name => [name, status ? status[name]?.role : _ruleRosterRoles.get(name)])
        .filter(([, role]) => role?.trim()));
    const changed = next.size !== _ruleRosterRoles.size
        || [...next].some(([name, role]) => _ruleRosterRoles.get(name) !== role);
    _ruleRosterRoles = next;
    if (changed && !document.getElementById('rules-panel').classList.contains('hidden')) {
        renderRulesPanel();
    }
}

function ruleRoleKey(role) {
    return role.trim().toLowerCase();
}

function knownRuleRoles() {
    const names = new Map();
    const add = role => {
        const key = ruleRoleKey(role);
        if (key && key !== 'all' && !names.has(key)) names.set(key, role.trim());
    };
    for (const rule of window.rules) (rule.roles || []).forEach(add);
    for (const role of _ruleRosterRoles.values()) add(role);
    return [...names.values()].sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }));
}

// ---------------------------------------------------------------------------
// Core
// ---------------------------------------------------------------------------

function handleRuleEvent(action, rule) {
    const rules = window.rules;
    if (action === 'propose') {
        rules.push(rule);
    } else if (['activate', 'deactivate', 'edit', 'approve'].includes(action)) {
        const idx = rules.findIndex(r => r.id === rule.id);
        if (idx >= 0) rules[idx] = rule;
        if (action === 'edit') {
            document.querySelectorAll('.rule-card.editing').forEach(card => {
                if (card.dataset.id === String(rule.id)) cancelRuleEdit(card);
            });
        }
    } else if (action === 'delete') {
        window.rules = rules.filter(r => r.id !== rule.id);
        _seenRuleIds.delete(rule.id);
    }
    renderRulesPanel();
    updateRulesBadge();
}

function toggleRulesPanel() {
    if (!document.getElementById('rules-panel').classList.contains('hidden')) {
        window.closeSidePanel('rules');
        return;
    }
    window._preserveScroll(() => {
        _expandedRulesGroupKey = null;
        window.setSidePanelOpen('rules', true);
        for (const rule of window.rules) {
            if (rule.status === 'proposed' || rule.status === 'draft') _seenRuleIds.add(rule.id);
        }
        updateRulesBadge();
        renderRulesPanel();
    });
}

async function remindAgents() {
    const button = document.querySelector('.rules-remind-btn');
    const status = document.getElementById('rules-remind-status');
    button.disabled = true;
    status.textContent = '';
    try {
        const response = await fetch('/api/rules/remind', {
            method: 'POST',
            headers: { 'X-Session-Token': window.SESSION_TOKEN },
        });
        if (!response.ok) throw new Error('Could not queue rule reminder');
        button.classList.add('confirmed');
        status.textContent = 'Reminder queued for the next trigger.';
        setTimeout(() => {
            button.classList.remove('confirmed');
            button.disabled = false;
        }, 2500);
    } catch (error) {
        console.error('remind failed', error);
        status.textContent = 'Could not queue rule reminder.';
        button.disabled = false;
    }
}

// ---------------------------------------------------------------------------
// Render
// ---------------------------------------------------------------------------

function setRulesGroupExpanded(header, expanded) {
    const items = header.nextElementSibling;
    header.setAttribute('aria-expanded', String(expanded));
    header.classList.toggle('collapsed', !expanded);
    items.classList.toggle('collapsed', !expanded);
    items.inert = !expanded;
}

function renderRulesPanel() {
    const rules = window.rules;
    const list = document.getElementById('rules-list');
    if (!list) return;

    // Preserve in-progress create form across re-renders
    const activeForm = list.querySelector('.job-create-form');
    const openEditors = [...list.querySelectorAll('.rule-edit-area')].map(editor => ({
        editor, id: editor.parentElement.dataset.id, role: editor.parentElement.dataset.roleGroup,
        text: editor.parentElement.dataset.ruleText, roles: editor.parentElement.dataset.ruleRoles,
    }));
    const focusedEditor = openEditors.find(({ editor }) => editor.contains(document.activeElement));
    const editFocus = focusedEditor && document.activeElement;
    let savedForm = null, savedFocusSelector = null, savedSelStart = 0, savedSelEnd = 0;
    if (activeForm) {
        const focused = document.activeElement;
        if (focused && activeForm.contains(focused)) {
            savedFocusSelector = focused.tagName.toLowerCase() + (focused.className ? '.' + focused.className.split(' ')[0] : '');
            savedSelStart = focused.selectionStart || 0;
            savedSelEnd = focused.selectionEnd || 0;
        }
        savedForm = activeForm.parentNode.removeChild(activeForm);
    }
    list.innerHTML = '';

    const normalize = (s) => s === 'proposed' ? 'draft' : (s === 'approved' ? 'active' : (s || 'draft'));
    // Filter out pending rules — they only exist as proposal cards in the timeline
    const panelRules = rules.filter(r => r.status !== 'pending');
    // The MCP rules list numbers active rules in store order, before role grouping.
    const activeNumbers = new Map();
    for (const rule of panelRules) {
        if (rule.status === 'active') activeNumbers.set(rule.id, activeNumbers.size + 1);
    }
    const activeCount = panelRules.filter(r => normalize(r.status) === 'active').length;

    // Update header counter
    const counter = document.getElementById('rules-counter');
    if (counter) counter.textContent = `${activeCount} active`;

    if (panelRules.length === 0) {
        const ghost = document.createElement('div');
        ghost.className = 'sb-ghost-card';
        ghost.innerHTML = `
            <div class="sb-ghost-title">No rules yet</div>
            <div class="sb-ghost-meta">Tell your agents how to work</div>
        `;
        ghost.onclick = () => showCreateRule();
        list.appendChild(ghost);
    }

    const drafts = { key: 'draft', label: 'DRAFTS', items: [] };
    const archive = { key: 'archived', label: 'ARCHIVE', items: [] };
    const activeGroups = new Map(['All', ...knownRuleRoles()].map(role => [
        ruleRoleKey(role), { key: 'active', label: role, items: [] },
    ]));
    for (const r of panelRules) {
        const status = normalize(r.status);
        if (status === 'active') {
            const keys = new Set((r.roles || []).map(ruleRoleKey).filter(key => activeGroups.has(key)));
            if (!keys.size) keys.add('all');
            for (const key of keys) activeGroups.get(key).items.push(r);
        } else {
            (status === 'draft' ? drafts : archive).items.push(r);
        }
    }

    for (const group of [drafts, ...activeGroups.values(), archive]) {
        group.items.sort((a, b) => b.id - a.id);

        const accordionKey = group.key === 'active' ? `active:${ruleRoleKey(group.label)}` : group.key;
        const itemsId = `rules-group-items-${encodeURIComponent(accordionKey)}`;

        const header = document.createElement('button');
        header.type = 'button';
        header.className = 'rules-group-header ' + group.key;
        header.setAttribute('aria-controls', itemsId);
        const isEmpty = group.items.length === 0;
        if (group.key === 'active') {
            const divider = document.createElement('span');
            divider.className = 'rule-heading-divider';
            divider.textContent = '|';
            const role = document.createElement('span');
            role.className = 'rule-heading-role';
            role.title = role.textContent = group.label;
            header.append('ACTIVE', divider, role);
            if (!isEmpty) {
                const count = document.createElement('span');
                count.textContent = `(${group.items.length})`;
                header.append(count);
            }
        } else {
            header.textContent = isEmpty ? group.label : `${group.label} (${group.items.length})`;
        }
        if (isEmpty) header.classList.add('empty-group');
        header.onclick = () => {
            const expanded = _expandedRulesGroupKey !== accordionKey;
            const previous = list.querySelector('.rules-group-header[aria-expanded="true"]');
            if (previous) setRulesGroupExpanded(previous, false);
            if (expanded) setRulesGroupExpanded(header, true);
            _expandedRulesGroupKey = expanded ? accordionKey : null;
        };

        // Drop target: drag a rule card onto this header to change its status
        header.addEventListener('dragover', (e) => {
            if (!_draggedRuleId) return;
            e.preventDefault();
            header.classList.add('drop-target');
        });
        header.addEventListener('dragleave', () => {
            header.classList.remove('drop-target');
        });
        header.addEventListener('drop', (e) => {
            e.preventDefault();
            header.classList.remove('drop-target');
            if (!_draggedRuleId) return;
            const id = _draggedRuleId;
            const d = rules.find(r => r.id === id);
            if (!d) return;
            const currentStatus = normalize(d.status);
            if (currentStatus === group.key) return;
            if (group.key === 'active') {
                window.ws.send(JSON.stringify({ type: 'rule_activate', id }));
            } else if (group.key === 'draft') {
                window.ws.send(JSON.stringify({ type: 'rule_make_draft', id }));
            } else {
                window.ws.send(JSON.stringify({ type: 'rule_deactivate', id }));
            }
        });

        list.appendChild(header);

        const itemsContainer = document.createElement('div');
        itemsContainer.id = itemsId;
        itemsContainer.className = 'rules-group-items';
        const itemsInner = document.createElement('div');
        itemsInner.className = 'rules-group-items-inner';

        for (const d of group.items) {
            const card = document.createElement('div');
            card.className = 'rule-card';
            card.dataset.id = d.id;
            card.draggable = true;
            card.dataset.roleGroup = group.label;
            card.dataset.ruleText = d.text || '';
            card.dataset.ruleRoles = JSON.stringify(d.roles || []);
            card.onclick = () => editRule(card, d);

            card.addEventListener('dragstart', (e) => {
                _draggedRuleId = d.id;
                card.classList.add('dragging');
                e.dataTransfer.effectAllowed = 'move';
            });
            card.addEventListener('dragend', () => {
                _draggedRuleId = null;
                card.classList.remove('dragging');
            });

            const displayStatus = normalize(d.status);
            card.innerHTML = `
                <div class="rule-card-header">
                    <span class="rule-status-dot ${displayStatus}"></span>
                    <div class="rule-text">${window.escapeHtml(d.text || d.decision || '')}</div>
                </div>
            `;
            const activeNumber = activeNumbers.get(d.id);
            if (activeNumber !== undefined) {
                const prefix = document.createElement('span');
                prefix.className = 'rule-id-prefix';
                prefix.title = `Rule ID #${d.id}`;
                prefix.textContent = `${activeNumber}. `;
                card.querySelector('.rule-text').prepend(prefix);
            }
            if (d.roles?.length && (group.key !== 'active' || d.roles.length > 1)) {
                const chips = document.createElement('div');
                chips.className = 'rule-card-roles';
                for (const role of d.roles) {
                    const chip = document.createElement('span');
                    chip.className = 'rule-role-chip';
                    chip.title = chip.textContent = role;
                    chips.append(chip);
                }
                card.append(chips);
            }
            const savedEdit = openEditors.find(item => item.id === card.dataset.id
                && item.role === card.dataset.roleGroup && item.text === card.dataset.ruleText
                && item.roles === card.dataset.ruleRoles);
            if (savedEdit) {
                card.classList.add('editing');
                card.append(savedEdit.editor);
                savedEdit.editor.querySelector('.rule-role-editor').dispatchEvent(new Event('roles-refresh'));
            }
            itemsInner.appendChild(card);
        }

        // Trash zone for archived rules — same style as Jobs
        if (group.key === 'archived' && group.items.length > 0) {
            const trashZone = document.createElement('div');
            trashZone.className = 'archive-trash-zone visible';
            trashZone.innerHTML = `<svg width="16" height="16" viewBox="0 0 16 16" fill="none"><path d="M3 4h10M6 4V3h4v1M5 4v8.5h6V4" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg><span class="archive-trash-hint">Drag here to delete</span>`;

            trashZone.addEventListener('dragover', (e) => { e.preventDefault(); e.dataTransfer.dropEffect = 'move'; trashZone.classList.add('hover'); });
            trashZone.addEventListener('dragleave', () => { trashZone.classList.remove('hover'); });
            trashZone.addEventListener('drop', async (e) => {
                e.preventDefault();
                trashZone.classList.remove('hover');
                if (!_draggedRuleId) return;
                const id = _draggedRuleId;
                const d = rules.find(r => r.id === id);
                if (!d) return;
                trashZone.classList.add('chomping');
                window.ws.send(JSON.stringify({ type: 'rule_delete', id }));
                setTimeout(() => trashZone.classList.remove('chomping'), 500);
            });

            itemsInner.appendChild(trashZone);
        }

        itemsContainer.appendChild(itemsInner);
        list.appendChild(itemsContainer);
        setRulesGroupExpanded(header, _expandedRulesGroupKey === accordionKey);
    }

    // Centered helper text at bottom
    const helper = document.createElement('div');
    helper.className = 'rules-centered-hint';
    helper.textContent = 'New rules are sent on the next agent trigger';
    list.appendChild(helper);

    // Re-insert preserved create form at top
    if (savedForm) {
        list.prepend(savedForm);
        savedForm.querySelector('.rule-role-editor').dispatchEvent(new Event('roles-refresh'));
        if (savedFocusSelector) {
            const el = savedForm.querySelector(savedFocusSelector);
            if (el) { el.focus(); try { el.setSelectionRange(savedSelStart, savedSelEnd); } catch {} }
        }
    }
    if (editFocus?.isConnected) editFocus.focus();
}

// ---------------------------------------------------------------------------
// Badge
// ---------------------------------------------------------------------------

function updateRulesBadge() {
    const rules = window.rules;
    const badge = document.getElementById('rules-badge');
    if (!badge) return;
    // Only count unseen proposals — not all drafts
    const panel = document.getElementById('rules-panel');
    const panelOpen = panel && !panel.classList.contains('hidden');
    if (panelOpen) {
        // Panel is open — everything is seen
        for (const r of rules) {
            if (r.status === 'proposed' || r.status === 'draft') _seenRuleIds.add(r.id);
        }
    }
    const count = rules.filter(r => (r.status === 'proposed' || r.status === 'draft') && !_seenRuleIds.has(r.id)).length;
    badge.textContent = count;
    badge.classList.toggle('hidden', count === 0);
}

// ---------------------------------------------------------------------------
// CRUD
// ---------------------------------------------------------------------------

function createRuleRoleEditor(values = []) {
    const editor = document.createElement('div');
    editor.className = 'rule-role-editor';
    editor.innerHTML = `
        <div class="rule-role-selected">
            <span>Roles:</span>
            <input type="text" aria-label="Rule role" placeholder="+ Role (blank = All)" autocomplete="off">
        </div>
        <div class="rule-role-options"></div>
        <div class="rule-role-hint" aria-live="polite"></div>
    `;
    const input = editor.querySelector('input');
    const options = editor.querySelector('.rule-role-options');
    const hint = editor.querySelector('.rule-role-hint');
    const roles = new Map(values.map(role => [ruleRoleKey(role), role]));

    function chip(label, accessibleLabel, handler) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'rule-role-chip';
        button.title = button.textContent = label;
        button.setAttribute('aria-label', accessibleLabel);
        button.addEventListener('click', handler);
        return button;
    }

    function refreshOptions() {
        options.replaceChildren(...knownRuleRoles()
            .filter(role => !roles.has(ruleRoleKey(role)))
            .map(role => chip(`+ ${role}`, `Add ${role}`, () => {
                if (add(role)) input.focus();
            })));
    }

    function refresh() {
        for (const button of input.parentElement.querySelectorAll('button')) button.remove();
        for (const [key, role] of roles) {
            input.before(chip(`${role} ×`, `Remove ${role}`, () => {
                roles.delete(key);
                hint.textContent = '';
                refresh();
                input.focus();
            }));
        }
        refreshOptions();
    }

    function add(raw) {
        const role = raw.trim();
        const key = ruleRoleKey(role);
        hint.textContent = '';
        if (key === 'all') hint.textContent = 'Leave empty for All';
        else if (Array.from(role).length > RULE_ROLE_LIMIT || RULE_ROLE_LINE_BREAK.test(raw)) {
            hint.textContent = 'Use up to 20 characters on one line.';
        } else if (key && !roles.has(key) && roles.size >= RULE_ROLE_LIMIT) {
            hint.textContent = 'Add up to 20 roles.';
        }
        if (hint.textContent) return false;
        if (key && !roles.has(key)) roles.set(key, role);
        input.value = '';
        refresh();
        return true;
    }

    input.addEventListener('input', () => { hint.textContent = ''; });
    input.addEventListener('paste', event => {
        if (!RULE_ROLE_LINE_BREAK.test(event.clipboardData.getData('text'))) return;
        event.preventDefault();
        hint.textContent = 'Use up to 20 characters on one line.';
    });
    input.addEventListener('keydown', event => {
        if (event.isComposing) return;
        if (event.key === 'Enter' || event.key === ',') {
            event.preventDefault();
            add(input.value);
        } else if (event.key === 'Backspace' && !input.value && roles.size) {
            roles.delete([...roles.keys()].at(-1));
            hint.textContent = '';
            refresh();
        }
    });
    editor.addEventListener('roles-refresh', refreshOptions);
    editor.readRoles = () => add(input.value) ? [...roles.values()] : null;
    refresh();
    return editor;
}

function showCreateRule() {
    const list = document.getElementById('rules-list');
    if (!list) return;
    const existing = list.querySelector('.job-create-form');
    if (existing) { existing.remove(); return; }

    const form = document.createElement('form');
    form.className = 'job-create-form';
    form.innerHTML = `
        <input type="text" placeholder="Write a short rule agents should follow" class="rule-create-text" maxlength="${RULE_MAX_CHARS}" autofocus>
        <div class="job-create-actions">
            <button type="button" class="cancel-btn">Cancel</button>
            <button type="button" class="rule-draft-btn cancel-btn">Draft</button>
            <button type="submit" class="create-btn">Activate</button>
        </div>
    `;
    form.querySelector('.job-create-actions').before(createRuleRoleEditor());
    list.prepend(form);
    form.querySelector('.rule-create-text').focus();
    form.querySelector('.cancel-btn').addEventListener('click', () => form.remove());
    form.querySelector('.rule-draft-btn').addEventListener('click', () => submitCreateRule(form, 'draft'));
    form.addEventListener('submit', (event) => {
        event.preventDefault();
        submitCreateRule(form, 'active');
    });
    form.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') form.remove();
    });
}

function submitCreateRule(form, initialStatus) {
    const textInput = form.querySelector('.rule-create-text');
    const text = (textInput.value || '').trim();
    if (!text) { textInput.focus(); return; }
    const roles = form.querySelector('.rule-role-editor').readRoles();
    if (!roles) return;

    window.ws.send(JSON.stringify({
        type: 'rule_propose',
        text: text,
        author: window.username,
        channel: window.activeChannel,
        initial_status: initialStatus,
        roles,
    }));
    form.remove();
}

function toggleRuleStatus(id) {
    const rules = window.rules;
    const d = rules.find(r => r.id === id);
    if (!d) return;

    if (d.status === 'active' || d.status === 'approved') {
        window.ws.send(JSON.stringify({ type: 'rule_deactivate', id }));
    } else {
        window.ws.send(JSON.stringify({ type: 'rule_activate', id }));
    }
}

function editRule(card, d) {
    if (card.classList.contains('editing')) return;
    document.querySelectorAll('.rule-card.editing').forEach(other => {
        if (other.dataset.id === card.dataset.id) cancelRuleEdit(other);
    });
    card.classList.add('editing');

    const editArea = document.createElement('div');
    editArea.className = 'rule-edit-area';
    editArea.onclick = (e) => e.stopPropagation();
    editArea.innerHTML = `
        <textarea class="rule-edit-field" maxlength="${RULE_MAX_CHARS}" rows="1" data-limit="${RULE_MAX_CHARS}">${window.escapeHtml(d.text || '')}</textarea>
        <div class="char-counter">${(d.text || '').length}/${RULE_MAX_CHARS}</div>
        <div class="rule-edit-actions">
            <button type="button" class="save-btn">Save</button>
            <button type="button" class="cancel-btn">Cancel</button>
            <span style="flex:1"></span>
            <button type="button" class="delete-inline-btn">Delete</button>
        </div>
    `;
    const roleEditor = createRuleRoleEditor(d.roles);
    editArea.querySelector('.rule-edit-actions').before(roleEditor);
    editArea.querySelector('.save-btn').onclick = () => {
        const text = editArea.querySelector('.rule-edit-field').value.trim();
        if (!text) return;
        const roles = roleEditor.readRoles();
        if (roles) window.ws.send(JSON.stringify({ type: 'rule_edit', id: d.id, text, roles }));
    };
    editArea.querySelector('.cancel-btn').onclick = () => cancelRuleEdit(editArea.parentElement);
    editArea.querySelector('.delete-inline-btn').onclick = () => deleteRule(d.id);
    card.appendChild(editArea);

    // Wire auto-grow + counters on edit fields
    editArea.querySelectorAll('.rule-edit-field').forEach(ta => {
        const counter = ta.nextElementSibling;
        const limit = parseInt(ta.dataset.limit) || RULE_MAX_CHARS;
        autoGrowTextarea(ta);
        ta.addEventListener('input', () => {
            autoGrowTextarea(ta);
            if (counter && counter.classList.contains('char-counter')) {
                counter.textContent = `${ta.value.length}/${limit}`;
                counter.classList.toggle('over', ta.value.length >= limit);
            }
        });
    });

    // Focus the textarea, cursor at end
    const firstField = editArea.querySelector('textarea');
    firstField.focus();
    firstField.selectionStart = firstField.selectionEnd = firstField.value.length;
}

function cancelRuleEdit(card) {
    card.classList.remove('editing');
    card.querySelector('.rule-edit-area')?.remove();
}

function startDeleteRule(id) {
    const card = document.querySelector(`.rule-card[data-id="${id}"]`);
    if (!card) return;
    const actions = card.querySelector('.rule-actions');
    if (!actions || actions.dataset.confirming) return;
    actions.dataset.confirming = '1';
    actions.style.opacity = '1';
    actions.innerHTML = `
        <span style="font-size:11px;color:var(--error-color);white-space:nowrap;margin-right:4px">Delete?</span>
        <button class="confirm-yes" style="background:var(--error-color);color:#fff;border:none;border-radius:4px;padding:2px 8px;font-size:11px;font-weight:600;cursor:pointer;font-family:inherit" onclick="deleteRule(${id})">Yes</button>
        <button class="confirm-no" style="background:transparent;color:var(--text-dim);border:1px solid var(--border);border-radius:4px;padding:2px 8px;font-size:11px;font-weight:600;cursor:pointer;font-family:inherit" onclick="cancelDeleteRule(${id})">No</button>
    `;
}

function deleteRule(id) {
    const rules = window.rules;
    const d = rules.find(r => r.id === id);
    window.ws.send(JSON.stringify({ type: 'rule_delete', id }));

    // Prefill a rejection message to the proposer
    const author = d?.author || d?.owner;
    if (d && author && author.toLowerCase() !== window.username.toLowerCase()) {
        const input = document.getElementById('input');
        const reasonBit = d.reason ? ` (reason: ${d.reason})` : '';
        input.value = `@${author} Rule rejected: "${d.text || d.decision || ''}"${reasonBit} — `;
        input.focus();
        input.selectionStart = input.selectionEnd = input.value.length;
        input.dispatchEvent(new Event('input'));
    }
}

function cancelDeleteRule(id) {
    renderRulesPanel();
}

// ---------------------------------------------------------------------------
// Proposal resolve / dismiss
// ---------------------------------------------------------------------------

async function resolveRuleProposal(msgId, action) {
    try {
        const response = await fetch(`/api/messages/${msgId}/resolve_rule_proposal`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
            body: JSON.stringify({ action }),
        });
        if (!response.ok) {
            const payload = await response.json().catch(() => ({}));
            throw new Error(payload.error || 'Please try again.');
        }
    } catch (e) {
        showToast(`Could not update rule: ${e.message}`, 'error');
    }
}

async function dismissRuleProposal(msgId) {
    // Demote to regular chat message — same as job proposal dismiss
    try {
        const response = await fetch(`/api/messages/${msgId}/demote_rule_proposal`, {
            method: 'POST',
            headers: { 'X-Session-Token': window.SESSION_TOKEN },
        });
        if (!response.ok) {
            const payload = await response.json().catch(() => ({}));
            throw new Error(payload.error || 'Please try again.');
        }
    } catch (e) {
        showToast(`Could not dismiss rule: ${e.message}`, 'error');
    }
}

// ---------------------------------------------------------------------------
// Init
// ---------------------------------------------------------------------------

function _rulesPanelInit() {
    setupRuleForm();
}

// ---------------------------------------------------------------------------
// Window exports (for inline onclick in index.html and chat.js callers)
// ---------------------------------------------------------------------------

window.handleRuleEvent = handleRuleEvent;
window.renderRulesPanel = renderRulesPanel;
window.updateRulesBadge = updateRulesBadge;
window.toggleRulesPanel = toggleRulesPanel;
window.remindAgents = remindAgents;
window.showCreateRule = showCreateRule;
window.toggleRuleStatus = toggleRuleStatus;
window.startDeleteRule = startDeleteRule;
window.deleteRule = deleteRule;
window.cancelDeleteRule = cancelDeleteRule;
window.resolveRuleProposal = resolveRuleProposal;
window.dismissRuleProposal = dismissRuleProposal;
window.RulesPanel = { init: _rulesPanelInit };

Hub.on('rule_error', event => showToast(event.error, 'error'));
