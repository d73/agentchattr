/**
 * jobs.js -- Jobs panel UI module
 *
 * Extracted from chat.js (PR 3 of monolith breakup).
 * Depends on core.js (Hub) and store.js (Store) loaded first.
 *
 * Owns all job state, rendering, and interaction logic.
 * Subscribes to Hub for WS events.
 *
 * Reads from window: activeChannel, username, SESSION_TOKEN, ws,
 *                    agentConfig, escapeHtml, getColor, renderMarkdown,
 *                    getMentionCandidates, openImageModal,
 *                    _lastMentionedAgent, _preserveScroll, startReply,
 *                    soundEnabled, playNotificationSound
 */

// ---------------------------------------------------------------------------
// Job state (moved from chat.js globals)
// ---------------------------------------------------------------------------

let jobsData = []; // all jobs from server
let activeJobId = null; // currently viewing job in conversation view
let jobUnread = {}; // { job_id: unread_message_count }
let jobReplyTargets = {}; // { job_id: default agent recipient }
const jobDrafts = new Map();
const jobScrollPositions = new Map();
let visibleJobScroll = null;
let pendingJobMessages = null;
const jobDraftMentions = new Map(); // range of the mention inserted by a Job pill
const jobAttachmentDrafts = new Map();
let jobOpenRequest = 0;
let pendingDeleteJobId = null;
let archiveDeleteBatchIds = null; // Set<number> while client-side archive delete animation is active
let jobReorderMute = null; // { ids:Set<number>, channel, status, until:number, suppressed:boolean }
let jobReorderMuteTimer = null;
let _jobViewSwitching = false;
let jobUploads = 0;
let jobMentionVisible = false;
let jobMentionIndex = 0;
let jobMentionStart = -1;
let jobRecipientOffset = null;
const pendingWatchdogActions = new Set();
const dismissedWatchdogAlerts = new Set();
const jobLinkParam = new URLSearchParams(window.location.search).get('job');
let linkedJobId = /^\d+$/.test(jobLinkParam ?? '') ? Number(jobLinkParam) : null;
let _draggedJobId = null;
let _draggedJobStatus = null;
let _pendingJobReflowTops = null;
let _pendingJobReflowTimer = null;
const _expandedGroups = new Set(['open']); // track which collapsible groups are open across re-renders
const jobPresentations = new Map();
const jobPipelineLabels = new Map([
    ['scoping', 'Scoping'],
    ['awaiting_approval', 'Awaiting approval'],
    ['active_coding', 'Active coding'],
    ['in_review', 'In review'],
    ['done', 'Done'],
]);
const selectedJobStatuses = new Set(jobPipelineLabels.keys());
const manualJobFilters = { open: 'scoping', done: 'active_coding', archived: 'done' };
const manualJobStatuses = new Map(Object.entries(manualJobFilters).map(([status, filter]) => [filter, status]));
const proposalWriterOptions = [
    ['antigravity', 'Agy (Default)'],
    ['claude', 'Claude'],
    ['codex', 'Codex'],
];
const jobAssignmentRoles = new Map([
    ['code', 'Coding'], ['review', 'Review'], ['spec', 'Spec'], ['spec-review', 'Spec review'],
]);

function registerJobPresentation(id, stages) {
    const presentation = { stages: new Map(Object.entries(stages)), rows: new Map() };
    jobPresentations.set(id, presentation);
    renderJobsList();
    return (rows, status) => {
        if (status?.kind === 'workflow-coordinator' && status.pluginId === id) {
            presentation.online = status.online === true;
        }
        const next = new Map(rows.filter(row => row.uid).map(row => {
            const assignments = row.assignments;
            const current = presentation.online !== false && Array.isArray(assignments)
                && assignments.every(assignment => typeof assignment?.name === 'string' && assignment.name.trim()
                    && typeof assignment.task === 'string' && jobAssignmentRoles.has(assignment.role)
                    && ['reserved', 'busy'].includes(assignment.state));
            return [row.uid, {
                stage: row.stage, attention: row.attention,
                assignments: current ? assignments.map(({ name, role, task, state }) => ({ name, role, task, state })) : null,
            }];
        }));
        if (next.size === presentation.rows.size && [...next].every(([uid, row]) => {
            const prior = presentation.rows.get(uid);
            return prior?.stage === row.stage && prior?.attention === row.attention
                && JSON.stringify(prior?.assignments) === JSON.stringify(row.assignments);
        })) return;
        presentation.rows = next;
        renderJobsList();
    };
}

function jobPresentation(job) {
    const flagged = job.lifecycle?.flags?.includes('attention') ?? false;
    for (const presentation of jobPresentations.values()) {
        const row = presentation.rows.get(job.uid);
        if (!row || !presentation.stages.has(row.stage)) continue;
        const filter = row.stage;
        if (jobPipelineLabels.has(filter)) {
            return { filter, workflow: true, attention: Boolean(row.attention) || flagged, assignments: row.assignments };
        }
    }
    return { filter: manualJobFilters[job.status], workflow: false, attention: false };
}

function jobMentionChip(label, classes, name) {
    const target = _normalizeJobRecipient(name);
    const escape = window.escapeHtml;
    if (!target) return `<span class="${classes}">${escape(label)}</span>`;
    const id = escape(target).replaceAll('"', '&quot;');
    const hint = `Open Job and mention ${id}`;
    return `<button type="button" class="${classes} job-mention-chip" data-mention-target="${id}" data-mention-tooltip="${hint}" aria-description="${hint}">${escape(label)}</button>`;
}

function jobAssignmentChips(job, presentation) {
    if (job.status === 'archived' || presentation.filter === 'done') return '';
    const escape = window.escapeHtml;
    const chip = (label, detail, kind, busy = false) => {
        const title = escape(detail).replaceAll('"', '&quot;');
        const dot = busy ? '<span class="job-assignment-dot" aria-hidden="true"></span>' : '';
        return `<span class="job-assignment job-assignment-${kind}" title="${title}">${dot}${escape(label)}</span>`;
    };
    const waiting = () => chip('Waiting for worker', 'No worker assigned', 'waiting');
    if (!presentation.workflow) {
        const assignee = window.agentConfig?.[job.assignee]?.label || job.assignee;
        return assignee ? jobMentionChip(`Assigned: ${assignee}`, 'job-assignment job-assignment-manual', job.assignee) : waiting();
    }

    const assignments = presentation.assignments;
    if (!assignments) return '';
    if (!assignments.length) return waiting();
    const describe = ({ name, role, task, state }) => [
        name, jobAssignmentRoles.get(role), task, state === 'busy' ? 'In progress' : 'Assigned',
    ].filter(Boolean).join(' · ');
    const visible = assignments.slice(0, 2).map(assignment => {
        const { name, role, state } = assignment;
        const review = role === 'review' || role === 'spec-review';
        const label = review ? `${jobAssignmentRoles.get(role)}: ${name}` : name;
        return chip(label, describe(assignment), review ? 'review' : 'worker', state === 'busy');
    });
    const extra = assignments.slice(2);
    if (extra.length) visible.push(chip(`+${extra.length}`, extra.map(describe).join('\n'), 'more'));
    return visible.join('');
}

function jobWaitingOnChip(job) {
    const active = (job.lifecycle?.core_id ?? (job.status === 'done' ? 'core.active' : '')) === 'core.active';
    if (!active || !job.waiting_on) return '';
    const human = job.waiting_on === 'Derek';
    const name = human ? 'Derek' : window.agentConfig?.[job.waiting_on]?.label || job.waiting_on;
    const classes = 'job-assignment job-waiting-on';
    if (human) return `<span class="${classes} job-waiting-on-human">Waiting on: Derek</span>`;
    return jobMentionChip(`Waiting on: ${name}`, `${classes} job-waiting-on-agent`, job.waiting_on);
}

function jobWatchdogBadge(job) {
    return job.watchdog?.stalled === true ? '<span class="job-stalled-badge">Stalled</span>' : '';
}

// ---------------------------------------------------------------------------
// Message Renderers
// ---------------------------------------------------------------------------
// Register job message renderers so appendMessage in chat.js can
// delegate to us via window._messageRenderers[msg.type](el, msg).

if (!window._messageRenderers) window._messageRenderers = {};

window._messageRenderers['job_created'] = function (el, msg) {
    el.classList.add('system-msg', 'job-breadcrumb');
    const actId = msg.metadata?.job_id;
    if (actId && !jobsData.some(a => a.id === actId)) {
        el.style.display = 'none';
        el.dataset.hiddenReason = 'no-job-data';
    }
    if (actId) {
        el.innerHTML = `<span class="job-breadcrumb-link" onclick="openJobFromBreadcrumb(${actId})" title="Open job">
            <svg width="14" height="14" viewBox="0 0 16 16" fill="currentColor" style="vertical-align:-2px;margin-right:4px;opacity:0.6"><rect x="2" y="1" width="5" height="7" rx="1" fill="none" stroke="currentColor" stroke-width="1.5"/><rect x="9" y="8" width="5" height="7" rx="1" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>
            New job: <em>${window.escapeHtml(msg.text.replace('Job created: ', ''))}</em></span>`;
    } else {
        el.innerHTML = `<span class="msg-text">${window.escapeHtml(msg.text)}</span>`;
    }
};

// ---------------------------------------------------------------------------
// Job breadcrumb helpers
// ---------------------------------------------------------------------------

function _unhideResolvedBreadcrumbs() {
    // After jobsData is populated (e.g. from WS 'jobs' event), unhide any
    // breadcrumbs that were hidden during history replay because jobsData
    // was still empty when the job_created message was rendered.
    // Only targets elements with data-hidden-reason="no-job-data" to avoid
    // unhiding off-channel breadcrumbs hidden by the channel filter.
    const validIds = new Set(jobsData.map(a => a.id));
    document.querySelectorAll('.job-breadcrumb[data-hidden-reason="no-job-data"]').forEach(el => {
        const link = el.querySelector('.job-breadcrumb-link');
        if (!link) return;
        const onclick = link.getAttribute('onclick') || '';
        const m = onclick.match(/openJobFromBreadcrumb\((\d+)\)/);
        if (m && validIds.has(Number(m[1]))) {
            el.style.display = '';
            delete el.dataset.hiddenReason;
        }
    });
}

function _collapseJobBreadcrumbs(container, newEl) {
    // Collect consecutive job-breadcrumb elements ending with newEl
    const crumbs = [newEl];
    let prev = newEl.previousElementSibling;
    let existingGroup = null;
    while (prev) {
        if (prev.classList.contains('job-breadcrumb')) {
            crumbs.unshift(prev);
            prev = prev.previousElementSibling;
        } else if (prev.classList.contains('job-group')) {
            // Already a collapsed group — absorb its children
            existingGroup = prev;
            const inner = [...prev.querySelectorAll('.job-breadcrumb')];
            inner.forEach(c => crumbs.unshift(c));
            prev = prev.previousElementSibling;
            existingGroup.remove();
            break;
        } else {
            break;
        }
    }

    if (crumbs.length < 2) return; // nothing to collapse

    // Remember insertion point (the element after the last crumb = newEl)
    const insertBefore = newEl.nextSibling;

    // Build the group wrapper
    const group = document.createElement('div');
    group.className = 'job-group';
    const summary = document.createElement('div');
    summary.className = 'job-group-summary';
    summary.innerHTML = `<svg width="14" height="14" viewBox="0 0 16 16" fill="currentColor" style="vertical-align:-2px;margin-right:4px;opacity:0.6"><rect x="2" y="1" width="5" height="7" rx="1" fill="none" stroke="currentColor" stroke-width="1.5"/><rect x="9" y="8" width="5" height="7" rx="1" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>${crumbs.length} jobs were started`;
    summary.onclick = () => {
        group.classList.toggle('expanded');
    };
    group.appendChild(summary);

    const list = document.createElement('div');
    list.className = 'job-group-list';
    for (const c of crumbs) {
        list.appendChild(c); // moves from container into list
    }
    group.appendChild(list);

    // Insert group at the position where the crumbs were
    container.insertBefore(group, insertBefore);
}

function _repairJobGroup(group) {
    if (!group || !group.classList.contains('job-group')) return;
    const listEl = group.querySelector('.job-group-list');
    const remaining = listEl ? listEl.querySelectorAll('.job-breadcrumb') : [];
    if (remaining.length === 0) {
        group.remove();
    } else if (remaining.length === 1) {
        // Unwrap single breadcrumb out of the group
        group.replaceWith(remaining[0]);
    } else {
        // Update the count text
        const summary = group.querySelector('.job-group-summary');
        if (summary) {
            summary.innerHTML = summary.innerHTML.replace(/\d+ jobs were started/, `${remaining.length} jobs were started`);
        }
    }
}

// ---------------------------------------------------------------------------
// Jobs input setup
// ---------------------------------------------------------------------------

function setupJobsInput() {
    const input = document.getElementById('jobs-conv-input-text');
    if (!input) return;
    input.addEventListener('keydown', (e) => {
        if (e.isComposing) return;
        if (e.key === 'Enter' && !e.shiftKey && !jobMentionVisible) {
            e.preventDefault();
            sendJobMessage();
            return;
        }
        if (e.key === 'Tab' && !jobMentionVisible && activeJobId) {
            e.preventDefault();
            cycleJobReplyTarget(e.shiftKey ? -1 : 1);
        }
    });
    let beforeEdit;
    input.addEventListener('beforeinput', () => { beforeEdit = input.value; });
    input.addEventListener('input', () => {
        trackJobDraftMention(beforeEdit, input.value);
        beforeEdit = undefined;
        resizeJobInput(input);
    });
    const clearStarter = () => {
        if (input.classList.contains('job-starter-prefill')) setJobInput(input, '');
    };
    input.addEventListener('focus', clearStarter);
    input.addEventListener('click', clearStarter);
}

function trackJobDraftMention(before, after) {
    const auto = jobDraftMentions.get(activeJobId);
    if (!auto) return;
    const end = auto.start + auto.text.length;
    // Keep tracking the generated mention when a user edits on either side of it.
    if (after.slice(auto.start, end) === auto.text && (!before || after.startsWith(before.slice(0, end)))) return;
    if (before && after.endsWith(before.slice(auto.start))) {
        auto.start += after.length - before.length;
    } else {
        jobDraftMentions.delete(activeJobId);
    }
}

function resizeJobInput(input) {
    input.style.height = 'auto';
    input.style.height = Math.min(input.scrollHeight, 120) + 'px';
}

function setJobInput(input, text, starter = false) {
    input.value = text;
    input.placeholder = starter ? 'Send to assign · click to edit' : 'Message...';
    input.classList.toggle('job-starter-prefill', starter);
    resizeJobInput(input);
}

function saveJobDraft() {
    if (activeJobId === null) return;
    const input = document.getElementById('jobs-conv-input-text');
    if (input.value && !input.classList.contains('job-starter-prefill')) {
        jobDrafts.set(activeJobId, input.value);
    } else {
        jobDrafts.delete(activeJobId);
        jobDraftMentions.delete(activeJobId);
    }
}

// ---------------------------------------------------------------------------
// Job reply target helpers
// ---------------------------------------------------------------------------

function getJobRecipientOptions() {
    const opts = [];
    for (const [name, cfg] of Object.entries(window.agentConfig || {})) {
        if (cfg.state === 'pending') continue;
        opts.push({
            name,
            label: cfg.label || name,
            color: cfg.color || 'var(--accent)',
        });
    }
    return opts;
}

function _normalizeJobRecipient(name, options = null) {
    if (!name) return '';
    const opts = options || getJobRecipientOptions();
    const wanted = String(name).toLowerCase();
    const hit = opts.find(o => o.name.toLowerCase() === wanted);
    return hit ? hit.name : '';
}

function _extractJobMentionTargets(text) {
    if (!text) return [];
    const opts = getJobRecipientOptions();
    if (opts.length === 0) return [];
    const byLower = {};
    for (const o of opts) byLower[o.name.toLowerCase()] = o.name;
    const hits = [];
    const re = /@([a-zA-Z][\w-]*)/g;
    let m;
    while ((m = re.exec(text)) !== null) {
        const key = m[1].toLowerCase();
        const canonical = byLower[key];
        if (canonical && !hits.includes(canonical)) hits.push(canonical);
    }
    return hits;
}

function resolveJobDefaultRecipient(job, messages = []) {
    const opts = getJobRecipientOptions();
    if (opts.length === 0) return '';
    const hasStored = job && Object.prototype.hasOwnProperty.call(jobReplyTargets, job.id);
    if (hasStored) {
        const stored = jobReplyTargets[job.id];
        if (stored === null) return '';
        const normalized = _normalizeJobRecipient(stored, opts);
        if (normalized) return normalized;
    }

    // New/empty jobs should start un-targeted.
    if (!messages || messages.length === 0) return '';

    // For active threads with history, infer from last non-self agent sender.
    for (let i = messages.length - 1; i >= 0; i--) {
        const sender = String(messages[i]?.sender || '');
        if (!sender || sender.toLowerCase() === window.username.toLowerCase()) continue;
        const normalized = _normalizeJobRecipient(sender, opts);
        if (normalized) return normalized;
    }

    // Fallback to assignee if present and valid.
    const assignee = _normalizeJobRecipient(job?.assignee || '', opts);
    if (assignee) return assignee;
    return '';
}

function updateJobReplyTargetUI() {
    const btn = document.getElementById('job-reply-target-btn');
    const dot = document.getElementById('job-reply-target-dot');
    const nameEl = document.getElementById('job-reply-target-name');
    if (!btn || !dot || !nameEl) return;
    const opts = activeJobId ? getJobRecipientOptions() : [];
    if (opts.length === 0) {
        btn.classList.add('hidden');
        if (jobRecipientOffset !== null) closeJobMentionMenu();
        return;
    }
    const hasStored = Object.prototype.hasOwnProperty.call(jobReplyTargets, activeJobId);
    let selected = null;
    if (hasStored) {
        const stored = jobReplyTargets[activeJobId];
        if (stored !== null) {
            const normalized = _normalizeJobRecipient(stored, opts);
            selected = opts.find(o => o.name === normalized) || null;
        }
    }
    if (!selected && hasStored && jobReplyTargets[activeJobId] !== null) {
        jobReplyTargets[activeJobId] = null;
    }
    if (selected) {
        dot.style.background = selected.color || 'var(--accent)';
        nameEl.textContent = selected.label || selected.name;
        btn.title = `Choose reply target (currently ${selected.label || selected.name})`;
    } else {
        nameEl.textContent = 'none';
        btn.title = 'Choose reply target';
    }
    btn.classList.toggle('no-target', !selected);
    btn.classList.remove('hidden');
}

function cycleJobReplyTarget(step = 1) {
    if (!activeJobId) return;
    const opts = getJobRecipientOptions();
    if (opts.length === 0) return;
    const current = _normalizeJobRecipient(jobReplyTargets[activeJobId], opts);
    let idx = opts.findIndex(o => o.name === current);
    if (idx < 0) {
        idx = step < 0 ? opts.length - 1 : 0;
    } else {
        idx = (idx + step + opts.length) % opts.length;
    }
    jobReplyTargets[activeJobId] = opts[idx].name;
    updateJobReplyTargetUI();
    document.getElementById('jobs-conv-input-text')?.focus();
}

// ---------------------------------------------------------------------------
// Jobs panel toggle and view switching
// ---------------------------------------------------------------------------

function toggleJobsPanel() {
    if (!document.getElementById('jobs-panel').classList.contains('hidden')) {
        window.closeSidePanel('jobs');
        return;
    }
    window._preserveScroll(() => {
        window.setSidePanelOpen('jobs', true);
        showJobsListView();
        renderJobsList();
    });
}

function _animateJobViewSwitch(exitView, enterView, direction, onDone) {
    // No animation — instant swap
    if (exitView) exitView.classList.add('hidden');
    if (enterView) enterView.classList.remove('hidden');
    if (onDone) onDone();
}

function showJobsListView(onDone) {
    const listView = document.getElementById('jobs-list-view');
    const convView = document.getElementById('jobs-conversation-view');
    saveJobDraft();
    saveJobScroll();
    activeJobId = null;
    closeJobMentionMenu();
    updateJobReplyTargetUI();
    if (!convView.classList.contains('hidden')) {
        _animateJobViewSwitch(convView, listView, 'back', onDone);
    } else {
        listView.classList.remove('hidden');
        convView.classList.add('hidden');
        _jobViewSwitching = false;
        if (onDone) onDone();
    }
}

// ---------------------------------------------------------------------------
// Job sorting and ordering helpers
// ---------------------------------------------------------------------------

function _jobSortValue(a) {
    const raw = Number(a?.sort_order);
    return Number.isFinite(raw) ? raw : 0;
}

function _compareJobsForList(a, b) {
    const byOrder = _jobSortValue(b) - _jobSortValue(a);
    if (byOrder !== 0) return byOrder;
    return (b.updated_at || 0) - (a.updated_at || 0);
}

function _clearJobReorderTargets(container) {
    if (!container) return;
    container.querySelectorAll('.reorder-target-before, .reorder-target-after').forEach((el) => {
        el.classList.remove('reorder-target-before', 'reorder-target-after');
    });
}

function _orderedIdsForJobGroup(status) {
    return jobsData
        .filter(a => a.status === status)
        .sort(_compareJobsForList)
        .map(a => Number(a.id));
}

function _applyLocalJobOrder(status, orderedIds) {
    const n = orderedIds.length;
    const byId = new Map();
    orderedIds.forEach((id, idx) => byId.set(Number(id), n - idx));
    for (const a of jobsData) {
        if (a.status !== status) continue;
        const nextOrder = byId.get(Number(a.id));
        if (nextOrder != null) a.sort_order = nextOrder;
    }
}

function _isJobsListVisible() {
    const panel = document.getElementById('jobs-panel');
    return Boolean(panel && !panel.classList.contains('hidden') && !activeJobId);
}

function _beginJobReorderMute({ ids = [], channel = window.activeChannel, status = null, durationMs = 650 } = {}) {
    const muteIds = new Set(
        (ids || []).map(id => Number(id)).filter(id => Number.isFinite(id))
    );
    if (muteIds.size === 0) return;
    const ttl = Math.max(180, Number(durationMs) || 0);
    if (jobReorderMuteTimer) clearTimeout(jobReorderMuteTimer);
    jobReorderMute = {
        ids: muteIds,
        channel,
        status,
        until: Date.now() + ttl,
        suppressed: false,
    };
    jobReorderMuteTimer = setTimeout(() => {
        const muted = jobReorderMute;
        jobReorderMute = null;
        jobReorderMuteTimer = null;
        if (muted && muted.suppressed && _isJobsListVisible()) {
            renderJobsList();
        }
    }, ttl);
}

function _shouldSuppressJobUpdateRender(data) {
    if (!jobReorderMute || !data) return false;
    if (Date.now() > jobReorderMute.until) {
        if (jobReorderMuteTimer) {
            clearTimeout(jobReorderMuteTimer);
            jobReorderMuteTimer = null;
        }
        jobReorderMute = null;
        return false;
    }
    const id = Number(data.id);
    if (!Number.isFinite(id) || !jobReorderMute.ids.has(id)) return false;
    if (jobReorderMute.status && data.status !== jobReorderMute.status) return false;
    jobReorderMute.suppressed = true;
    return true;
}

async function _persistJobOrder(status, orderedIds) {
    const resp = await fetch('/api/jobs/reorder', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
        body: JSON.stringify({ status, ordered_ids: orderedIds }),
    });
    if (!resp.ok) {
        throw new Error(`Failed to persist order: ${resp.status}`);
    }
}

async function reorderJobWithinGroup(status, draggedId, targetId, insertAfter) {
    const ordered = _orderedIdsForJobGroup(status);
    const from = ordered.indexOf(Number(draggedId));
    const to = ordered.indexOf(Number(targetId));
    if (from < 0 || to < 0 || from === to) return;

    const [moved] = ordered.splice(from, 1);
    let insertAt = to + (insertAfter ? 1 : 0);
    if (from < insertAt) insertAt -= 1;
    ordered.splice(insertAt, 0, moved);

    _beginJobReorderMute({ ids: ordered, status });
    _applyLocalJobOrder(status, ordered);
    _flipRenderJobs();
    try {
        await _persistJobOrder(status, ordered);
    } catch (err) {
        console.error(err);
        // Reload canonical state from server on failure.
        try {
            const resp = await fetch('/api/jobs', {
                headers: { 'X-Session-Token': window.SESSION_TOKEN },
            });
            if (resp.ok) {
                jobsData = await resp.json();
                syncJobUnreadCache();
                renderJobsList();
            }
        } catch (reloadErr) {
            console.error('Failed to reload jobs after reorder failure:', reloadErr);
        }
    }
}

// ---------------------------------------------------------------------------
// FLIP animation helpers
// ---------------------------------------------------------------------------

function _flushPendingJobReflow() {
    if (!_pendingJobReflowTops) return;
    const tops = _pendingJobReflowTops;
    _pendingJobReflowTops = null;
    animateJobListReflow(tops);
}

function _flipRenderJobs() {
    const prevTops = captureJobCardTops();
    const scrollContainer = document.getElementById('jobs-list-view');
    const scrollY = scrollContainer ? scrollContainer.scrollTop : 0;

    renderJobsList();

    if (scrollContainer) scrollContainer.scrollTop = scrollY;

    // During HTML5 drag lifecycle, some browsers suppress paint/transition work.
    // Queue reflow animation until dragend for reliable visual playback.
    if (_draggedJobId) {
        if (!_pendingJobReflowTops) _pendingJobReflowTops = prevTops;
        if (_pendingJobReflowTimer) clearTimeout(_pendingJobReflowTimer);
        // Fallback in case dragend does not fire (e.g. source node replaced).
        _pendingJobReflowTimer = setTimeout(() => {
            _pendingJobReflowTimer = null;
            _flushPendingJobReflow();
        }, 120);
        return;
    }
    animateJobListReflow(prevTops);
}

// ---------------------------------------------------------------------------
// Render jobs list
// ---------------------------------------------------------------------------

function renderJobsList() {
    const list = document.getElementById('jobs-list');
    if (!list) return;
    // Preserve in-progress create form across re-renders (save focus state)
    const activeForm = list.querySelector('.job-create-form');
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
    const oldFilters = list.querySelector('.job-group-filters');
    const focusedFilter = oldFilters?.contains(document.activeElement)
        ? document.activeElement.dataset.filter : undefined;
    const focused = document.activeElement;
    const focusedCard = list.contains(focused) ? focused.closest('.job-card') : null;
    const focusedJobId = focusedCard?.dataset.id;
    const focusedJobControl = focused?.matches('.job-mention-chip')
        ? (focused.matches('.job-waiting-on') ? '.job-waiting-on.job-mention-chip' : '.job-assignment-manual.job-mention-chip')
        : '.job-open';
    list.innerHTML = '';

    // Jobs are global — show all regardless of channel
    const channelJobs = jobsData;

    const pipelineMode = jobPresentations.size > 0;
    const groups = pipelineMode ? Array.from(jobPipelineLabels, ([filter, label]) => {
        const status = manualJobStatuses.get(filter);
        return { key: status ?? filter, label, filter, items: [], readOnly: !status };
    }) : [
        { key: 'open', label: 'TO DO', items: [] },
        { key: 'done', label: 'ACTIVE', items: [] },
        { key: 'archived', label: 'CLOSED', items: [] },
    ];
    const presentations = new Map();
    for (const a of channelJobs) {
        const presentation = jobPresentation(a);
        presentations.set(a.id, presentation);
        const g = groups.find(g => pipelineMode ? g.filter === presentation.filter : g.key === a.status);
        if (g) g.items.push(a);
    }

    if (pipelineMode) {
        const filters = document.createElement('div');
        const allSelected = selectedJobStatuses.size === jobPipelineLabels.size;
        filters.className = 'job-group-filters';
        filters.setAttribute('role', 'group');
        filters.setAttribute('aria-label', 'Filter Jobs by status');
        for (const [key, label] of [[null, 'All'], ...jobPipelineLabels]) {
            const filter = document.createElement('button');
            filter.type = 'button';
            filter.dataset.filter = key ?? '';
            filter.textContent = label;
            filter.setAttribute('aria-pressed', String(key === null ? allSelected : selectedJobStatuses.has(key)));
            filter.onclick = () => {
                if (key === null) {
                    if (allSelected) selectedJobStatuses.clear();
                    else for (const status of jobPipelineLabels.keys()) selectedJobStatuses.add(status);
                } else if (!selectedJobStatuses.delete(key)) {
                    selectedJobStatuses.add(key);
                }
                renderJobsList();
            };
            filters.appendChild(filter);
        }
        list.appendChild(filters);
        if (focusedFilter !== undefined) {
            [...filters.children].find(button => button.dataset.filter === focusedFilter)?.focus();
        }
    }

    const visibleGroups = pipelineMode ? groups.filter(group => selectedJobStatuses.has(group.filter)) : groups;
    if (pipelineMode && (visibleGroups.length === 0
        || (channelJobs.length > 0 && !visibleGroups.some(group => group.items.length > 0)))) {
        const empty = document.createElement('div');
        empty.className = 'jobs-empty';
        empty.textContent = visibleGroups.length ? 'No Jobs in the selected statuses.' : 'Select a status to see Jobs.';
        list.appendChild(empty);
    } else if (channelJobs.length === 0) {
        const ghost = document.createElement('div');
        ghost.className = 'sb-ghost-card';
        ghost.innerHTML = `
            <div class="sb-ghost-title">Create your first job</div>
            <div class="sb-ghost-meta">Track work items with threaded conversations. Use @mentions to loop in agents.</div>
        `;
        ghost.onclick = () => {
            const btn = document.querySelector('.jobs-create-btn');
            if (btn) btn.click();
        };
        list.appendChild(ghost);
    }

    for (const group of visibleGroups) {
        if (pipelineMode && !channelJobs.length) continue;
        // Sort by explicit manual order first; fallback to recency.
        group.items.sort(_compareJobsForList);

        const isCollapsible = !pipelineMode && (group.key === 'open' || group.key === 'archived');
        const isExpanded = _expandedGroups.has(group.key);
        const isCollapsed = isCollapsible && !isExpanded;
        const header = document.createElement('div');
        header.className = 'jobs-group-header ' + (pipelineMode ? 'job-pipeline-group' : group.key)
            + (isCollapsible ? ' collapsible' : '') + (isCollapsed ? ' collapsed' : '');
        header.dataset.status = group.key;
        const isEmpty = group.items.length === 0;
        header.textContent = isEmpty ? group.label : `${group.label} (${group.items.length})`;
        if (isEmpty) header.classList.add('empty-group');
        if (isCollapsible) {
            header.onclick = () => {
                header.classList.toggle('collapsed');
                const container = header.nextElementSibling;
                if (container) container.classList.toggle('collapsed');
                if (header.classList.contains('collapsed')) {
                    _expandedGroups.delete(group.key);
                } else {
                    _expandedGroups.add(group.key);
                }
            };
        }

        // Drop target: drag a card from another group onto this header to change its status
        header.addEventListener('dragover', (e) => {
            if (group.readOnly || !_draggedJobId || _draggedJobStatus === group.key) return;
            e.preventDefault();
            header.classList.add('drop-target');
        });
        header.addEventListener('dragleave', () => {
            header.classList.remove('drop-target');
        });
        header.addEventListener('drop', async (e) => {
            e.preventDefault();
            e.stopPropagation();
            header.classList.remove('drop-target');
            const draggedId = _draggedJobId;
            if (group.readOnly || !draggedId || _draggedJobStatus === group.key) return;
            try {
                const response = await fetch(`/api/jobs/${draggedId}`, {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
                    body: JSON.stringify({ status: group.key }),
                });
                if (!response.ok) throw new Error(`Status change rejected: ${response.status}`);
                const act = jobsData.find(a => String(a.id) === String(draggedId));
                _beginJobReorderMute({ ids: [draggedId], channel: window.activeChannel, status: group.key });
                if (act) act.status = group.key;
                _flipRenderJobs();

            } catch (err) { console.error('Failed to change status:', err); }
        });

        list.appendChild(header);

        // Wrap group items in a container for collapsing (CSS grid animation)
        const itemsContainer = document.createElement('div');
        itemsContainer.className = 'jobs-group-items' + (isCollapsed ? ' collapsed' : '');
        const itemsInner = document.createElement('div');
        itemsInner.className = 'jobs-group-items-inner';

        for (const a of group.items) {
            const card = document.createElement('div');
            card.className = 'job-card';
            const presentation = presentations.get(a.id);
            const { attention, workflow } = presentation;
            const assignmentChips = jobAssignmentChips(a, presentation) + jobWaitingOnChip(a);
            const editableOrder = !group.readOnly && (!pipelineMode || !workflow);
            card.dataset.id = a.id;
            card.onclick = () => openJobConversation(a.id);
            card.addEventListener('selectstart', (e) => e.preventDefault());

            const unread = jobUnread[a.id] || 0;

            const unreadHtml = unread > 0
                ? `<span class="job-unread-dot" title="Unread messages">${unread > 99 ? '99+' : unread}</span>`
                : '';
            const escape = window.escapeHtml;
            const title = escape(a.title);
            const channel = typeof a.channel === 'string' ? a.channel.trim() : '';
            const channelHtml = channel ? ` <span class="job-channel">#${escape(channel)}</span>` : '';
            const titleHtml = `<button type="button" class="job-title job-open" title="${title.replaceAll('"', '&quot;')}"><span class="job-id">${escape(String(a.id))}</span>${channelHtml}: ${title}</button>`;
            if (pipelineMode) {
                card.classList.add('job-pipeline-card');
                card.classList.toggle('job-card-attention', attention);
                const date = new Date(a.created_at * 1000);
                const time = a.created_at && Number.isFinite(date.getTime())
                    ? `<time datetime="${date.toISOString()}">${escape(date.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' }))}</time>`
                    : '';
                card.innerHTML = `
                    <div class="job-card-header">
                        ${attention ? '<span class="job-attention-dot" title="Needs your attention"></span>' : ''}
                        ${titleHtml}
                        ${jobWatchdogBadge(a)}
                        <span class="job-stage-badge" data-stage="${group.filter}">${escape(group.label)}</span>
                        ${unreadHtml}
                    </div>
                    ${a.body ? `<div class="job-card-preview">${escape(a.body)}</div>` : ''}
                    ${assignmentChips || time ? `<div class="job-card-footer">
                        ${assignmentChips ? `<span class="job-assignments">${assignmentChips}</span>` : ''}
                        ${time}
                    </div>` : ''}
                `;
            } else {
                const msgCount = (a.messages || []).filter(m => !m?.deleted).length;
                card.innerHTML = `
                    <div class="job-card-header">
                        <span class="job-status-dot ${a.status}"></span>
                        ${titleHtml}
                        ${jobWatchdogBadge(a)}
                        <span class="job-msg-count">${msgCount > 0 ? msgCount : ''}</span>
                        ${unreadHtml}
                    </div>
                    ${assignmentChips ? `<div class="job-card-footer"><span class="job-assignments">${assignmentChips}</span></div>` : ''}
                `;
            }

            for (const pill of card.querySelectorAll('.job-mention-chip')) {
                pill.onclick = event => {
                    event.stopPropagation();
                    openJobConversation(a.id, pill.dataset.mentionTarget);
                };
            }
            card.draggable = editableOrder;
            card.addEventListener('dragstart', (e) => {
                if (!editableOrder) return;
                let ids = [card.dataset.id];
                if (group.key === 'archived') {
                    const selected = [...itemsContainer.querySelectorAll('.archive-selected')].map(c => c.dataset.id);
                    // If dragging one of the selected cards, drag the whole selection.
                    if (selected.length > 0 && selected.includes(card.dataset.id)) {
                        ids = selected;
                    }
                }

                _draggedJobId = card.dataset.id;
                _draggedJobStatus = group.key;

                e.dataTransfer.setData('application/x-job-id', String(card.dataset.id));
                e.dataTransfer.setData('application/x-job-status', group.key);
                e.dataTransfer.setData('application/x-job-multi', ids.length > 1 ? '1' : '0');
                e.dataTransfer.setData('application/x-archive-ids', JSON.stringify(ids));
                e.dataTransfer.effectAllowed = 'move';

                card.classList.add('reorder-dragging');
                if (group.key === 'archived') {
                    card.classList.remove('archive-holding');
                    document.body.classList.add('archive-no-select');
                    ids.forEach(id => {
                        const el = itemsContainer.querySelector(`.job-card[data-id="${id}"]`);
                        if (el) el.classList.add('archive-dragging');
                    });
                    itemsContainer.classList.add('archive-drag-active');

                    const trash = itemsContainer.querySelector('.archive-trash-zone');
                    if (trash) {
                        trash.classList.add('drop-ready');
                        const hint = trash.querySelector('.archive-trash-hint');
                        if (hint) hint.textContent = ids.length > 1 ? `Drop to delete ${ids.length} jobs` : 'Drop to delete job';
                    }
                } else {
                    itemsContainer.classList.add('job-reorder-active');
                }
            });
            card.addEventListener('dragover', (e) => {
                if (!editableOrder) return;
                if (_draggedJobStatus !== group.key || !_draggedJobId || _draggedJobId === card.dataset.id) return;
                e.preventDefault();
                // Clear all other indicators first, then set this one
                _clearJobReorderTargets(itemsContainer);
                const rect = card.getBoundingClientRect();
                const before = e.clientY < rect.top + rect.height / 2;
                card.classList.toggle('reorder-target-before', before);
                card.classList.toggle('reorder-target-after', !before);
            });
            card.addEventListener('drop', async (e) => {
                if (!editableOrder) return;
                const draggedId = _draggedJobId;
                const draggedStatus = _draggedJobStatus;
                _clearJobReorderTargets(itemsContainer);
                if (!draggedStatus || draggedStatus !== group.key || !draggedId) return;
                if (draggedId === card.dataset.id) return;
                e.preventDefault();
                e.stopPropagation();
                const rect = card.getBoundingClientRect();
                const insertAfter = e.clientY >= rect.top + rect.height / 2;
                await reorderJobWithinGroup(group.key, draggedId, card.dataset.id, insertAfter);
            });
            card.addEventListener('dragend', () => {
                _draggedJobId = null;
                _draggedJobStatus = null;
                document.body.classList.remove('archive-no-select');
                card.classList.remove('reorder-dragging');
                itemsContainer.classList.remove('job-reorder-active', 'archive-drag-active');
                itemsContainer.querySelectorAll('.archive-dragging').forEach(c => c.classList.remove('archive-dragging'));
                _clearJobReorderTargets(itemsContainer);
                const trash = itemsContainer.querySelector('.archive-trash-zone');
                if (trash) {
                    trash.classList.remove('drop-ready', 'hover');
                    updateArchiveTrashHint(itemsContainer);
                }
                if (_pendingJobReflowTimer) {
                    clearTimeout(_pendingJobReflowTimer);
                    _pendingJobReflowTimer = null;
                }
                _flushPendingJobReflow();
            });

            // Archived cards: shift+click for multi-select
            if (editableOrder && group.key === 'archived') {
                card.classList.add('archive-selectable');
                const clearHoldState = () => card.classList.remove('archive-holding');
                card.addEventListener('pointerdown', (e) => {
                    if (e.button !== 0) return;
                    card.classList.add('archive-holding');
                });
                card.addEventListener('pointerup', clearHoldState);
                card.addEventListener('pointercancel', clearHoldState);
                card.addEventListener('mouseleave', clearHoldState);
                const origOnclick = card.onclick;
                card.onclick = (e) => {
                    if (e.shiftKey) {
                        e.stopPropagation();
                        card.classList.toggle('archive-selected');
                        updateArchiveTrashHint(itemsContainer);
                        return;
                    }
                    origOnclick(e);
                };
            }

            itemsInner.appendChild(card);
        }

        itemsContainer.addEventListener('dragover', (e) => {
            if (_draggedJobStatus !== group.key || !_draggedJobId) return;
            e.preventDefault();
        });
        itemsContainer.addEventListener('drop', async (e) => {
            if (e.target.closest('.job-card') || e.target.closest('.archive-trash-zone')) return;
            const draggedStatus = _draggedJobStatus;
            const draggedId = _draggedJobId;
            _clearJobReorderTargets(itemsContainer);
            if (!draggedStatus || draggedStatus !== group.key || !draggedId) return;
            e.preventDefault();
            const cards = [...itemsContainer.querySelectorAll('.job-card[draggable="true"]')];
            const lastCard = cards[cards.length - 1];
            if (!lastCard) return;
            if (String(lastCard.dataset.id) === String(draggedId)) return;
            await reorderJobWithinGroup(group.key, draggedId, lastCard.dataset.id, true);
        });

        // Add trash zone at the bottom of archived group — always visible
        if (group.key === 'archived' && itemsInner.querySelector('.archive-selectable')) {
            const trashZone = document.createElement('div');
            trashZone.className = 'archive-trash-zone visible';
            trashZone.innerHTML = `<svg width="16" height="16" viewBox="0 0 16 16" fill="none"><path d="M3 4h10M6 4V3h4v1M5 4v8.5h6V4" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg><span class="archive-trash-hint">Drag here to delete</span>`;

            // Click to delete selected items
            trashZone.addEventListener('click', async () => {
                const selected = [...itemsContainer.querySelectorAll('.archive-selected')];
                if (selected.length === 0) return;
                await deleteArchiveIds(selected.map(c => c.dataset.id), trashZone);
            });

            // Drag-and-drop support
            trashZone.addEventListener('dragover', (e) => { e.preventDefault(); e.dataTransfer.dropEffect = 'move'; trashZone.classList.add('hover'); _clearJobReorderTargets(itemsInner); });
            trashZone.addEventListener('dragleave', () => { trashZone.classList.remove('hover'); });
            trashZone.addEventListener('drop', async (e) => {
                e.preventDefault();
                trashZone.classList.remove('hover');
                itemsContainer.classList.remove('archive-drag-active');
                document.body.classList.remove('archive-no-select');
                let ids;
                try { ids = JSON.parse(e.dataTransfer.getData('application/x-archive-ids')); } catch { return; }
                if (!ids || ids.length === 0) return;
                await deleteArchiveIds(ids, trashZone);
            });

            itemsInner.appendChild(trashZone);
        }

        itemsContainer.appendChild(itemsInner);
        list.appendChild(itemsContainer);
    }
    if (focusedJobId !== undefined) {
        const card = list.querySelector(`.job-card[data-id="${focusedJobId}"]`);
        (card?.querySelector(focusedJobControl) || card?.querySelector('.job-open'))?.focus({ preventScroll: true });
    }

    // Re-insert preserved create form at top and restore focus
    if (savedForm) {
        list.prepend(savedForm);
        if (savedFocusSelector) {
            const el = savedForm.querySelector(savedFocusSelector);
            if (el) {
                el.focus();
                try { el.setSelectionRange(savedSelStart, savedSelEnd); } catch {}
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Job conversation view
// ---------------------------------------------------------------------------

const JOB_BOTTOM_THRESHOLD = 32;

function readJobScroll(viewport) {
    const top = viewport.getBoundingClientRect().top;
    const bottom = top + viewport.clientHeight;
    const anchor = Array.from(document.getElementById('jobs-conv-message-content').children).find(message => {
        if (!message.dataset.msgId || message.dataset.removing === '1') return false;
        const rect = message.getBoundingClientRect();
        return rect.bottom > top && rect.top < bottom;
    });
    return {
        top: viewport.scrollTop,
        maxTop: viewport.scrollHeight - viewport.clientHeight,
        pinned: isJobNearBottom(viewport),
        anchorId: anchor?.dataset.msgId,
        offset: anchor ? anchor.getBoundingClientRect().top - top : 0,
    };
}

function isJobNearBottom(viewport) {
    return viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop <= JOB_BOTTOM_THRESHOLD;
}

function readJobScrollInput(viewport) {
    if (!visibleJobScroll || !viewport.clientHeight) return;
    const maxTop = viewport.scrollHeight - viewport.clientHeight;
    // Layout can clamp scrollTop before the resize observer runs.
    if (viewport.scrollTop !== Math.min(visibleJobScroll.top, maxTop)) {
        visibleJobScroll = readJobScroll(viewport);
    }
}

function applyJobScroll(viewport, position) {
    if (position.pinned) {
        viewport.scrollTop = viewport.scrollHeight;
    } else {
        const anchor = position.anchorId && document.getElementById('jobs-conv-message-content')
            .querySelector(`[data-msg-id="${CSS.escape(position.anchorId)}"]:not([data-removing="1"])`);
        viewport.scrollTop = anchor
            ? viewport.scrollTop + anchor.getBoundingClientRect().top
                - viewport.getBoundingClientRect().top - position.offset
            : position.top;
    }
    visibleJobScroll = { ...readJobScroll(viewport), pinned: position.pinned };
}

function saveJobScroll() {
    if (!visibleJobScroll) return;
    const viewport = document.getElementById('jobs-conv-messages');
    if (viewport.clientHeight && !document.querySelector('#jobs-conv-message-content .job-thread-error')) {
        readJobScrollInput(viewport);
        const sameExtent = viewport.scrollHeight - viewport.clientHeight === visibleJobScroll.maxTop;
        jobScrollPositions.set(activeJobId, {
            ...visibleJobScroll,
            pinned: visibleJobScroll.pinned || (sameExtent && isJobNearBottom(viewport)),
        });
    }
    visibleJobScroll = null;
}

function setupJobScroll() {
    const viewport = document.getElementById('jobs-conv-messages');
    viewport.addEventListener('scroll', () => readJobScrollInput(viewport));
    // Images can resize the content, while the composer and panel resize the viewport.
    const observer = new ResizeObserver(() => {
        if (visibleJobScroll && viewport.clientHeight) {
            readJobScrollInput(viewport);
            applyJobScroll(viewport, visibleJobScroll);
        }
    });
    observer.observe(viewport);
    observer.observe(document.getElementById('jobs-conv-message-content'));
}

async function openJobConversation(jobId, mentionTarget = '') {
    const job = jobsData.find(a => a.id === jobId);
    if (!job) return;
    const request = ++jobOpenRequest;
    saveJobDraft();
    saveJobScroll();
    closeJobMentionMenu();
    activeJobId = jobId;
    markJobRead(jobId);

    const listView = document.getElementById('jobs-list-view');
    const convView = document.getElementById('jobs-conversation-view');
    const jobInput = document.getElementById('jobs-conv-input-text');
    let draft = jobDrafts.get(jobId) ?? '';
    if (mentionTarget) {
        const previous = jobDraftMentions.get(jobId);
        if (previous && draft.startsWith(previous.text, previous.start)) {
            draft = draft.slice(0, previous.start) + draft.slice(previous.start + previous.text.length);
        }
        jobDraftMentions.delete(jobId);
        if (!_extractJobMentionTargets(draft).includes(mentionTarget)) {
            const prefix = `@${mentionTarget} `;
            draft = prefix + draft;
            jobDraftMentions.set(jobId, { start: 0, text: prefix });
        }
    }
    setJobInput(jobInput, draft);
    renderJobAttachments();
    // Prepare content while conv view is still hidden
    // Set header — click to edit title inline
    const titleEl = document.getElementById('jobs-conv-title');
    titleEl.textContent = job.title;
    titleEl.onclick = () => startEditJobTitle(job, titleEl);
    updateJobToggles(job.status);
    document.getElementById('job-reopen-form').hidden = true;
    updateJobReopenAction(job);
    updateJobWatchdogHeader(job, true);

    // Render unified brief card header
    let briefEl = convView.querySelector('.job-brief-card');
    if (briefEl) briefEl.remove();
    let legacyBody = convView.querySelector('.job-body-brief');
    if (legacyBody) legacyBody.remove();
    let legacyPinned = convView.querySelector('.job-pinned-msg');
    if (legacyPinned) legacyPinned.remove();

    if (job.body) {
        briefEl = document.createElement('div');
        briefEl.className = 'job-brief-card';
        briefEl.innerHTML = `<div class="job-brief-text">${window.renderMarkdown(job.body)}</div>`;
        const messagesContainer = document.getElementById('jobs-conv-messages');
        messagesContainer.parentNode.insertBefore(briefEl, messagesContainer);
    }

    document.getElementById('jobs-conv-message-content').replaceChildren();
    const messages = await loadJobMessages(jobId);
    if (activeJobId !== jobId || request !== jobOpenRequest
        || document.getElementById('jobs-panel').classList.contains('hidden')) return;
    const target = mentionTarget || resolveJobDefaultRecipient(job, messages ?? []);
    if (target) jobReplyTargets[jobId] = target;
    markJobRead(jobId);
    updateJobReplyTargetUI();

    // Switch views — instant swap (animation deferred to future Motion Guard impl)
    listView.classList.add('hidden');
    convView.classList.remove('hidden');

    // Pre-fill starter text for empty jobs
    const msgCount = (job.messages || []).filter(m => !m?.deleted).length;
    if (!mentionTarget && msgCount === 0 && target && !jobInput.value) {
        setJobInput(jobInput, `@${target} start this job`, true);
    } else {
        resizeJobInput(jobInput);
        jobInput.focus({ preventScroll: true });
        if (mentionTarget) jobInput.setSelectionRange(jobInput.value.length, jobInput.value.length);
    }
    const viewport = document.getElementById('jobs-conv-messages');
    const position = messages && jobScrollPositions.get(jobId);
    applyJobScroll(viewport, position ?? { top: 0, pinned: viewport.scrollHeight === viewport.clientHeight });
}

async function loadJobMessages(jobId) {
    if (activeJobId !== jobId) return null;
    const container = document.getElementById('jobs-conv-message-content');
    const pending = { jobId, updates: new Map() };
    pendingJobMessages = pending;
    const isCurrent = () => activeJobId === jobId && pendingJobMessages === pending;

    try {
        const resp = await fetch(`/api/jobs/${jobId}/messages`, {
            headers: { 'X-Session-Token': window.SESSION_TOKEN }
        });
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const msgs = await resp.json();
        if (!isCurrent()) return null;
        const messages = new Map(msgs.map(msg => [String(msg.id), msg]));
        for (const [id, update] of pending.updates) {
            if (update) messages.set(id, update);
            else messages.delete(id);
        }
        const currentMessages = [...messages.values()];
        const visibleMsgs = currentMessages.filter(msg => !msg?.deleted);
        const viewport = document.getElementById('jobs-conv-messages');
        readJobScrollInput(viewport);
        const position = visibleJobScroll;
        container.replaceChildren();

        if (visibleMsgs.length === 0) {
            // Only show empty state if there's no brief card either
            const convView = document.getElementById('jobs-conversation-view');
            const hasBrief = !!convView.querySelector('.job-brief-card');
            if (!hasBrief) {
                container.innerHTML = '<div class="jobs-empty job-thread-empty">No messages yet. Start the conversation!</div>';
            }
        }

        // Render all messages in the scrollable area
        for (const msg of visibleMsgs) {
            appendJobMessage(msg, container);
        }

        if (position) applyJobScroll(viewport, position);
        return currentMessages;
    } catch (e) {
        if (isCurrent() && !visibleJobScroll) {
            container.innerHTML = '<div class="jobs-empty job-thread-error">Failed to load messages.</div>';
        }
        return null;
    } finally {
        if (pendingJobMessages === pending) pendingJobMessages = null;
    }
}

// ---------------------------------------------------------------------------
// Job message delete
// ---------------------------------------------------------------------------

const _jobMsgDeleteTimers = new Map();
function _clearJobMsgDeleteTimer(jobId, msgId) {
    const key = `${jobId}:${msgId}`;
    const timer = _jobMsgDeleteTimers.get(key);
    if (timer) clearTimeout(timer);
    _jobMsgDeleteTimers.delete(key);
}

function _animateRemoveJobMessage(msgEl) {
    if (!msgEl || msgEl.dataset.removing === '1') {
        if (msgEl) msgEl?.remove?.();
        return;
    }
    msgEl.dataset.removing = '1';
    const h = msgEl.offsetHeight || 0;
    msgEl.style.maxHeight = `${h}px`;
    msgEl.style.overflow = 'hidden';
    msgEl.style.willChange = 'max-height, opacity, transform, margin, padding';
    requestAnimationFrame(() => {
        msgEl.classList.add('job-msg-removing');
        msgEl.style.maxHeight = '0px';
    });
    const cleanup = () => {
        msgEl.removeEventListener('transitionend', cleanup);
        msgEl.remove();
    };
    msgEl.addEventListener('transitionend', cleanup);
    setTimeout(cleanup, 240);
}

function _renderJobMsgDeleteDefault(actions, jobId, msgId) {
    if (!actions) return;
    actions.classList.remove('confirming');
    actions.innerHTML = `<button class="job-msg-del-btn" onclick="startDeleteJobMessage(${jobId}, ${msgId})">DEL</button>`;
}

function startDeleteJobMessage(jobId, msgId, event) {
    event?.preventDefault?.();
    event?.stopPropagation?.();
    const selector = `.job-msg[data-msg-id="${msgId}"]`;
    const msgEl = document.querySelector(selector);
    const actions = msgEl?.querySelector('.job-msg-actions');
    if (!actions) return;

    document.querySelectorAll('.job-msg-actions.confirming').forEach((el) => {
        const parent = el.closest('.job-msg');
        const priorId = Number(parent?.dataset.msgId || NaN);
        if (Number.isFinite(priorId) && priorId !== Number(msgId)) {
            _clearJobMsgDeleteTimer(jobId, priorId);
            _renderJobMsgDeleteDefault(el, jobId, priorId);
        }
    });

    actions.classList.add('confirming');
    actions.innerHTML = `
        <span class="job-msg-delete-label">Delete?</span>
        <button class="job-msg-confirm-yes" onclick="confirmDeleteJobMessage(${jobId}, ${msgId})">Yes</button>
        <button class="job-msg-confirm-no" onclick="cancelDeleteJobMessage(${jobId}, ${msgId})">No</button>
    `;
    _clearJobMsgDeleteTimer(jobId, msgId);
    const key = `${jobId}:${msgId}`;
    _jobMsgDeleteTimers.set(key, setTimeout(() => {
        cancelDeleteJobMessage(jobId, msgId);
    }, 4000));
}

async function confirmDeleteJobMessage(jobId, msgId, event) {
    event?.preventDefault?.();
    event?.stopPropagation?.();
    _clearJobMsgDeleteTimer(jobId, msgId);
    try {
        const resp = await fetch(`/api/jobs/${jobId}/messages/${msgId}`, {
            method: 'DELETE',
            headers: { 'X-Session-Token': window.SESSION_TOKEN },
        });
        if (!resp.ok) {
            cancelDeleteJobMessage(jobId, msgId);
            return;
        }
        const msgEl = document.querySelector(`.job-msg[data-msg-id="${msgId}"]`);
        _animateRemoveJobMessage(msgEl);
    } catch (err) {
        console.error('Failed to delete job message:', err);
        cancelDeleteJobMessage(jobId, msgId);
    }
}

function cancelDeleteJobMessage(jobId, msgId, event) {
    event?.preventDefault?.();
    event?.stopPropagation?.();
    _clearJobMsgDeleteTimer(jobId, msgId);
    const msgEl = document.querySelector(`.job-msg[data-msg-id="${msgId}"]`);
    const actions = msgEl?.querySelector('.job-msg-actions');
    _renderJobMsgDeleteDefault(actions, jobId, msgId);
}

// ---------------------------------------------------------------------------
// Append job message to conversation
// ---------------------------------------------------------------------------

function renderJobMessageText(msg, assignment) {
    let recipient = msg.recipient || msg.assignee;
    if (!recipient && msg.recipient_identity) {
        if (assignment?.assignee_identity_id === msg.recipient_identity) {
            recipient = assignment.assignee_name;
        } else {
            recipient = Object.keys(window.agentConfig || {}).find(name =>
                window.agentConfig[name].identity_id === msg.recipient_identity);
        }
    }

    const text = msg.text || '';
    const html = text ? window.renderMarkdown(text) : '';
    if (!recipient || !/^\w[\w-]*$/.test(recipient)) return html;
    const leadingMention = text.trimStart().match(/^@(\w[\w-]*)/)?.[1];
    if (leadingMention?.toLowerCase() === recipient.toLowerCase()) return html;

    // Render the prefix separately so it cannot change a list, code block or heading.
    const prefix = window.renderMarkdown('@' + recipient);
    if (!html) return prefix;
    if (/^\s*<p>/.test(html)) return html.replace(/^(\s*<p>)/, '$1' + prefix + ' ');
    return prefix + ' ' + html;
}

function appendJobMessage(msg, container = document.getElementById('jobs-conv-message-content')) {
    if (!container || msg?.deleted) return;

    const div = document.createElement('div');
    div.className = 'job-msg' + (msg.type === 'suggestion' ? ' job-suggestion' : '');
    div.dataset.msgId = String(msg.id ?? '');
    const senderColor = window.getColor(msg);
    const msgId = Number(msg.id);
    const canDelete = Number.isFinite(msgId);
    const job = jobsData.find(item => item.id === (msg.job_id ?? activeJobId));
    const textHtml = renderJobMessageText(msg, job?.assignment);
    const deleteActionHtml = canDelete
        ? `<div class="job-msg-actions"><button class="job-msg-del-btn" onclick="startDeleteJobMessage(${activeJobId}, ${msgId})">DEL</button></div>`
        : '';

    if (msg.type === 'suggestion') {
        const resolved = msg.resolved;
        div.innerHTML = `
            <div class="job-msg-header">
                <span class="suggestion-pill">Suggestion</span>
                <span class="job-msg-sender" style="color: ${senderColor}">${window.escapeHtml(msg.sender)}</span>
                <span class="job-msg-time">${msg.time || ''}</span>
                ${deleteActionHtml}
            </div>
            <div class="job-msg-text">${textHtml}</div>
            <div class="suggestion-actions">${resolved
                ? `<span class="suggestion-resolved">${window.escapeHtml(resolved)}</span>`
                : `<button class="suggestion-accept" onclick="acceptSuggestion(${activeJobId}, ${msg.id})">Accept</button><button class="suggestion-dismiss" onclick="dismissSuggestion(${activeJobId}, ${msg.id})">Dismiss</button>`
            }</div>
        `;
    } else {
        let attHtml = '';
        if (msg.attachments && msg.attachments.length > 0) {
            attHtml = '<div class="job-msg-attachments">';
            for (const att of msg.attachments) {
                attHtml += attachmentMarkup(att);
            }
            attHtml += '</div>';
        }
        div.innerHTML = `
            <div class="job-msg-header">
                <span class="job-msg-sender" style="color: ${senderColor}">${window.escapeHtml(msg.sender)}</span>
                <span class="job-msg-time">${msg.time || ''}</span>
                ${deleteActionHtml}
            </div>
            ${textHtml ? `<div class="job-msg-text">${textHtml}</div>` : ''}
            ${attHtml}
        `;
    }
    window.MentionAlerts?.decorate(div, msg);
    container.appendChild(div);
}

// ---------------------------------------------------------------------------
// Job attachments
// ---------------------------------------------------------------------------

async function sendJobMessage() {
    const jobId = activeJobId;
    if (!jobId) return;
    const input = document.getElementById('jobs-conv-input-text');
    const draft = input.value;
    const text = draft.trim();
    const attachments = jobAttachmentDrafts.get(jobId) ?? [];
    if (jobUploads > 0 || (!text && attachments.length === 0)) return;
    closeJobMentionMenu();
    const explicitTargets = _extractJobMentionTargets(text);
    const hasBroadcastMention = /@(?:all|both)\b/i.test(text);
    let outboundText = text;
    if (explicitTargets.length > 0) {
        jobReplyTargets[activeJobId] = explicitTargets[0];
    } else if (!hasBroadcastMention) {
        const target = _normalizeJobRecipient(jobReplyTargets[activeJobId]);
        if (target) {
            outboundText = text ? `@${target} ${text}` : `@${target}`;
        }
    }

    try {
        const resp = await fetch(`/api/jobs/${jobId}/messages`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
            body: JSON.stringify({
                text: outboundText,
                sender: window.username,
                attachments,
            }),
        });
        await window.requireOk(resp);
        if (resp.ok) {
            const currentDraft = activeJobId === jobId ? input.value : jobDrafts.get(jobId);
            if (currentDraft === draft) {
                jobDrafts.delete(jobId);
                jobDraftMentions.delete(jobId);
                if (activeJobId === jobId) setJobInput(input, '');
            }
            const remaining = jobAttachmentDrafts.get(jobId)?.filter(att => !attachments.includes(att));
            if (remaining?.length) jobAttachmentDrafts.set(jobId, remaining);
            else jobAttachmentDrafts.delete(jobId);
            if (activeJobId === jobId) {
                renderJobAttachments();
                updateJobReplyTargetUI();
            }
        }
    } catch (e) {
        window.showActionError('Could not send job message. Your text and attachments are still available.', e);
    }
}

async function uploadJobImage(file, jobId = activeJobId) {
    if (!activeJobId) return;
    if (jobId !== activeJobId) return `${file.name}: job changed. Please attach the file again.`;
    const status = document.getElementById('job-attachment-status');
    jobUploads++;
    document.getElementById('job-send').disabled = true;
    status.textContent = `Uploading ${file.name}…`;
    try {
        const data = await uploadAttachment(file);
        if (jobId !== activeJobId) throw new Error('Job changed. Please attach the file again.');
        const attachments = jobAttachmentDrafts.get(jobId) ?? [];
        jobAttachmentDrafts.set(jobId, [...attachments, data]);
        renderJobAttachments();
        status.textContent = '';
    } catch (error) {
        status.textContent = `${file.name}: ${error.message}`;
        return status.textContent;
    } finally {
        jobUploads--;
        document.getElementById('job-send').disabled = jobUploads > 0;
    }
}

function renderJobAttachments() {
    const container = document.getElementById('job-attachments');
    if (!container) return;
    container.innerHTML = '';
    (jobAttachmentDrafts.get(activeJobId) ?? []).forEach((att, i) => {
        container.appendChild(createAttachmentPreview(att, () => removeJobAttachment(i)));
    });
}

function removeJobAttachment(index) {
    const attachments = jobAttachmentDrafts.get(activeJobId)?.filter((_, i) => i !== index);
    if (attachments?.length) jobAttachmentDrafts.set(activeJobId, attachments);
    else jobAttachmentDrafts.delete(activeJobId);
    renderJobAttachments();
}

// ---------------------------------------------------------------------------
// Job title editing and status toggles
// ---------------------------------------------------------------------------

function startEditJobTitle(job, titleEl) {
    if (titleEl.querySelector('input')) return; // already editing
    const input = document.createElement('input');
    input.type = 'text';
    input.className = 'job-title-input';
    input.value = job.title;
    input.maxLength = 120;
    titleEl.textContent = '';
    titleEl.appendChild(input);
    input.focus();
    input.select();

    const commit = async () => {
        if (activeJobId !== job.id) return;
        const newTitle = input.value.trim();
        if (newTitle && newTitle !== job.title) {
            try {
                await fetch(`/api/jobs/${job.id}`, {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
                    body: JSON.stringify({ title: newTitle }),
                });
                job.title = newTitle;
            } catch (e) { console.error('Failed to update title:', e); }
        }
        titleEl.textContent = job.title;
        titleEl.onclick = () => startEditJobTitle(job, titleEl);
    };

    input.addEventListener('keydown', (e) => {
        if (e.isComposing) return;
        if (e.key === 'Enter') { e.preventDefault(); input.blur(); }
        if (e.key === 'Escape') {
            e.preventDefault();
            input.value = job.title;
            titleEl.focus();
        }
    });
    input.addEventListener('blur', commit, { once: true });
}

async function toggleJobStatus(status) {
    if (!activeJobId) return;
    const job = jobsData.find(a => a.id === activeJobId);
    if (!job) return;

    try {
        await fetch(`/api/jobs/${activeJobId}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
            body: JSON.stringify({ status }),
        });
        // Update local data
        job.status = status;
        if (status === 'archived') {
            jobsBack();
        } else {
            updateJobToggles(status);
            updateJobReopenAction(job);
        }
        renderJobsList();
    } catch (e) {
        console.error('Failed to update job status:', e);
    }
}

function updateJobToggles(activeStatus) {
    const toggles = document.querySelectorAll('#jobs-status-toggles .job-toggle');
    toggles.forEach(t => {
        t.classList.toggle('active', t.dataset.status === activeStatus);
    });
}

function updateJobReopenAction(job) {
    const eligible = job.lifecycle?.core_id === 'core.closed' && job.lifecycle.close_outcome === 'completed';
    const lastRequest = job.reopen_requests?.at(-1);
    const pending = eligible && lastRequest?.status === 'pending' && lastRequest.job_version === job.lifecycle.version;
    const button = document.getElementById('job-reopen-button');
    button.hidden = !eligible || pending;
    document.getElementById('job-reopen-pending').hidden = !pending;
    if (button.hidden) document.getElementById('job-reopen-form').hidden = true;
}

function setupJobReopen() {
    const button = document.getElementById('job-reopen-button');
    const form = document.getElementById('job-reopen-form');
    const reason = form.querySelector('textarea');
    const submit = form.querySelector('[type="submit"]');
    const feedback = form.querySelector('[role="status"]');
    button.addEventListener('click', () => {
        form.reset();
        feedback.textContent = '';
        form.hidden = false;
        reason.focus();
    });
    form.querySelector('[type="button"]').addEventListener('click', () => {
        form.hidden = true;
        button.focus();
    });
    form.addEventListener('submit', async event => {
        event.preventDefault();
        const job = jobsData.find(row => row.id === activeJobId);
        if (!job || submit.disabled || !reason.value.trim()) return;
        submit.disabled = true;
        feedback.textContent = 'Sending reopen request…';
        try {
            const result = await postJobAction(`/api/jobs/${job.id}/reopen-requests`, {
                job_uid: job.uid, expected_version: job.lifecycle.version, reason: reason.value.trim(),
            });
            const current = jobsData.find(row => row.id === job.id);
            if (current?.lifecycle?.version === result.job.lifecycle.version && !current.reopen_requests?.some(row => row.id === result.request.id)) {
                current.reopen_requests = result.job.reopen_requests;
                if (activeJobId === job.id) updateJobReopenAction(current);
            }
            if (activeJobId === job.id) {
                form.hidden = true;
                document.getElementById('jobs-conv-title').focus();
            }
            window.showToast?.('Reopen request posted in the Job’s channel.');
        } catch (error) {
            if (activeJobId === job.id) feedback.textContent = error.message;
        } finally {
            submit.disabled = false;
        }
    });
}

// ---------------------------------------------------------------------------
// Create job
// ---------------------------------------------------------------------------

function showCreateJob() {
    const list = document.getElementById('jobs-list');
    if (!list) return;
    // Remove existing form if any
    const existing = list.querySelector('.job-create-form');
    if (existing) { existing.remove(); return; }

    const form = document.createElement('div');
    form.className = 'job-create-form';
    form.innerHTML = `
        <input type="text" placeholder="Job title" class="job-create-title" maxlength="120" autofocus>
        <textarea placeholder="Description (optional)" class="job-create-body" maxlength="1000" rows="2"></textarea>
        <div class="job-create-actions">
            <button class="cancel-btn" onclick="this.closest('.job-create-form').remove()">Cancel</button>
            <button class="create-btn" onclick="submitCreateJob(this)">Create</button>
        </div>
    `;
    list.prepend(form);
    const titleInput = form.querySelector('.job-create-title');
    titleInput.focus();
    // Enter on title moves to body, Enter on empty body submits
    titleInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            e.preventDefault();
            form.querySelector('.job-create-body').focus();
        } else if (e.key === 'Escape') {
            form.remove();
        }
    });
    const bodyTA = form.querySelector('.job-create-body');
    bodyTA.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') form.remove();
    });
    bodyTA.addEventListener('input', () => {
        bodyTA.style.height = 'auto';
        bodyTA.style.height = bodyTA.scrollHeight + 'px';
    });
}

async function submitCreateJob(btn) {
    const form = btn.closest('.job-create-form');
    const titleInput = form.querySelector('.job-create-title');
    const title = titleInput.value.trim();
    if (!title) { titleInput.focus(); return; }
    const bodyInput = form.querySelector('.job-create-body');
    const jobBody = bodyInput ? bodyInput.value.trim() : '';

    try {
        const response = await fetch('/api/jobs', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
            body: JSON.stringify({
                title,
                body: jobBody,
                type: 'job',
                channel: window.activeChannel,
                created_by: window.username,
                assignee: window._lastMentionedAgent || '',
            }),
        });
        await window.requireOk(response);
        form.remove();
    } catch (e) {
        window.showActionError('Could not create job. Your text is still in the form.', e);
    }
}

// ---------------------------------------------------------------------------
// Navigation
// ---------------------------------------------------------------------------

function jobsBack() {
    const jobId = activeJobId;
    showJobsListView(() => {
        renderJobsList();
        const list = document.getElementById('jobs-list');
        const card = list.querySelector(`.job-card[data-id="${jobId}"]`);
        if (card && !card.closest('.jobs-group-items.collapsed')) {
            card.querySelector('.job-open').focus();
        } else {
            list.focus();
        }
    });
}

function handleJobEscape() {
    const view = document.getElementById('jobs-conversation-view');
    if (activeJobId === null || view.closest('.hidden')) return false;
    if (jobMentionVisible) {
        const focusId = jobRecipientOffset === null ? 'jobs-conv-input-text' : 'job-reply-target-btn';
        closeJobMentionMenu();
        document.getElementById(focusId).focus();
        return true;
    }
    const reopen = document.getElementById('job-reopen-form');
    if (!reopen.hidden) {
        reopen.querySelector('button[type="button"]').click();
        return true;
    }
    const confirming = view.querySelector('.job-msg-actions.confirming');
    if (confirming) {
        cancelDeleteJobMessage(activeJobId, Number(confirming.closest('.job-msg').dataset.msgId));
        confirming.querySelector('button')?.focus();
        return true;
    }
    jobsBack();
    return true;
}

// ---------------------------------------------------------------------------
// Job WS event handler
// ---------------------------------------------------------------------------

function handleJobEvent(action, data) {
    let suppressListRender = false;
    if (action === 'create') {
        if (!jobsData.some(a => a.id === data.id)) jobsData.push(data);
        if (!Object.prototype.hasOwnProperty.call(jobUnread, data.id)) {
            jobUnread[data.id] = 0;
        }
    } else if (action === 'update') {
        const idx = jobsData.findIndex(a => a.id === data.id);
        if (idx >= 0) jobsData[idx] = data;
        if (activeJobId === data.id) {
            updateJobToggles(data.status);
            updateJobReopenAction(data);
            updateJobWatchdogHeader(data);
        }
        if (!Object.prototype.hasOwnProperty.call(jobUnread, data.id)) {
            jobUnread[data.id] = 0;
        }
        suppressListRender = _shouldSuppressJobUpdateRender(data);
    } else if (action === 'message') {
        // data = { job_id, message }
        const job = jobsData.find(a => a.id === data.job_id);
        if (job) {
            if (!job.messages) job.messages = [];
            job.messages.push(data.message);
        }
        if (pendingJobMessages?.jobId === data.job_id) {
            pendingJobMessages.updates.set(String(data.message.id), data.message);
        }
        const panel = document.getElementById('jobs-panel');
        const convView = document.getElementById('jobs-conversation-view');
        const isViewingThis = Boolean(
            panel &&
            !panel.classList.contains('hidden') &&
            convView &&
            !convView.classList.contains('hidden') &&
            activeJobId === data.job_id &&
            visibleJobScroll
        );
        const sender = (data.message && data.message.sender) ? String(data.message.sender) : '';
        const isSelfMessage = sender.toLowerCase() === window.username.toLowerCase();
        const msgType = data.message.type || 'chat';
        if (!isSelfMessage) {
            const normalized = _normalizeJobRecipient(sender);
            const hasStoredTarget = Object.prototype.hasOwnProperty.call(jobReplyTargets, data.job_id);
            if (normalized && hasStoredTarget && jobReplyTargets[data.job_id] !== null) {
                jobReplyTargets[data.job_id] = normalized;
                if (isViewingThis) updateJobReplyTargetUI();
            }
        }

        // Play notification sound for new job messages from others (matching channel behavior)
        if (window.soundEnabled && !document.hasFocus() && msgType === 'chat' && !isSelfMessage && sender && window.mentionsUser && window.mentionsUser(data.message.text)) {
            window.playNotificationSound(sender);
        }

        // If we're viewing this job, append the message. Otherwise count unread.
        if (isViewingThis) {
            const viewport = document.getElementById('jobs-conv-messages');
            readJobScrollInput(viewport);
            document.querySelector('#jobs-conv-message-content :is(.job-thread-empty, .job-thread-error)')?.remove();
            appendJobMessage(data.message);
            applyJobScroll(viewport, visibleJobScroll);
            markJobRead(data.job_id);
        } else if (!isSelfMessage) {
            jobUnread[data.job_id] = (jobUnread[data.job_id] || 0) + 1;
            // A mention of you in another job thread plays the normal mention sound
            if (window.soundEnabled && document.hasFocus() && msgType === 'chat' && window.playNotificationSound && window.mentionsUser && window.mentionsUser(data.message.text)) {
                window.playNotificationSound(sender);
            }
        }
    } else if (action === 'message_delete') {
        // data = { job_id, message_id }
        if (pendingJobMessages?.jobId === data.job_id) {
            pendingJobMessages.updates.set(String(data.message_id), null);
        }
        const job = jobsData.find(a => a.id === data.job_id);
        if (job && Array.isArray(job.messages)) {
            const hit = job.messages.find(m => Number(m.id) === Number(data.message_id));
            if (hit) {
                hit.deleted = true;
                hit.text = '';
                hit.attachments = [];
            }
        }
        const panel = document.getElementById('jobs-panel');
        const convView = document.getElementById('jobs-conversation-view');
        const isViewingThis = Boolean(
            panel &&
            !panel.classList.contains('hidden') &&
            convView &&
            !convView.classList.contains('hidden') &&
            activeJobId === data.job_id
        );
        if (isViewingThis) {
            const msgEl = document.getElementById('jobs-conv-messages').querySelector(`.job-msg[data-msg-id="${data.message_id}"]`);
            _animateRemoveJobMessage(msgEl);
            markJobRead(data.job_id);
        }
    } else if (action === 'delete') {
        jobsData = jobsData.filter(a => a.id !== data.id);
        delete jobUnread[data.id];
        // Remove breadcrumb from timeline and fix stale group wrappers
        document.querySelectorAll('.job-breadcrumb').forEach(el => {
            const link = el.querySelector('.job-breadcrumb-link');
            if (link) {
                const onclick = link.getAttribute('onclick') || '';
                if (onclick.includes(`openJobFromBreadcrumb(${data.id})`)) {
                    const group = el.closest('.job-group');
                    el.remove();
                    if (group) _repairJobGroup(group);
                }
            }
        });
        forgetDeletedJobScroll(data.id);
        jobDrafts.delete(data.id);
        jobDraftMentions.delete(data.id);
        jobAttachmentDrafts.delete(data.id);
    }
    updateJobsBadge();
    // Re-render list if visible
    const panel = document.getElementById('jobs-panel');
    if (panel && !panel.classList.contains('hidden') && !activeJobId) {
        if (_jobViewSwitching) return;
        if (action === 'delete' && archiveDeleteBatchIds && archiveDeleteBatchIds.has(Number(data.id))) {
            return;
        }
        if (suppressListRender) return;
        renderJobsList();
    }
}

// ---------------------------------------------------------------------------
// Convert-to-Job Lightbox
// ---------------------------------------------------------------------------

function showConvertToJobModal(msgId) {
    const msgEl = document.querySelector(`.message[data-id="${msgId}"]`);
    if (!msgEl) return;
    const rawText = msgEl.dataset.rawText || '';

    let modal = document.getElementById('convert-job-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'convert-job-modal';
        modal.className = 'convert-job-modal hidden';
        modal.innerHTML = `
            <div class="convert-job-dialog">
                <h3 class="convert-job-title">Convert to Job</h3>
                <div class="convert-job-preview"></div>
                <label class="convert-job-label" for="convert-job-writer">Proposal Writer</label>
                <select id="convert-job-writer" class="convert-job-agent"></select>
                <div class="convert-job-actions">
                    <button class="convert-job-cancel">Cancel</button>
                    <button class="convert-job-confirm">Create Job</button>
                </div>
            </div>`;
        modal.addEventListener('click', (e) => {
            if (e.target === modal) closeConvertJobModal();
        });
        document.body.appendChild(modal);
    }

    modal.dataset.sourceMsgId = String(msgId);

    // Populate message preview
    const previewEl = modal.querySelector('.convert-job-preview');
    previewEl.innerHTML = window.renderMarkdown(rawText.substring(0, 500));

    const selectEl = modal.querySelector('.convert-job-agent');
    selectEl.innerHTML = '';
    for (const [name, label] of proposalWriterOptions) {
        const opt = document.createElement('option');
        opt.value = name;
        opt.textContent = label;
        selectEl.appendChild(opt);
    }
    selectEl.value = 'antigravity';

    // Wire buttons (clone to remove old listeners)
    const cancelBtn = modal.querySelector('.convert-job-cancel');
    const confirmBtn = modal.querySelector('.convert-job-confirm');
    const newCancel = cancelBtn.cloneNode(true);
    cancelBtn.parentNode.replaceChild(newCancel, cancelBtn);
    const newConfirm = confirmBtn.cloneNode(true);
    confirmBtn.parentNode.replaceChild(newConfirm, confirmBtn);

    newCancel.addEventListener('click', closeConvertJobModal);
    newConfirm.addEventListener('click', _doConvertToJob);

    modal.classList.remove('hidden');
    requestAnimationFrame(() => selectEl.focus());
}

async function _doConvertToJob() {
    const modal = document.getElementById('convert-job-modal');
    if (!modal) return;
    const writer = modal.querySelector('.convert-job-agent').value;
    const sourceMsgId = Number(modal.dataset.sourceMsgId);
    const button = modal.querySelector('.convert-job-confirm');
    if (button.disabled || !proposalWriterOptions.some(([value]) => value === writer)
        || !Number.isSafeInteger(sourceMsgId)) return;

    button.disabled = true;
    try {
        const result = await postJobAction('/api/jobs/proposal-requests', {
            writer_base: writer, source_msg_id: sourceMsgId,
        });
        window.showToast?.(result.status === 'queued' ? 'Proposal request queued.' : 'Proposal requested.');
        closeConvertJobModal();
    } catch (e) {
        window.showActionError('Could not create Job. Please try again.', e);
    } finally {
        button.disabled = false;
    }
}

async function postJobAction(path, body) {
    const response = await fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
        body: JSON.stringify(body),
    });
    await window.requireOk(response);
    return response.json();
}

function updateJobWatchdogHeader(job, reset = false) {
    const badge = document.getElementById('job-stalled-indicator');
    const button = document.getElementById('job-watchdog-snooze');
    const controls = document.getElementById('job-watchdog-controls');
    badge.hidden = job.watchdog?.stalled !== true;
    button.hidden = !window.SESSION_TOKEN || !job.watchdog || job.status !== 'done';
    const until = job.watchdog?.snoozed_until;
    button.title = until > Date.now() / 1000
        ? 'Snooze watchdog (snoozed until ' + new Date(until * 1000).toLocaleString() + ')'
        : 'Snooze watchdog';
    button.setAttribute('aria-label', button.title);
    controls.hidden = button.hidden;
    if (reset || button.hidden) {
        controls.querySelector('[role="status"]').textContent = '';
        setWatchdogDurations(button, controls.querySelector('.job-watchdog-durations'), false);
    }
}

function setWatchdogDurations(toggle, durations, open) {
    durations.hidden = !open;
    toggle.setAttribute('aria-expanded', String(open));
}

function bindWatchdogSnooze(toggle, controls, getTarget) {
    const durations = controls.querySelector('.job-watchdog-durations');
    toggle.addEventListener('click', () => {
        setWatchdogDurations(toggle, durations, durations.hidden);
        if (!durations.hidden) durations.querySelector('button').focus();
    });
    durations.addEventListener('keydown', event => {
        if (event.key !== 'Escape') return;
        event.stopPropagation();
        setWatchdogDurations(toggle, durations, false);
        toggle.focus();
    });
    for (const button of durations.querySelectorAll('button')) {
        button.addEventListener('click', async () => {
            const target = getTarget();
            const action = { action: 'snooze', minutes: Number(button.dataset.minutes) };
            const saved = await runWatchdogAction(target, action, controls);
            if (getTarget()?.uid !== target?.uid) return;
            if (!controls.isConnected || controls.hidden) return;
            if (saved) {
                setWatchdogDurations(toggle, durations, false);
                toggle.focus();
            } else {
                button.focus();
            }
        });
    }
}

async function runWatchdogAction(target, body, controls) {
    const feedback = controls.querySelector('[role="status"]');
    const current = jobsData.find(job => job.id === target?.id);
    if (!current || current.uid !== target.uid || current.status !== 'done' || !current.watchdog) {
        feedback.textContent = 'The watchdog is unavailable for this Job.';
        return false;
    }
    if (pendingWatchdogActions.has(current.uid)) {
        feedback.textContent = 'A watchdog action is already pending for this Job.';
        return false;
    }
    const priorWatchdog = current.watchdog;
    const buttons = controls.querySelectorAll('button');
    const report = message => {
        if (controls.id !== 'job-watchdog-controls' || activeJobId === current.id) feedback.textContent = message;
    };
    pendingWatchdogActions.add(current.uid);
    buttons.forEach(button => { button.disabled = true; });
    feedback.textContent = body.action === 'snooze' ? 'Snoozing watchdog…' : 'Re-pinging agent…';
    try {
        const updated = await postJobAction(`/api/jobs/${current.id}/watchdog/actions`, body);
        const latest = jobsData.find(job => job.id === current.id);
        // A newer snapshot or event always takes precedence over the action response.
        if (latest?.uid === current.uid && latest.watchdog === priorWatchdog && updated.uid === current.uid) {
            latest.watchdog = updated.watchdog;
            if (activeJobId === latest.id) updateJobWatchdogHeader(latest);
            if (_isJobsListVisible()) renderJobsList();
        }
        report(body.action === 'snooze' ? 'Watchdog snoozed.' : 'Agent re-ping sent.');
        return true;
    } catch (error) {
        report(error.message);
        return false;
    } finally {
        pendingWatchdogActions.delete(current.uid);
        buttons.forEach(button => { button.disabled = false; });
    }
}

function appendJobWatchdogAlert(el, msg) {
    const alert = msg.metadata?.job_watchdog;
    if (!['leader', 'operator'].includes(alert?.stage) || !Number.isSafeInteger(alert.job_id) || alert.job_id < 1
        || typeof alert.job_uid !== 'string' || !alert.job_uid || alert.job_url !== `/?job=${alert.job_id}`
        || dismissedWatchdogAlerts.has(msg.id)) return;
    const target = { id: alert.job_id, uid: alert.job_uid };
    const controls = document.createElement('div');
    controls.className = 'job-watchdog-alert';
    controls.innerHTML = `
        <a class="job-watchdog-link" href="${alert.job_url}">Open Job #${target.id}</a>
        ${alert.stage === 'operator' && window.SESSION_TOKEN ? `<div class="job-watchdog-buttons" role="group" aria-label="Watchdog actions">
            <button class="decision-choice" type="button">Re-ping agent</button>
            <button class="decision-choice" type="button" aria-expanded="false">Snooze watchdog</button>
            <button class="decision-choice" type="button">Leave as-is</button>
        </div>` : ''}
        <div class="job-watchdog-feedback" role="status"></div>`;
    const link = controls.querySelector('a');
    link.addEventListener('click', event => {
        const job = jobsData.find(row => row.id === target.id);
        if (job && job.uid !== target.uid) {
            event.preventDefault();
            controls.querySelector('[role="status"]').textContent = 'This alert no longer matches the linked Job.';
        } else if (job && !(event.ctrlKey || event.metaKey || event.shiftKey || event.altKey)) {
            event.preventDefault();
            void openJobFromBreadcrumb(job.id);
        }
    });
    const [reping, snooze, leave] = controls.querySelectorAll('.job-watchdog-buttons button');
    if (reping) {
        const durations = document.getElementById('job-watchdog-durations').cloneNode(true);
        durations.id = `watchdog-alert-durations-${msg.id}`;
        durations.hidden = true;
        durations.querySelectorAll('button').forEach(button => { button.disabled = false; });
        snooze.setAttribute('aria-controls', durations.id);
        controls.querySelector('[role="status"]').before(durations);
        bindWatchdogSnooze(snooze, controls, () => target);
        reping.addEventListener('click', async () => {
            await runWatchdogAction(target, { action: 'reping' }, controls);
            if (controls.isConnected) reping.focus();
        });
        leave.addEventListener('click', () => {
            dismissedWatchdogAlerts.add(msg.id);
            const destination = el.querySelector('.chat-bubble') || el;
            destination.tabIndex = -1;
            destination.focus({ preventScroll: true });
            controls.remove();
        });
    }
    if (el.classList.contains('system-msg')) el.classList.add('job-watchdog-system-message');
    const text = el.querySelector('.msg-text');
    if (text) text.after(controls);
    else el.append(controls);
}

function closeConvertJobModal() {
    const modal = document.getElementById('convert-job-modal');
    if (modal) modal.classList.add('hidden');
}

// ---------------------------------------------------------------------------
// Delete-Job Lightbox
// ---------------------------------------------------------------------------

function showDeleteJobModal(jobId) {
    let modal = document.getElementById('delete-job-modal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'delete-job-modal';
        modal.className = 'convert-job-modal hidden';
        modal.innerHTML = `
            <div class="convert-job-dialog delete-job-dialog">
                <h3 class="convert-job-title">Delete Job Permanently?</h3>
                <p class="convert-job-subtitle">This removes the job and its messages permanently. This cannot be undone.</p>
                <div class="delete-job-target"></div>
                <div class="convert-job-actions">
                    <button class="convert-job-cancel">Cancel</button>
                    <button class="delete-job-confirm">Delete</button>
                </div>
            </div>`;
        modal.addEventListener('click', (e) => {
            if (e.target === modal) closeDeleteJobModal();
        });
        document.body.appendChild(modal);
    }

    pendingDeleteJobId = jobId;
    const job = jobsData.find(a => a.id === jobId);
    const target = modal.querySelector('.delete-job-target');
    if (target) {
        const title = job?.title || `Job #${jobId}`;
        target.textContent = title;
    }

    const cancelBtn = modal.querySelector('.convert-job-cancel');
    const confirmBtn = modal.querySelector('.delete-job-confirm');
    const newCancel = cancelBtn.cloneNode(true);
    cancelBtn.parentNode.replaceChild(newCancel, cancelBtn);
    const newConfirm = confirmBtn.cloneNode(true);
    confirmBtn.parentNode.replaceChild(newConfirm, confirmBtn);
    newCancel.addEventListener('click', closeDeleteJobModal);
    newConfirm.addEventListener('click', confirmDeleteJobPermanent);

    modal.classList.remove('hidden');
    requestAnimationFrame(() => newConfirm.focus());
}

function closeDeleteJobModal() {
    const modal = document.getElementById('delete-job-modal');
    if (modal) modal.classList.add('hidden');
    pendingDeleteJobId = null;
}

function startJobFromMessage(msgId) {
    showConvertToJobModal(msgId);
}

// ---------------------------------------------------------------------------
// Proposal accept/dismiss/request-changes
// ---------------------------------------------------------------------------

async function acceptProposal(msgId) {
    const msgEl = document.querySelector(`.message[data-id="${msgId}"]`);
    if (!msgEl) return;
    const title = msgEl.dataset.proposalTitle;
    const body = msgEl.dataset.proposalBody;
    const proposalSender = msgEl.dataset.proposalSender;
    if (!title) return;

    try {
        const job = await postJobAction('/api/jobs', {
            title,
            body: body || '',
            type: 'job',
            channel: msgEl.dataset.channel || window.activeChannel,
            created_by: proposalSender,
            anchor_msg_id: msgId,
        });
        if (job && job.id) {
            // Update the proposal card to show "Accepted"
            const card = msgEl.querySelector('.proposal-card');
            if (card) {
                card.classList.add('proposal-resolved');
                const actions = card.querySelector('.proposal-actions');
                if (actions) actions.innerHTML = '<div class="proposal-status-resolved">Accepted</div>';
            }
            if (!jobsData.some(existing => existing.id === job.id)) jobsData.push(job);
            await openJobFromBreadcrumb(job.id);
        }
    } catch (e) {
        window.showActionError('Could not accept the proposal. Please try again.', e);
    }
}

async function dismissProposal(msgId) {
    // Demote on server — converts proposal to regular chat message
    try {
        await fetch(`/api/messages/${msgId}/demote`, {
            method: 'POST',
            headers: { 'X-Session-Token': window.SESSION_TOKEN },
        });
    } catch (e) {
        console.error('Failed to demote proposal:', e);
    }
}

async function requestChangesProposal(msgId) {
    // Demote proposal to chat message, then open a reply to it
    try {
        await fetch(`/api/messages/${msgId}/demote`, {
            method: 'POST',
            headers: { 'X-Session-Token': window.SESSION_TOKEN },
        });
        // Wait briefly for WS edit event to re-render the message as chat
        setTimeout(() => window.startReply(msgId), 200);
    } catch (e) {
        console.error('Failed to request changes on proposal:', e);
    }
}

// ---------------------------------------------------------------------------
// Breadcrumb navigation
// ---------------------------------------------------------------------------

async function openJobFromBreadcrumb(jobId) {
    const job = jobsData.find(a => a.id === jobId);
    if (!job) return;
    window._preserveScroll(() => window.setSidePanelOpen('jobs', true));
    await openJobConversation(jobId);
}

// ---------------------------------------------------------------------------
// Suggestion accept/dismiss in jobs
// ---------------------------------------------------------------------------

async function acceptSuggestion(jobId, msgIndex) {
    try {
        await fetch(`/api/jobs/${jobId}/messages/${msgIndex}/resolve`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
            body: JSON.stringify({ resolution: 'accepted' }),
        });
        // Reload conversation to reflect change
        if (activeJobId === jobId && visibleJobScroll) await loadJobMessages(jobId);
    } catch (e) {
        console.error('Failed to accept suggestion:', e);
    }
}

async function dismissSuggestion(jobId, msgIndex) {
    try {
        await fetch(`/api/jobs/${jobId}/messages/${msgIndex}/resolve`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Session-Token': window.SESSION_TOKEN },
            body: JSON.stringify({ resolution: 'dismissed' }),
        });
        if (activeJobId === jobId && visibleJobScroll) await loadJobMessages(jobId);
    } catch (e) {
        console.error('Failed to dismiss suggestion:', e);
    }
}

// ---------------------------------------------------------------------------
// Permanent delete for archived jobs
// ---------------------------------------------------------------------------

async function deleteJobPermanent(jobId) {
    showDeleteJobModal(jobId);
}

async function confirmDeleteJobPermanent() {
    const jobId = pendingDeleteJobId;
    if (!jobId) return;
    closeDeleteJobModal();
    try {
        const response = await fetch(`/api/jobs/${jobId}?permanent=true`, {
            method: 'DELETE',
            headers: { 'X-Session-Token': window.SESSION_TOKEN },
        });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        forgetDeletedJobScroll(jobId);
        jobsData = jobsData.filter(a => a.id !== jobId);
        renderJobsList();
    } catch (e) {
        console.error('Failed to delete job:', e);
    }
}

function forgetDeletedJobScroll(jobId) {
    if (activeJobId === jobId) showJobsListView();
    jobScrollPositions.delete(jobId);
}

// ---------------------------------------------------------------------------
// Archive trash helpers
// ---------------------------------------------------------------------------

function captureJobCardTops() {
    const tops = new Map();
    document.querySelectorAll('#jobs-list .job-card').forEach((card) => {
        const id = Number(card.dataset.id);
        if (!Number.isFinite(id)) return;
        tops.set(id, card.getBoundingClientRect().top);
    });
    return tops;
}

function animateJobListReflow(prevTops) {
    if (!prevTops || prevTops.size === 0) return;
    const moved = [];
    document.querySelectorAll('#jobs-list .job-card').forEach((card) => {
        const id = Number(card.dataset.id);
        if (!prevTops.has(id)) return;
        const previous = prevTops.get(id);
        const next = card.getBoundingClientRect().top;
        const dy = previous - next;
        if (Math.abs(dy) < 1) return;
        moved.push({ card, dy });
    });
    if (moved.length === 0) return;

    // FLIP: set initial offset (no transition)
    for (const { card, dy } of moved) {
        card.style.transition = 'none';
        card.style.transform = `translateY(${dy}px)`;
    }

    // Force the browser to commit the offset before starting the transition
    void document.body.offsetHeight;

    // Use setTimeout to escape any browser D&D paint suppression logic
    setTimeout(() => {
        for (const { card } of moved) {
            card.style.transition = 'transform 260ms cubic-bezier(0.22, 1, 0.36, 1)';
            card.style.transform = 'translateY(0)';
            const cleanup = () => {
                card.style.transition = '';
                card.style.transform = '';
                card.removeEventListener('transitionend', cleanup);
            };
            card.addEventListener('transitionend', cleanup);
            // Fallback cleanup in case transitionend doesn't fire
            setTimeout(cleanup, 300);
        }
    }, 20);
}

async function deleteArchiveIds(ids, trashZone) {
    const normalizedIds = [...new Set(
        (ids || []).map(id => Number(id)).filter(id => Number.isFinite(id))
    )];
    if (normalizedIds.length === 0) return;
    const prevTops = captureJobCardTops();
    archiveDeleteBatchIds = new Set(normalizedIds);
    const itemsContainer = trashZone.closest('.jobs-group-items');
    if (itemsContainer) {
        for (const id of normalizedIds) {
            const el = itemsContainer.querySelector(`.job-card[data-id="${id}"]`);
            if (el) el.classList.add('archive-removing');
        }
    }
    trashZone.classList.add('chomping');
    const deletedIds = [];
    for (const id of normalizedIds) {
        try {
            const resp = await fetch(`/api/jobs/${id}?permanent=true`, {
                method: 'DELETE',
                headers: { 'X-Session-Token': window.SESSION_TOKEN },
            });
            if (resp.ok) deletedIds.push(id);
        } catch (err) { console.error('Failed to delete job:', err); }
    }
    if (deletedIds.length > 0) {
        const deletedSet = new Set(deletedIds);
        jobsData = jobsData.filter(a => !deletedSet.has(Number(a.id)));
        for (const id of deletedIds) {
            forgetDeletedJobScroll(id);
            delete jobUnread[id];
        }
        renderJobsList();
        animateJobListReflow(prevTops);
        updateJobsBadge();
    }
    setTimeout(() => { trashZone.classList.remove('chomping'); }, 500);
    setTimeout(() => { archiveDeleteBatchIds = null; }, 1200);
}

function updateArchiveTrashHint(container) {
    const trash = container.querySelector('.archive-trash-zone');
    if (!trash) return;
    const count = container.querySelectorAll('.archive-selected').length;
    const hint = trash.querySelector('.archive-trash-hint');
    if (count > 0) {
        trash.classList.add('has-selection');
        hint.textContent = `Delete ${count} selected`;
    } else {
        trash.classList.remove('has-selection');
        hint.textContent = 'Drag here to delete';
    }
}

// ---------------------------------------------------------------------------
// Unread badge helpers
// ---------------------------------------------------------------------------

function syncJobUnreadCache() {
    const validIds = new Set((jobsData || []).map(a => Number(a.id)));
    for (const id of validIds) {
        if (!Object.prototype.hasOwnProperty.call(jobUnread, id)) {
            jobUnread[id] = 0;
        }
    }
    for (const key of Object.keys(jobUnread)) {
        const id = Number(key);
        if (!validIds.has(id)) {
            delete jobUnread[key];
        }
    }
}

function updateJobsBadge() {
    const badge = document.getElementById('jobs-badge');
    if (!badge) return;
    let total = 0;
    for (const count of Object.values(jobUnread)) {
        total += Number(count || 0);
    }
    badge.textContent = total > 99 ? '99+' : String(total);
    badge.classList.toggle('hidden', total === 0);
}

function markJobRead(jobId) {
    if (jobId == null) return;
    jobUnread[jobId] = 0;
    updateJobsBadge();
}

// ---------------------------------------------------------------------------
// Job @mention autocomplete
// ---------------------------------------------------------------------------

function setupJobMentions() {
    const input = document.getElementById('jobs-conv-input-text');
    const menu = document.getElementById('job-mention-menu');
    const button = document.getElementById('job-reply-target-btn');
    if (!input || !menu || !button) return;

    input.addEventListener('input', updateJobMentionMenu);
    button.addEventListener('click', (e) => {
        if (jobRecipientOffset !== null) {
            closeJobMentionMenu();
            button.focus();
            return;
        }
        const offset = e.detail ? e.clientX - button.getBoundingClientRect().left : 0;
        openJobRecipientMenu(offset);
    });
    button.addEventListener('keydown', (e) => {
        if (e.key !== 'ArrowDown') return;
        e.preventDefault();
        openJobRecipientMenu(0);
    });
    const handlePickerKeys = (e) => {
        if (!jobMentionVisible || e.isComposing) return;
        const items = menu.children;
        if (e.key === 'ArrowUp' || e.key === 'ArrowDown') {
            e.preventDefault();
            const step = e.key === 'ArrowUp' ? -1 : 1;
            highlightJobMention(menu, (jobMentionIndex + step + items.length) % items.length);
            items[jobMentionIndex]?.scrollIntoView({ block: 'nearest' });
        } else if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey)) {
            e.preventDefault();
            if (items[jobMentionIndex]) chooseJobMention(items[jobMentionIndex].dataset.name);
        }
    };
    input.addEventListener('keydown', handlePickerKeys);
    menu.addEventListener('keydown', handlePickerKeys);
    document.addEventListener('pointerdown', (e) => {
        if (!jobMentionVisible || menu.contains(e.target) || button.contains(e.target)) return;
        if (jobRecipientOffset === null && input.contains(e.target)) return;
        closeJobMentionMenu();
    });
    window.addEventListener('resize', positionJobRecipientMenu);
}

function closeJobMentionMenu() {
    const menu = document.getElementById('job-mention-menu');
    menu.classList.add('hidden');
    menu.removeAttribute('aria-activedescendant');
    document.getElementById('jobs-conv-input-text').removeAttribute('aria-activedescendant');
    document.getElementById('job-reply-target-btn').setAttribute('aria-expanded', 'false');
    jobMentionVisible = false;
    jobRecipientOffset = null;
}

function positionJobRecipientMenu() {
    if (jobRecipientOffset === null) return;
    const menu = document.getElementById('job-mention-menu');
    const composer = menu.parentElement.getBoundingClientRect();
    const panel = document.getElementById('jobs-panel').getBoundingClientRect();
    const button = document.getElementById('job-reply-target-btn').getBoundingClientRect();
    const gap = 4;
    const inset = 8;
    const width = Math.min(224, composer.width - 2 * inset);
    const anchor = button.left - composer.left + jobRecipientOffset;
    menu.style.width = `${width}px`;
    menu.style.left = `${Math.max(inset, Math.min(anchor, composer.width - width - inset))}px`;
    menu.style.bottom = `${composer.bottom - button.top + gap}px`;
    menu.style.maxHeight = `${Math.max(0, Math.min(200, button.top - panel.top - gap - inset))}px`;
}

function highlightJobMention(menu, index) {
    jobMentionIndex = index;
    Array.from(menu.children).forEach((row, i) => {
        row.classList.toggle('active', i === index);
    });
    const control = jobRecipientOffset === null ? document.getElementById('jobs-conv-input-text') : menu;
    control.setAttribute('aria-activedescendant', menu.children[index].id);
}

function openJobRecipientMenu(offset) {
    const options = getJobRecipientOptions();
    if (!activeJobId || options.length === 0) return;
    const selected = _normalizeJobRecipient(jobReplyTargets[activeJobId], options);
    options.sort((a, b) => a.label.localeCompare(b.label, undefined, { sensitivity: 'base', numeric: true })
        || a.name.localeCompare(b.name));
    closeJobMentionMenu();
    jobRecipientOffset = offset;
    showJobMentionMenu(options, 0, selected);
    positionJobRecipientMenu();
    document.getElementById('job-reply-target-btn').setAttribute('aria-expanded', 'true');
    document.getElementById('job-mention-menu').focus({ preventScroll: true });
}

function updateJobMentionMenu() {
    const input = document.getElementById('jobs-conv-input-text');
    const text = input.value;
    const cursor = input.selectionStart;

    let atPos = -1;
    for (let i = cursor - 1; i >= 0; i--) {
        if (text[i] === '@') { atPos = i; break; }
        if (!/[\w\-\s]/.test(text[i])) break;
        if (cursor - i > 30) break;
    }

    if (atPos < 0 || (atPos > 0 && /\w/.test(text[atPos - 1]))) {
        closeJobMentionMenu();
        return;
    }

    const query = text.slice(atPos + 1, cursor).toLowerCase();
    jobMentionStart = atPos;

    const candidates = window.getMentionCandidates();
    const matches = candidates.filter(c =>
        c.name.toLowerCase().includes(query) || c.label.toLowerCase().includes(query)
    );

    if (matches.length === 0) {
        closeJobMentionMenu();
        return;
    }

    const index = jobRecipientOffset === null ? Math.min(jobMentionIndex, matches.length - 1) : 0;
    if (jobRecipientOffset !== null) closeJobMentionMenu();
    showJobMentionMenu(matches, index);
}

function showJobMentionMenu(matches, index, selectedRecipient) {
    const menu = document.getElementById('job-mention-menu');
    const isRecipient = jobRecipientOffset !== null;
    menu.classList.toggle('job-recipient-menu', isRecipient);
    menu.setAttribute('aria-label', isRecipient ? 'Reply target' : 'Agents');
    if (!isRecipient) {
        for (const property of ['width', 'left', 'bottom', 'max-height']) menu.style.removeProperty(property);
    }
    menu.replaceChildren();
    matches.forEach((item, i) => {
        const row = document.createElement('div');
        row.id = `job-mention-option-${i}`;
        row.className = 'mention-item';
        row.setAttribute('role', 'option');
        const selected = item.name === selectedRecipient;
        row.setAttribute('aria-selected', String(selected));
        row.dataset.name = item.name;
        const dot = document.createElement('span');
        dot.className = 'mention-dot';
        dot.style.background = item.color || 'var(--accent)';
        const label = document.createElement('span');
        label.className = 'mention-name';
        label.textContent = item.label;
        row.append(dot, label);
        if (selected) {
            const check = document.createElement('span');
            check.className = 'job-recipient-check';
            check.setAttribute('aria-hidden', 'true');
            check.textContent = '✓';
            row.appendChild(check);
        }
        row.addEventListener('mousedown', (e) => e.preventDefault());
        row.addEventListener('click', () => chooseJobMention(item.name));
        row.addEventListener('mouseenter', () => highlightJobMention(menu, i));
        menu.appendChild(row);
    });

    highlightJobMention(menu, index);
    menu.classList.remove('hidden');
    jobMentionVisible = true;
}

function chooseJobMention(name) {
    if (jobRecipientOffset === null) {
        selectJobMention(name);
        return;
    }
    const recipient = _normalizeJobRecipient(name);
    if (activeJobId && recipient) {
        jobReplyTargets[activeJobId] = recipient;
        updateJobReplyTargetUI();
    }
    closeJobMentionMenu();
    document.getElementById('jobs-conv-input-text').focus();
}

function selectJobMention(name) {
    const input = document.getElementById('jobs-conv-input-text');
    window._lastMentionedAgent = name; // track for future job creation
    const text = input.value;
    const cursor = input.selectionStart;
    const before = text.slice(0, jobMentionStart);
    const after = text.slice(cursor);
    const mention = `@${name} `;
    input.value = before + mention + after;
    trackJobDraftMention(text, input.value);
    const newPos = jobMentionStart + mention.length;
    input.setSelectionRange(newPos, newPos);
    input.focus();
    closeJobMentionMenu();
}

// ---------------------------------------------------------------------------
// Hub subscriptions -- handle job WebSocket events
// ---------------------------------------------------------------------------

Hub.on('jobs', function (event) {
    jobsData = event.data || [];
    const extantIds = new Set(jobsData.map(job => job.id));
    if (activeJobId !== null && !extantIds.has(activeJobId)) forgetDeletedJobScroll(activeJobId);
    for (const id of jobScrollPositions.keys()) {
        if (!extantIds.has(id)) jobScrollPositions.delete(id);
    }
    syncJobUnreadCache();
    updateJobsBadge();
    renderJobsList();
    const active = jobsData.find(job => job.id === activeJobId);
    if (active) updateJobWatchdogHeader(active);
    if (Number.isSafeInteger(linkedJobId) && linkedJobId > 0 && extantIds.has(linkedJobId)) {
        const id = linkedJobId;
        linkedJobId = null;
        void openJobFromBreadcrumb(id);
    }
    // Unhide breadcrumbs that were hidden because jobsData was empty during replay
    _unhideResolvedBreadcrumbs();
});

Hub.on('job', function (event) {
    handleJobEvent(event.action, event.data);
});

// ---------------------------------------------------------------------------
// Init
// ---------------------------------------------------------------------------

function _jobsInit() {
    setupJobsInput();
    setupJobMentions();
    setupJobReopen();
    setupJobScroll();
    bindWatchdogSnooze(document.getElementById('job-watchdog-snooze'),
        document.getElementById('job-watchdog-controls'),
        () => jobsData.find(job => job.id === activeJobId));
}

// ---------------------------------------------------------------------------
// Window exports (for inline onclick handlers in generated HTML)
// ---------------------------------------------------------------------------

window.toggleJobsPanel = toggleJobsPanel;
window.showCreateJob = showCreateJob;
window.jobsBack = jobsBack;
window.toggleJobStatus = toggleJobStatus;
window.openJobConversation = openJobConversation;
window.openJobFromBreadcrumb = openJobFromBreadcrumb;
window.appendJobWatchdogAlert = appendJobWatchdogAlert;
window.sendJobMessage = sendJobMessage;
window.cycleJobReplyTarget = cycleJobReplyTarget;
window.startDeleteJobMessage = startDeleteJobMessage;
window.confirmDeleteJobMessage = confirmDeleteJobMessage;
window.cancelDeleteJobMessage = cancelDeleteJobMessage;
window.startJobFromMessage = startJobFromMessage;
window.acceptProposal = acceptProposal;
window.dismissProposal = dismissProposal;
window.requestChangesProposal = requestChangesProposal;
window.acceptSuggestion = acceptSuggestion;
window.dismissSuggestion = dismissSuggestion;
window.deleteJobPermanent = deleteJobPermanent;
window.showDeleteJobModal = showDeleteJobModal;
window.closeDeleteJobModal = closeDeleteJobModal;
window.submitCreateJob = submitCreateJob;
window.uploadJobImage = uploadJobImage;
window.removeJobAttachment = removeJobAttachment;
window.reorderJobWithinGroup = reorderJobWithinGroup;
window._collapseJobBreadcrumbs = _collapseJobBreadcrumbs;
window.syncJobUnreadCache = syncJobUnreadCache;
window.updateJobsBadge = updateJobsBadge;
window.renderJobsList = renderJobsList;
window.markJobRead = markJobRead;
window.handleJobEvent = handleJobEvent;

window.Jobs = { init: _jobsInit, handleEscape: handleJobEscape, saveScroll: saveJobScroll };
