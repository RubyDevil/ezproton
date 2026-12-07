// Tests for the parts of ezproton-drive that are ours: node --test tests/sdk.test.ts
// They run against a Drive in memory that behaves like Proton's SDK. No account, no network, no Bun.

import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { once } from 'node:events';
import * as fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { PassThrough } from 'node:stream';
import { createInterface } from 'node:readline';
import { beforeEach, afterEach, test } from 'node:test';

import { freshness } from '../sdk/freshness.ts';
import { explain, operations } from '../sdk/operations.ts';
import { renewedElsewhere } from '../sdk/renewal.ts';
import { serve } from '../sdk/serve.ts';

const sha1 = (data: string | Uint8Array) => createHash('sha1').update(data).digest('hex');

class NameTaken extends Error {
    existingNodeUid: string;
    constructor(uid: string) {
        super('A file or folder with that name already exists');
        this.existingNodeUid = uid;
    }
}

/** A Drive in memory, with the methods of the SDK that ezproton-drive uses. */
class FakeSdk {
    nodes = new Map<string, any>();
    transfers = 0;
    mostTransfers = 0;
    failing = new Map<string, Error>(); // by name: what transferring or changing it gives
    revisions: string[] = [];
    /** Called in the middle of each transfer. */
    during = async (_name: string, _signal: AbortSignal) => {};

    constructor() {
        this.add(null, 'my-files', 'folder', '', { treeEventScopeId: 'volume' });
    }

    add(parent: any, name: string, type = 'file', content = '', more = {}) {
        const uid = `uid-${this.nodes.size}`;
        const node = { uid, parentUid: parent?.uid, name: { ok: true, value: name }, type, content, ...more };
        this.nodes.set(uid, node);
        if (type === 'file') {
            this.setContent(node, content);
        }
        return node;
    }

    setContent(node: any, content: string) {
        node.content = content;
        node.activeRevision = { claimedDigests: { sha1: sha1(content), sha1Verified: true } };
    }

    get root() {
        return this.nodes.get('uid-0');
    }

    events: any[] = [{ eventId: 'e0', type: 'node_created', nodeUid: 'uid-0' }];

    async *iterateEvents(scope: string, since?: string) {
        assert.equal(scope, 'volume');
        if (!since) {
            yield { eventId: this.events.at(-1).eventId, type: 'fast_forward' };
            return;
        }
        yield* this.events.slice(this.events.findIndex((event) => event.eventId === since) + 1);
    }

    async *iterateNodes(uids: string[]) {
        for (const uid of uids) {
            yield this.nodes.get(uid) ?? { missingUid: uid };
        }
    }

    inside(folder: any) {
        return [...this.nodes.values()].filter((node) => node.parentUid === folder.uid && !node.trashed);
    }

    find = async (drivePath: string) => {
        let node = this.root;
        for (const part of drivePath.split('/').slice(2)) {
            node = this.nodes.get(part) ?? this.inside(node).find((child) => child.name.value === part);
            if (!node) {
                throw new Error(`Node not found: ${part}`);
            }
        }
        return node;
    };

    /** Everything below a folder, as { path: content }. */
    tree(folder: any, prefix = ''): Record<string, string> {
        return Object.assign(
            {},
            ...this.inside(folder).map((node) =>
                node.type === 'folder'
                    ? { [`${prefix}${node.name.value}/`]: '', ...this.tree(node, `${prefix}${node.name.value}/`) }
                    : { [prefix + node.name.value]: node.content },
            ),
        );
    }

    getNode = async (uid: string) => this.nodes.get(uid);

    async *iterateFolderChildren(folder: any) {
        yield* this.inside(folder);
    }

    private free(parent: any, name: string) {
        const taken = this.inside(parent).find((node) => node.name.value === name);
        if (taken) {
            throw new NameTaken(taken.uid);
        }
    }

    async createFolder(parent: any, name: string) {
        const failure = this.failing.get(name);
        if (failure) {
            throw failure;
        }
        this.free(parent, name);
        return this.add(parent, name, 'folder');
    }

    async renameNode(node: any, name: string) {
        node.name.value = name;
        return node;
    }

    private async *change(nodes: any[], change: (node: any) => void) {
        // In another order than asked: the SDK doesn't promise one.
        for (const node of nodes.toReversed()) {
            const error = this.failing.get(node.name.value);
            if (error) {
                yield { uid: node.uid, ok: false, error };
            } else {
                change(node);
                yield { uid: node.uid, ok: true };
            }
        }
    }

    moveNodes = (nodes: any[], parent: any) => this.change(nodes, (node) => (node.parentUid = parent.uid));
    trashNodes = (nodes: any[]) => this.change(nodes, (node) => (node.trashed = true));
    restoreNodes = (nodes: any[]) => this.change(nodes, (node) => (node.trashed = false));

    private async transfer(name: string, signal: AbortSignal, onProgress: (bytes: number) => void, size: number) {
        this.mostTransfers = Math.max(this.mostTransfers, ++this.transfers);
        try {
            onProgress(size);
            await new Promise((resolve) => setTimeout(resolve, 2));
            await this.during(name, signal);
            signal.throwIfAborted();
            const failure = this.failing.get(name);
            if (failure) {
                throw failure;
            }
        } finally {
            this.transfers--;
        }
    }

    private uploader(name: string, metadata: any, signal: AbortSignal, finish: (content: string) => void) {
        return {
            uploadFromStream: async (stream: ReadableStream, _: unknown, onProgress: (bytes: number) => void) => ({
                completion: async () => {
                    const content = await new Response(stream).text();
                    await this.transfer(name, signal, onProgress, content.length);
                    assert.equal(sha1(content), metadata.expectedSha1);
                    finish(content);
                },
            }),
        };
    }

    async getFileUploader(parent: any, name: string, metadata: any, signal: AbortSignal) {
        return this.uploader(name, metadata, signal, (content) => {
            this.free(parent, name);
            this.add(parent, name, 'file', content);
        });
    }

    async getFileRevisionUploader(node: any, metadata: any, signal: AbortSignal) {
        return this.uploader(node.name.value, metadata, signal, (content) => {
            this.revisions.push(node.name.value);
            this.setContent(node, content);
        });
    }

    async getFileDownloader(node: any, signal: AbortSignal) {
        return {
            downloadToStream: (stream: WritableStream, onProgress: (bytes: number) => void) => ({
                completion: async () => {
                    const writer = stream.getWriter();
                    const data = new TextEncoder().encode(node.content);
                    await writer.write(data.subarray(0, 3));
                    await this.transfer(node.name.value, signal, onProgress, data.length);
                    await writer.write(data.subarray(3));
                },
            }),
        };
    }
}

let sdk: FakeSdk;
let drive: any;
let folder: string;
let request: { signal: AbortSignal; progress(bytes: number): void };
let bytes: number[];
let abort: AbortController;

beforeEach(async () => {
    sdk = new FakeSdk();
    const read = async (file: string) => {
        const content = await fs.readFile(file);
        return {
            metadata: { mediaType: '', expectedSize: content.length, expectedSha1: sha1(content) },
            thumbnails: [],
            stream: () => new Blob([content]).stream(),
        };
    };
    drive = operations({ sdk: sdk as any, find: sdk.find, read });
    folder = await fs.mkdtemp(path.join(os.tmpdir(), 'ezproton-sdk-test-'));
    bytes = [];
    abort = new AbortController();
    request = { signal: abort.signal, progress: (more) => bytes.push(more) };
});

afterEach(() => fs.rm(folder, { recursive: true }));

async function write(files: Record<string, string>) {
    for (const [name, content] of Object.entries(files)) {
        await fs.mkdir(path.dirname(path.join(folder, name)), { recursive: true });
        await fs.writeFile(path.join(folder, name), content);
    }
}

async function written(): Promise<Record<string, string>> {
    const found: Record<string, string> = {};
    for (const entry of await fs.readdir(folder, { recursive: true, withFileTypes: true })) {
        const full = path.join(entry.parentPath, entry.name);
        const name = path.relative(folder, full);
        Object.assign(found, entry.isDirectory() ? { [`${name}/`]: '' } : { [name]: await fs.readFile(full, 'utf8') });
    }
    return found;
}

// --- looking things up and changing them ----------------------------------------------------

test('info and list give the nodes as the SDK has them', async () => {
    const music = sdk.add(sdk.root, 'Music', 'folder');
    const song = sdk.add(music, 'a.mp3');
    assert.equal(await drive.info({ path: '/my-files/Music/a.mp3' }), song);
    assert.deepEqual(await drive.list({ path: '/my-files/Music' }, request), [song]);
    await assert.rejects(drive.info({ path: '/my-files/nope' }), /Node not found: nope/);
});

test('create gives the ID of the new folder, and says when the name is taken', async () => {
    const uid = await drive.create({ parent: '/my-files', name: 'New' });
    assert.equal((await sdk.find('/my-files/New')).uid, uid);
    await assert.rejects(drive.create({ parent: '/my-files', name: 'New' }), /already exists/);
});

test('rename', async () => {
    const node = sdk.add(sdk.root, 'old');
    await drive.rename({ path: `/my-files/${node.uid}`, name: 'new' });
    assert.equal(node.name.value, 'new');
});

test('changes to many items say for each whether it worked', async () => {
    const target = sdk.add(sdk.root, 'target', 'folder');
    const [a, b, c] = ['a', 'b', 'c'].map((name) => sdk.add(sdk.root, name));
    sdk.failing.set('b', new Error('refused'));
    const paths = ['/my-files/a', '/my-files/b', '/my-files/gone', '/my-files/c'];
    const expected = {
        '/my-files/a': null,
        '/my-files/b': 'refused',
        '/my-files/gone': 'Node not found: gone',
        '/my-files/c': null,
    };
    assert.deepEqual(await drive.move({ paths, parent: '/my-files/target' }), expected);
    assert.deepEqual([a, b, c].map((node) => node.parentUid), [target.uid, sdk.root.uid, target.uid]);

    const byUid = [a, c].map((node) => `/my-files/${node.uid}`);
    const worked = { [byUid[0]]: null, [byUid[1]]: null };
    assert.deepEqual(await drive.trash({ paths: byUid }), worked);
    assert.deepEqual([a.trashed, c.trashed], [true, true]);
    assert.deepEqual(await drive.restore({ paths: byUid }), worked);
    assert.deepEqual([a.trashed, c.trashed], [false, false]);
});

test('an item the SDK says nothing about counts as failed, and nothing is asked about nothing', async () => {
    sdk.add(sdk.root, 'a');
    let asked = 0;
    sdk.trashNodes = async function* () {
        asked++;
    } as any;
    assert.deepEqual(await drive.trash({ paths: ['/my-files/a'] }), { '/my-files/a': 'Proton gave no answer' });
    assert.deepEqual(await drive.trash({ paths: ['/my-files/b'] }), { '/my-files/b': 'Node not found: b' });
    assert.equal(asked, 1);
});

// --- what changed on Drive ------------------------------------------------------------------

test('changes are the items as they are now, each of them once', async () => {
    const { last, ...nothing } = await drive.changes({}, request);
    assert.deepEqual(nothing, { all: false, more: false, nodes: [] });
    assert.deepEqual(await drive.changes({ since: last }, request), { last, ...nothing });

    const song = sdk.add(sdk.root, 'song');
    sdk.events.push(
        { eventId: 'e1', type: 'node_created', nodeUid: song.uid },
        { eventId: 'e2', type: 'node_deleted', nodeUid: 'gone' },
        { eventId: 'e3', type: 'node_updated', nodeUid: song.uid },
        { eventId: 'e4', type: 'fast_forward' },
    );
    const nodes = [song, { missingUid: 'gone' }];
    assert.deepEqual(await drive.changes({ since: last }, request), { last: 'e4', all: false, more: false, nodes });
});

test('many changes come in parts', async () => {
    for (let n = 1; n <= 1200; n++) {
        sdk.events.push({ eventId: `e${n}`, type: 'node_deleted', nodeUid: `n${n}` });
    }
    const parts = [];
    let part: { last?: string; more: boolean; nodes: any[] } = { last: 'e0', more: true, nodes: [] };
    while (part.more) {
        part = await drive.changes({ since: part.last }, request);
        parts.push(part.nodes.map((node) => node.missingUid));
    }
    assert.deepEqual(parts.map((part) => part.length), [500, 500, 200]);
    assert.equal(new Set(parts.flat()).size, 1200);
});

test('it says so when the events do not go back far enough', async () => {
    sdk.events.push({ eventId: 'e9', type: 'tree_refresh' });
    assert.deepEqual(await drive.changes({ since: 'e0' }, request), { last: 'e9', all: true, more: false, nodes: [] });
});

// --- uploads --------------------------------------------------------------------------------

const upload = (...names: string[]) =>
    drive.upload({ files: names.map((name) => path.join(folder, name)), parent: '/my-files' }, request);

test('files and folders are uploaded, into folders that exist too', async () => {
    const files = { 'one.txt': '1', 'dir/two.txt': '22', 'dir/sub/three.txt': '333', 'dir/[odd]*?.txt': 'odd' };
    await write(files);
    await fs.mkdir(path.join(folder, 'dir/empty'));
    sdk.add(sdk.add(sdk.root, 'dir', 'folder'), 'there.txt', 'file', 'stays');
    assert.deepEqual(await upload('one.txt', 'dir'), {});
    assert.deepEqual(sdk.tree(sdk.root), { ...files, 'dir/': '', 'dir/sub/': '', 'dir/empty/': '', 'dir/there.txt': 'stays' });
    assert.equal(bytes.reduce((a, b) => a + b), 9);
});

test('a file that exists gets a new version, unless the content is the same', async () => {
    await write({ same: 'same', changed: 'new' });
    sdk.add(sdk.root, 'same', 'file', 'same');
    const changed = sdk.add(sdk.root, 'changed', 'file', 'old');
    assert.deepEqual(await upload('same', 'changed'), {});
    assert.deepEqual(sdk.revisions, ['changed']);
    assert.equal(sdk.nodes.get(changed.uid).content, 'new');
    assert.equal(bytes.filter((more) => more < 0).length, 0);
});

test('what fails to upload is named, and the rest goes on', async () => {
    await write({ good: 'good', 'dir/good': 'good', 'dir/bad': 'bad', 'nodir/a': 'a' });
    await fs.symlink('good', path.join(folder, 'link'));
    sdk.failing.set('bad', new Error('refused'));
    sdk.failing.set('nodir', new Error('no folder'));
    const failed = await upload('good', 'dir', 'nodir', 'link', 'missing');
    const named = Object.fromEntries(Object.entries(failed).map(([name, why]) => [path.relative(folder, name), why]));
    assert.match(named.missing as string, /ENOENT/);
    delete named.missing;
    assert.deepEqual(named, { 'dir/bad': 'refused', nodir: 'no folder', link: 'not a file or folder' });
    assert.deepEqual(sdk.tree(sdk.root), { good: 'good', 'dir/': '', 'dir/good': 'good' });
});

test('only a few files are transferred at once, and all of them in the end', async () => {
    const files = Object.fromEntries(Array.from({ length: 30 }, (_, n) => [`d${n % 3}/f${n}`, `${n}`]));
    await write(files);
    assert.deepEqual(await upload('d0', 'd1', 'd2'), {});
    assert.equal(sdk.mostTransfers, 5);
    assert.deepEqual(sdk.tree(sdk.root), { ...files, 'd0/': '', 'd1/': '', 'd2/': '' });
});

test('a stopped upload starts nothing new', async () => {
    await write(Object.fromEntries(Array.from({ length: 20 }, (_, n) => [`dir/${n}`, 'x'])));
    await write({ 'dir/sub/x': 'x' });
    sdk.during = async () => abort.abort(new Error('stopped'));
    const failed = await upload('dir');
    assert.equal(Object.keys(failed).length, 21);
    assert.deepEqual(new Set(Object.values(failed)), new Set(['stopped']));
    assert.ok(sdk.mostTransfers <= 5);
    assert.equal(Object.values(sdk.tree(sdk.root)).join(''), '');
});

// --- downloads ------------------------------------------------------------------------------

const download = (...names: string[]) =>
    drive.download({ paths: names.map((name) => `/my-files/${name}`), folder }, request);

test('files and folders arrive under their real names', async () => {
    const dir = sdk.add(sdk.root, 'dir: "x"', 'folder');
    sdk.add(sdk.root, 'a:b?', 'file', 'first');
    sdk.add(sdk.root, 'a?b:', 'file', 'second');
    sdk.add(sdk.add(dir, 'sub', 'folder'), 'back\\slash', 'file', 'deep');
    sdk.add(dir, 'empty', 'folder');
    sdk.add(dir, 'nothing', 'file', '');
    assert.deepEqual(await download('a:b?', 'a?b:', 'dir: "x"'), {});
    assert.deepEqual(await written(), {
        'a:b?': 'first',
        'a?b:': 'second',
        'dir: "x"/': '',
        'dir: "x"/sub/': '',
        'dir: "x"/sub/back\\slash': 'deep',
        'dir: "x"/empty/': '',
        'dir: "x"/nothing': '',
    });
    assert.equal(bytes.reduce((a, b) => a + b), 15);
});

test("what fails to download is named and leaves nothing behind, and the rest goes on", async () => {
    const dir = sdk.add(sdk.root, 'dir', 'folder');
    const bad = sdk.add(dir, 'bad', 'file', 'bad');
    sdk.add(dir, 'good', 'file', 'good');
    sdk.add(sdk.root, 'damaged', 'file', 'damaged').content = 'DAMAGED';
    sdk.failing.set('bad', Object.assign(new Error('fetch failed'), { cause: { code: 'ECONNRESET' } }));
    assert.deepEqual(await download('dir', 'damaged', 'gone'), {
        [bad.uid]: 'fetch failed (ECONNRESET)',
        '/my-files/damaged': "the content doesn't match its checksum",
        '/my-files/gone': 'Node not found: gone',
    });
    assert.deepEqual(await written(), { 'dir/': '', 'dir/good': 'good' });
});

test("a checksum that Proton couldn't verify isn't held against the file", async () => {
    const old = sdk.add(sdk.root, 'old', 'file', 'old');
    old.activeRevision.claimedDigests = { sha1: 'wrong', sha1Verified: false };
    sdk.add(sdk.root, 'older', 'file', 'older').activeRevision = {};
    assert.deepEqual(await download('old', 'older'), {});
    assert.deepEqual(await written(), { old: 'old', older: 'older' });
});

test('names that would lead out of the folder are refused', async () => {
    const names = ['..', '.', '', '../up', 'nul\0'];
    const dir = sdk.add(sdk.root, 'dir', 'folder');
    names.forEach((name) => sdk.add(dir, name, 'file', 'evil'));
    sdk.add(dir, 'undecryptable', 'file', 'x').name = { ok: false, error: new Error('no key') };
    const failed = await download('dir');
    assert.equal(Object.keys(failed).length, names.length + 1);
    Object.values(failed).forEach((why) => assert.match(why as string, /doesn't allow the name/));
    assert.deepEqual(await written(), { 'dir/': '' });
});

test('documents made in Proton Docs and Sheets are passed over, since they have no content', async () => {
    const dir = sdk.add(sdk.root, 'dir', 'folder');
    sdk.add(dir, 'doc', 'file', '', { mediaType: 'application/vnd.proton.doc' });
    sdk.add(dir, 'sheet', 'file', '', { mediaType: 'application/vnd.proton.sheet' });
    sdk.add(dir, 'text', 'file', 'text', { mediaType: 'text/plain' });
    assert.deepEqual(await download('dir'), {});
    assert.deepEqual(await written(), { 'dir/': '', 'dir/text': 'text' });
});

test('a file that is already there is never overwritten', async () => {
    await write({ a: 'mine' });
    sdk.add(sdk.root, 'a', 'file', 'theirs');
    assert.match((await download('a'))['/my-files/a'], /EEXIST/);
    assert.deepEqual(await written(), { a: 'mine' });
});

test('a stopped download leaves no half files', async () => {
    for (let n = 0; n < 12; n++) {
        sdk.add(sdk.root, `f${n}`, 'file', 'content');
    }
    sdk.during = async () => abort.abort(new Error('stopped'));
    const failed = await download(...Array.from({ length: 12 }, (_, n) => `f${n}`));
    assert.equal(Object.keys(failed).length, 12);
    assert.deepEqual(await written(), {});
});

// --- errors ---------------------------------------------------------------------------------

test('errors are explained in one line, with the code of the system', () => {
    assert.equal(explain(new Error('two\n  lines')), 'two lines');
    assert.equal(explain(Object.assign(new Error('closed'), { code: 'EPIPE' })), 'closed (EPIPE)');
    assert.equal(explain(Object.assign(new Error('EPIPE: closed'), { code: 'EPIPE' })), 'EPIPE: closed');
    assert.equal(explain(Object.assign(new Error('refused'), { code: 2501 })), 'refused');
    assert.equal(explain(new TypeError('')), 'TypeError');
    assert.equal(explain('just text'), 'just text');
});

// --- the conversation with ezproton ---------------------------------------------------------

/** A running server: ask() sends a line, next() gives its next one. */
function start(operations: Record<string, any>) {
    const input = new PassThrough();
    const output = new PassThrough({ objectMode: true });
    const ended = serve(createInterface({ input }), (line) => output.write(line), operations);
    return {
        ask: (what: object) =>
            input.write(
                `${JSON.stringify(what).replace(/[^ -~]/g, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, '0')}`)}\n`,
            ),
        next: async () => JSON.parse(output.read() ?? (await once(output, 'readable'), output.read())),
        end: () => (input.end(), ended),
        left: () => output.read(),
    };
}

test('many requests run at the same time, and each gets its own answer', async () => {
    const waiting = Promise.withResolvers<string>();
    const server = start({ slow: () => waiting.promise, fast: async ({ value }: any) => value, none: async () => {} });
    server.ask({ id: 1, do: 'slow' });
    server.ask({ id: 2, do: 'fast', value: 'line\nbreak  ' });
    assert.deepEqual(await server.next(), { id: 2, result: 'line\nbreak  ' });
    server.ask({ id: 3, do: 'none' });
    assert.deepEqual(await server.next(), { id: 3, result: null });
    waiting.resolve('done');
    assert.deepEqual(await server.next(), { id: 1, result: 'done' });
    await server.end();
});

test('errors are answers too', async () => {
    const server = start({ fails: async () => Promise.reject(new Error('refused')) });
    server.ask({ id: 1, do: 'fails' });
    assert.deepEqual(await server.next(), { id: 1, error: 'refused' });
    for (const name of ['nonsense', 'toString']) {
        server.ask({ id: 2, do: name });
        assert.deepEqual(await server.next(), { id: 2, error: `unknown request: ${name}` });
    }
    await server.end();
});

test('progress is added up and not sent for every little bit', async (context) => {
    context.mock.timers.enable({ apis: ['Date'], now: 1_000_000 });
    const server = start({
        transfer: async (_: unknown, { progress }: any) => {
            progress(1);
            progress(10);
            progress(-5);
            context.mock.timers.tick(200);
            progress(100);
            progress(1000);
        },
    });
    server.ask({ id: 7, do: 'transfer' });
    assert.deepEqual(await server.next(), { id: 7, progress: 1 });
    assert.deepEqual(await server.next(), { id: 7, progress: 105 });
    assert.deepEqual(await server.next(), { id: 7, result: null });
    await server.end();
});

const untilStopped = (_: unknown, { signal }: any) =>
    new Promise((_, reject) => signal.addEventListener('abort', () => reject(new Error('stopped'))));

test('one request can be stopped without the others', async () => {
    const server = start({ wait: untilStopped });
    server.ask({ id: 1, do: 'wait' });
    server.ask({ id: 2, do: 'wait' });
    server.ask({ cancel: 99 });
    server.ask({ cancel: 2 });
    assert.deepEqual(await server.next(), { id: 2, error: 'stopped' });
    assert.equal(server.left(), null);
    server.ask({ cancel: 1 });
    assert.deepEqual(await server.next(), { id: 1, error: 'stopped' });
    await server.end();
});

test('when ezproton ends, everything that still runs is stopped first', async () => {
    const server = start({ wait: untilStopped });
    server.ask({ id: 1, do: 'wait' });
    await server.end();
    assert.deepEqual(await server.next(), { id: 1, error: 'stopped' });
});

// --- staying up to date ---------------------------------------------------------------------

class FakeEvents {
    events = ['e1'];
    asked: (string | undefined)[] = [];
    cleared = 0;
    clock = 0;
    scope = 'volume';
    failure: Error | null = null;
    getMyFilesRootFolder = async () => ({ treeEventScopeId: this.scope });

    async *iterateEvents(_: string, since?: string) {
        this.asked.push(since);
        if (this.failure) {
            throw this.failure;
        }
        const newer = since ? this.events.slice(this.events.indexOf(since) + 1) : this.events.slice(-1);
        for (const eventId of newer) {
            yield { eventId };
        }
    }

    start = () =>
        freshness(
            this as any,
            path.join(folder, 'position.json'),
            async () => {
                assert.ok(this.asked.length, 'cleared before the newest event was known');
                this.cleared++;
            },
            () => this.clock,
        );
}

test('the first time, the cache starts empty from the newest event', async () => {
    const events = new FakeEvents();
    await events.start()();
    assert.deepEqual([events.asked, events.cleared], [[undefined], 1]);
    events.events.push('e2', 'e3');
    await events.start()();
    await events.start()();
    assert.deepEqual([events.asked, events.cleared], [[undefined, 'e1', 'e3'], 1]);
    assert.deepEqual(await fs.readdir(folder), ['position.json']);
});

test('a position that is damaged, or of another account, is not used', async () => {
    const events = new FakeEvents();
    await write({ 'position.json': '{"scope": "vol' });
    await events.start()();
    events.scope = 'other';
    await events.start()();
    assert.deepEqual([events.asked, events.cleared], [[undefined, undefined], 2]);
});

test('events are read once for all questions, and again after a while', async () => {
    const events = new FakeEvents();
    const upToDate = events.start();
    await Promise.all([upToDate(), upToDate()]);
    events.clock = 29_999;
    await upToDate();
    assert.equal(events.asked.length, 1);
    events.clock = 30_000;
    await upToDate();
    assert.equal(events.asked.length, 2);
});

test("when the events can't be read there is no answer, and the next question tries again", async () => {
    const events = new FakeEvents();
    const upToDate = events.start();
    events.failure = new Error('offline');
    await assert.rejects(upToDate(), /offline/);
    events.failure = null;
    await upToDate();
    assert.deepEqual([events.asked, events.cleared], [[undefined, undefined], 1]);
});

test('a reading that fails late does not undo a newer one', async () => {
    const events = new FakeEvents();
    const upToDate = events.start();
    const stuck = Promise.withResolvers<any>();
    const root = events.getMyFilesRootFolder;
    events.getMyFilesRootFolder = () => stuck.promise;
    const first = upToDate();
    events.getMyFilesRootFolder = root;
    events.clock = 30_000;
    await upToDate();
    stuck.reject(new Error('late'));
    await assert.rejects(first, /late/);
    await upToDate();
    assert.equal(events.asked.length, 1);
});

// --- a login that two programs share --------------------------------------------------------

test('a login that another program renewed is noticed', async () => {
    const credentials = { accessToken: 'old', stored: 'old', load: async () => void (credentials.accessToken = credentials.stored) };
    assert.equal(await renewedElsewhere(credentials), false);
    setTimeout(() => (credentials.stored = 'new'), 20);
    assert.equal(await renewedElsewhere(credentials, 60), true);
    assert.equal(credentials.accessToken, 'new');
});
