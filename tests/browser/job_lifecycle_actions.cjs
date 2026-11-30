const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = path.join(__dirname, '../../static');
const jobs = fs.readFileSync(path.join(root, 'jobs.js'), 'utf8');
const chat = fs.readFileSync(path.join(root, 'chat.js'), 'utf8');
const between = (source, start, end) => source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));

test('the picker contains only the approved manual proposal writers', () => {
    const ctx = vm.createContext({});
    vm.runInContext(between(jobs, 'const proposalWriterOptions', 'const jobAssignmentRoles'), ctx);
    const options = vm.runInContext('proposalWriterOptions.map(row => [...row])', ctx);
    assert.deepEqual(JSON.parse(JSON.stringify(options)),
        [['antigravity', 'Agy (Default)'], ['claude', 'Claude'], ['codex', 'Codex']]);
});

test('plugin presentation binds to the Job UID and falls back to manual status without a row', () => {
    const ctx = vm.createContext({ jobPresentations: new Map(), renderJobsList() {} });
    vm.runInContext(between(jobs, 'const jobPipelineLabels', '// Message Renderers'), ctx);
    const update = ctx.registerJobPresentation('presentation-plugin', { awaiting_approval: 'Awaiting approval' });
    const job = { id: 7, uid: 'job-abc', status: 'done', lifecycle: { flags: [] } };
    const manual = { filter: 'active_coding', workflow: false, attention: false };
    update([{ id: 7, uid: 'different-job', stage: 'awaiting_approval', attention: true }]);
    assert.deepEqual({ ...ctx.jobPresentation(job) }, manual);
    update([{ id: 7, uid: 'job-abc', stage: 'awaiting_approval', attention: true }]);
    assert.deepEqual({ ...ctx.jobPresentation(job) }, {
        filter: 'awaiting_approval', workflow: true, attention: true, assignments: null,
    });
    update([]);
    assert.deepEqual({ ...ctx.jobPresentation(job) }, manual);
});

test('Job cards distinguish current assignments, known-empty rows, and unavailable snapshots', () => {
    let renders = 0;
    const ctx = vm.createContext({
        jobPresentations: new Map(), renderJobsList() { renders++; },
        document: { querySelector: () => null },
        window: {
            agentConfig: { codex: { label: 'Codex' } },
            escapeHtml: value => value.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;'),
        },
    });
    vm.runInContext(between(jobs, 'const jobPipelineLabels', '// Message Renderers')
        + between(jobs, 'function getJobRecipientOptions', 'function _extractJobMentionTargets'), ctx);
    const update = ctx.registerJobPresentation('presentation-plugin', { 'active_coding': 'Coding', 'done': 'Done' });
    const job = { uid: 'current', id: 7, status: 'done' };
    const row = { id: 7, uid: 'current', stage: 'active_coding' };
    const workers = [
        { name: 'C3', role: 'code', task: 'recovery-identity', state: 'busy' },
        { name: 'Claude', role: 'review', task: 'review "recovery"', state: 'reserved' },
        { name: '<C4>', role: 'spec-review', task: 'recovery-spec', state: 'busy' },
    ];
    const chips = (card = job) => ctx.jobAssignmentChips(card, ctx.jobPresentation(card));
    const online = { kind: 'workflow-coordinator', pluginId: 'presentation-plugin', online: true };
    assert.match(chips({ status: 'open', assignee: 'codex' }),
        /<button[^>]*data-mention-target="codex"[^>]*>Assigned: Codex<\/button>/);
    assert.match(chips({ status: 'open' }), /Waiting for worker/);
    assert.match(chips(), /Waiting for worker/);
    update([{ ...row, uid: 'old', assignments: workers }], online);
    assert.match(chips(), /Waiting for worker/);

    update([{ ...row, assignments: workers }], online);
    const withWorkers = chips();
    assert.match(withWorkers, /C3 · Coding · recovery-identity · In progress/);
    assert.match(withWorkers, /Review: Claude/);
    assert.match(withWorkers, /review &quot;recovery&quot; · Assigned/);
    assert.match(withWorkers, /&lt;C4&gt; · Spec review · recovery-spec · In progress/);
    assert.match(withWorkers, />\+1<\/span>/);
    assert.equal((withWorkers.match(/job-assignment-dot/g) || []).length, 1);
    assert.equal(chips({ ...job, status: 'archived' }), '');

    const rendered = renders;
    update([{ ...row, assignments: workers.map(worker => ({ ...worker })) }], online);
    assert.equal(renders, rendered);
    update([{ ...row, assignments: workers.slice(1) }], online);
    assert.equal(renders, rendered + 1);
    assert.doesNotMatch(chips(), /C3/);
    update([{ ...row, assignments: workers }], { ...online, online: false });
    assert.equal(chips(), '');
    update([{ ...row, assignments: [] }], online);
    assert.match(chips(), /Waiting for worker/);
    update([{ ...row, assignments: null }], online);
    assert.equal(chips(), '');
});

test('status pills select across manual and plugin-presented Jobs while preserving reorder restrictions', () => {
    const document = { getElementById: () => list, createElement: node };
    function node() {
        const children = [];
        const attributes = new Map();
        return {
            children, dataset: {}, classList: { add() {}, toggle() {} },
            set innerHTML(value) { this.html = value; children.length = 0; },
            get innerHTML() { return this.html; },
            appendChild(child) { children.push(child); },
            addEventListener() {},
            setAttribute(name, value) { attributes.set(name, value); },
            getAttribute(name) { return attributes.get(name); },
            matches(selector) { return this.className?.split(' ').includes(selector.slice(1)) ?? false; },
            querySelector(selector) { return children.find(child => child.matches(selector)); },
            querySelectorAll(selector) { return children.filter(child => child.matches(selector)); },
            contains(child) { return children.includes(child); },
            focus() { document.activeElement = this; },
        };
    }
    const list = node();
    const ctx = vm.createContext({
        jobsData: [
            { id: 1, title: 'Manual work "priority" <120', status: 'done', assignee: 'C1', channel: 'project', created_at: 1795856000 },
            { id: 2, title: 'Plan', status: 'open', channel: 'coordination&ops' },
            { id: 3, title: 'Ready', status: 'open' },
            { id: 4, title: 'Cancelled', status: 'archived' },
        ],
        jobPresentations: new Map(), _expandedGroups: new Set(), jobUnread: {},
        _compareJobsForList: (a, b) => a.id - b.id,
        document,
        window: { escapeHtml: value => value.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;') },
    });
    vm.runInContext(between(jobs, 'const jobPipelineLabels', '// Message Renderers')
        + between(jobs, 'function getJobRecipientOptions', 'function _extractJobMentionTargets')
        + between(jobs, 'function renderJobsList', '// Job conversation view'), ctx);
    const jobCards = () => list.children.filter(group => group.className?.startsWith('jobs-group-items'))
        .flatMap(group => group.children[0].children);
    const titleMarkup = cards => cards.map(card => card.innerHTML.match(/<button[^>]*class="job-title job-open"[^>]*>(.*?)<\/button>/)?.[1]);
    const expectedTitles = [
        '<span class="job-id">1</span> <span class="job-channel">#project</span>: Manual work "priority" &lt;120',
        '<span class="job-id">2</span> <span class="job-channel">#coordination&amp;ops</span>: Plan',
        '<span class="job-id">3</span>: Ready',
        '<span class="job-id">4</span>: Cancelled',
    ];
    ctx.renderJobsList();
    assert.deepEqual(titleMarkup(jobCards()), [expectedTitles[1], expectedTitles[2], expectedTitles[0], expectedTitles[3]]);

    const update = ctx.registerJobPresentation('presentation-plugin', { active_coding: 'Active coding', done: 'Done' });
    ctx.jobsData[1].uid = 'plan';
    ctx.jobsData[2].uid = 'ready';
    ctx.jobsData[3].uid = 'cancelled';
    update([
        { uid: 'plan', stage: 'active_coding' },
        { uid: 'ready', stage: 'active_coding' },
        { uid: 'cancelled', stage: 'done' },
    ]);
    const [filters] = list.children;
    const headers = list.children.filter(child => child.className?.startsWith('jobs-group-header'));
    assert.deepEqual(headers.map(header => header.textContent), [
        'Scoping', 'Awaiting approval', 'Active coding (3)', 'In review', 'Done (1)',
    ]);
    assert.deepEqual(filters.children.map(filter => filter.textContent), [
        'All', 'Scoping', 'Awaiting approval', 'Active coding', 'In review', 'Done',
    ]);
    const codingCards = list.children[list.children.indexOf(headers[2]) + 1].children[0].children;
    assert.deepEqual(titleMarkup(jobCards()), expectedTitles);
    assert.deepEqual(codingCards.map(card => card.draggable), [true, false, false]);
    assert.ok(codingCards.every(card => card.innerHTML.includes('>Active coding</span>')));
    assert.match(codingCards[0].innerHTML, /job-card-footer[\s\S]*Assigned: C1/);
    assert.match(codingCards[0].innerHTML, /<time datetime=/);
    assert.match(codingCards[0].innerHTML, /title="Manual work &quot;priority&quot; &lt;120"/);
    assert.doesNotMatch(codingCards[1].innerHTML, /job-card-footer/);
    const [cancelled] = list.children[list.children.indexOf(headers[4]) + 1].children[0].children;
    assert.equal(cancelled.draggable, false);
    assert.match(cancelled.innerHTML, />Done<\/span>/);

    const statusButtons = () => list.children[0].children;
    const pressedLabels = () => statusButtons().filter(button => button.getAttribute('aria-pressed') === 'true')
        .map(button => button.textContent);
    const shownGroups = () => list.children.filter(child => child.className?.startsWith('jobs-group-header'))
        .map(header => header.textContent);
    const toggle = label => {
        const button = statusButtons().find(button => button.textContent === label);
        button.focus();
        button.onclick();
        assert.equal(document.activeElement.textContent, label);
        assert.notEqual(document.activeElement, button);
    };

    assert.deepEqual(pressedLabels(), ['All', 'Scoping', 'Awaiting approval', 'Active coding', 'In review', 'Done']);
    toggle('In review');
    assert.deepEqual(pressedLabels(), ['Scoping', 'Awaiting approval', 'Active coding', 'Done']);
    toggle('In review');
    assert.equal(pressedLabels()[0], 'All');
    toggle('All');
    assert.deepEqual(pressedLabels(), []);
    assert.deepEqual(shownGroups(), []);
    assert.equal(list.querySelector('.jobs-empty').textContent, 'Select a status to see Jobs.');
    toggle('In review');
    assert.equal(list.querySelector('.jobs-empty').textContent, 'No Jobs in the selected statuses.');
    toggle('In review');
    toggle('Done');
    toggle('Active coding');
    assert.deepEqual(pressedLabels(), ['Active coding', 'Done']);
    assert.deepEqual(shownGroups(), ['Active coding (3)', 'Done (1)']);
    toggle('All');
    assert.equal(pressedLabels().length, 6);
    assert.equal(shownGroups().length, 5);
});

function decisionCard(status, result) {
    const requested = [];
    const makeNode = () => ({ classList: { add() {} }, setAttribute() {} });
    const card = {
        children: [],
        querySelector(selector) { return this.children.find(node => node.className === selector.slice(1)); },
        querySelectorAll() { return [button]; },
        appendChild(node) { this.children.push(node); },
        replaceChildren(node) { this.children = [node]; },
    };
    const button = { disabled: false, closest: () => card };
    const ctx = vm.createContext({
        SESSION_TOKEN: 'session', document: { createElement: makeNode },
        window: { async requireOk(response) { if (response.status !== 200) throw new Error('server reply'); } },
        async fetch(path, options) {
            requested.push([path, options.headers, JSON.parse(options.body)]);
            return { status, async json() { return result; } };
        },
    });
    vm.runInContext(between(chat, 'function boundJobDecisionRequest', 'async function resolveDecision'), ctx);
    return { ctx, button, card, requested };
}

test('clarification keeps a reopen decision pending and approval resolves it', async () => {
    const result = { request: { status: 'pending' } };
    const { ctx, button, card, requested } = decisionCard(200, result);
    const msg = { id: 7, metadata: {
        job_reopen: { job_id: 24, job_uid: 'job-abc', expected_version: 8, request_id: 'request-a' },
    } };
    await ctx.resolveBoundJobDecision(msg, 'Needs clarification', button);
    assert.equal(button.disabled, false);
    assert.equal(card.children[0].textContent, 'You chose: Needs clarification');
    result.request.status = 'approved';
    await ctx.resolveBoundJobDecision(msg, 'Approve', button);
    const [[path, headers, body]] = requested;
    assert.equal(path, '/api/jobs/24/reopen-requests/request-a/decision');
    assert.deepEqual({ ...headers }, { 'Content-Type': 'application/json', 'X-Session-Token': 'session' });
    assert.deepEqual(body, { job_uid: 'job-abc', expected_version: 8, decision: 'clarify' });
    assert.equal(requested[1][2].decision, 'approve');
    assert.equal(card.children[0].textContent, 'You chose: Approve');
});

test('a stale Reopen click shows feedback inline and does not retry', async () => {
    const { ctx, button, card, requested } = decisionCard(409, undefined);
    const msg = { id: 7, metadata: {
        job_reopen: { job_id: 24, job_uid: 'job-abc', expected_version: 8, request_id: 'request-a' },
    } };
    await ctx.resolveBoundJobDecision(msg, 'Needs clarification', button);
    await ctx.resolveBoundJobDecision(msg, 'Needs clarification', button);
    const [[path, , body]] = requested;
    assert.equal(path, '/api/jobs/24/reopen-requests/request-a/decision');
    assert.deepEqual(body, { job_uid: 'job-abc', expected_version: 8, decision: 'clarify' });
    assert.equal(requested.length, 1);
    assert.match(card.children[0].textContent, /stale/);
});

test('Job message prefixes use recipient metadata without changing Markdown', () => {
    const mention = '<span class="mention">@c1</span>';
    const htmlByText = {
        '@c1': mention,
        'Plain': 'Plain',
        '@C1 Already addressed': '<span class="mention">@C1</span> Already addressed',
        '@c10 Different handle': '<span class="mention">@c10</span> Different handle',
        'Paragraphs': '<p>First</p><p>Second</p>',
        '- A list': '<ul><li>A list</li></ul>',
    };
    const ctx = vm.createContext({ window: {
        agentConfig: { c1: { identity_id: 'worker-id' } },
        renderMarkdown: text => htmlByText[text],
    } });
    vm.runInContext(between(jobs, 'function renderJobMessageText', 'function appendJobMessage'), ctx);
    const render = ctx.renderJobMessageText;
    assert.equal(render({ text: 'Plain' }), 'Plain');
    assert.equal(render({ text: 'Plain', recipient: '<bad>' }), 'Plain');
    assert.equal(render({ text: 'Plain', recipient_identity: 'unknown' }), 'Plain');
    assert.equal(render({ text: 'Plain', recipient_identity: 'worker-id' }), mention + ' Plain');
    assert.equal(render({ text: 'Plain', recipient_identity: 'old' }, {
        assignee_identity_id: 'old', assignee_name: 'c1',
    }), mention + ' Plain');
    assert.equal(render({ text: 'Plain', assignee: 'c1' }), mention + ' Plain');
    assert.equal(render({ text: '@C1 Already addressed', recipient: 'c1' }), htmlByText['@C1 Already addressed']);
    assert.equal(render({ text: '@c10 Different handle', recipient: 'c1' }), mention + ' ' + htmlByText['@c10 Different handle']);
    assert.equal(render({ text: 'Paragraphs', recipient: 'c1' }), '<p>' + mention + ' First</p><p>Second</p>');
    assert.equal(render({ text: '- A list', recipient: 'c1' }), mention + ' ' + htmlByText['- A list']);
    assert.equal(render({ recipient: 'c1' }), mention);
});
