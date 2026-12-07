// What ezproton can ask. Everything that needs Bun or an account comes in through Proton, so the
// tests run without either.

import { createHash } from 'node:crypto';
import { lstat, mkdir, open, readdir, unlink } from 'node:fs/promises';
import path from 'node:path';

import type { NodeEntity, NodeResult, ProtonDriveClient, Thumbnail, UploadMetadata } from '@protontech/drive-sdk';

export interface Proton {
    sdk: Pick<
        ProtonDriveClient,
        | 'createFolder'
        | 'getFileDownloader'
        | 'getFileRevisionUploader'
        | 'getFileUploader'
        | 'getNode'
        | 'iterateEvents'
        | 'iterateFolderChildren'
        | 'iterateNodes'
        | 'moveNodes'
        | 'renameNode'
        | 'restoreNodes'
        | 'trashNodes'
    >;
    /** The item at a path like /my-files/a/b or /my-files/<uid>. */
    find(drivePath: string): Promise<NodeEntity>;
    /** What has to be known about a local file to upload it. */
    read(localPath: string): Promise<LocalFile>;
}

export interface LocalFile {
    metadata: UploadMetadata;
    thumbnails: Thumbnail[];
    stream(): ReadableStream;
}

export interface Request {
    /** Tells ezproton that this many more bytes went over. Less than 0: those will go again. */
    progress(bytes: number): void;
    signal: AbortSignal;
}

/** Why each item failed: null if it didn't. */
type Reasons = Record<string, string | null>;

/** How many files a request transfers at the same time, like Proton's own CLI. */
const TRANSFERS = 5;

/** How many changed items are reported at once. After a big upload there can be very many. */
const CHANGES = 500;

// They have no content to download. Proton's CLI skips them too.
const PROTON_DOCUMENT = /^application\/vnd\.proton\.(doc|sheet)$/;

export function operations({ sdk, find, read }: Proton) {
    const children = (folder: NodeEntity, signal: AbortSignal) =>
        Array.fromAsync(sdk.iterateFolderChildren(folder, undefined, signal));

    /** Does something to many items. One that isn't found doesn't stop the others. */
    async function each(paths: string[], change: (nodes: NodeEntity[]) => AsyncIterable<NodeResult>) {
        const reasons: Reasons = {};
        const found = new Map<string, string>();
        const nodes: NodeEntity[] = [];
        for (const drivePath of paths) {
            reasons[drivePath] = 'Proton gave no answer';
            try {
                const node = await find(drivePath);
                found.set(node.uid, drivePath);
                nodes.push(node);
            } catch (error) {
                reasons[drivePath] = explain(error);
            }
        }
        if (nodes.length) {
            for await (const result of change(nodes)) {
                reasons[found.get(result.uid)!] = result.ok ? null : explain(result.error);
            }
        }
        return reasons;
    }

    async function upload({ files, parent }: { files: string[]; parent: string }, { progress, signal }: Request) {
        const target = await find(parent);
        const atOnce = slots(TRANSFERS);
        const failed: Reasons = {};

        async function put(localPath: string, folder: NodeEntity): Promise<void> {
            try {
                const info = await lstat(localPath);
                if (info.isFile()) {
                    await atOnce(() => putFile(localPath, folder));
                } else if (info.isDirectory()) {
                    const [made, names] = await atOnce(() =>
                        Promise.all([makeFolder(folder, path.basename(localPath)), readdir(localPath)]),
                    );
                    await Promise.all(names.map((name) => put(path.join(localPath, name), made)));
                } else {
                    throw new Error('not a file or folder');
                }
            } catch (error) {
                failed[localPath] = explain(error);
            }
        }

        async function makeFolder(parentNode: NodeEntity, name: string): Promise<NodeEntity> {
            signal.throwIfAborted();
            try {
                return await sdk.createFolder(parentNode, name);
            } catch (error) {
                return sdk.getNode(takenBy(error));
            }
        }

        async function putFile(localPath: string, folder: NodeEntity): Promise<void> {
            signal.throwIfAborted();
            const { metadata, thumbnails, stream } = await read(localPath);
            const onProgress = steps(progress);
            try {
                const uploader = await sdk.getFileUploader(folder, path.basename(localPath), metadata, signal);
                await (await uploader.uploadFromStream(stream(), thumbnails, onProgress)).completion();
            } catch (error) {
                const existing = await sdk.getNode(takenBy(error));
                if (existing.activeRevision?.claimedDigests?.sha1 === metadata.expectedSha1) {
                    return;
                }
                const uploader = await sdk.getFileRevisionUploader(existing, metadata, signal);
                await (await uploader.uploadFromStream(stream(), thumbnails, onProgress)).completion();
            }
        }

        await Promise.all(files.map((localPath) => put(localPath, target)));
        return failed;
    }

    async function download({ paths, folder }: { paths: string[]; folder: string }, { progress, signal }: Request) {
        const atOnce = slots(TRANSFERS);
        const failed: Reasons = {};

        async function get(node: NodeEntity, into: string): Promise<void> {
            const localPath = path.join(into, localName(node));
            if (node.type === 'folder') {
                const inside = await atOnce(async () => {
                    await mkdir(localPath);
                    return children(node, signal);
                });
                await Promise.all(inside.map((child) => tryTo(child.uid, () => get(child, localPath))));
            } else if (!PROTON_DOCUMENT.test(node.mediaType ?? '')) {
                await atOnce(() => getFile(node, localPath));
            }
        }

        async function getFile(node: NodeEntity, localPath: string): Promise<void> {
            signal.throwIfAborted();
            const downloader = await sdk.getFileDownloader(node, signal);
            const hash = createHash('sha1');
            const file = await open(localPath, 'wx');
            try {
                const stream = new WritableStream<Uint8Array>({
                    async write(chunk) {
                        hash.update(chunk);
                        await file.writeFile(chunk);
                    },
                });
                await downloader.downloadToStream(stream, steps(progress)).completion();
                const claimed = node.activeRevision?.claimedDigests;
                if (claimed?.sha1Verified && claimed.sha1 !== hash.digest('hex')) {
                    throw new Error("the content doesn't match its checksum");
                }
            } catch (error) {
                await unlink(localPath);
                throw error;
            } finally {
                await file.close();
            }
        }

        async function tryTo(what: string, work: () => Promise<void>): Promise<void> {
            try {
                await work();
            } catch (error) {
                failed[what] = explain(error);
            }
        }

        await Promise.all(paths.map((drivePath) => tryTo(drivePath, async () => get(await find(drivePath), folder))));
        return failed;
    }

    /**
     * The items that changed on Drive after the event `since`, as they are now, up to the event `last`.
     * Without `since`: nothing but the newest event.
     */
    async function changes({ since }: { since?: string }, { signal }: Request) {
        const { treeEventScopeId } = await find('/my-files');
        const uids = new Set<string>();
        let last = since;
        let all = false; // the events don't go back that far: anything can have changed
        for await (const event of sdk.iterateEvents(treeEventScopeId, since, signal)) {
            const type: string = event.type;
            last = event.eventId;
            all ||= type === 'tree_refresh';
            if ('nodeUid' in event) {
                uids.add(event.nodeUid);
            }
            if (uids.size === CHANGES) {
                break;
            }
        }
        const nodes = await Array.fromAsync(sdk.iterateNodes([...uids], signal));
        return { last, all, more: uids.size === CHANGES, nodes };
    }

    return {
        info: ({ path: drivePath }: { path: string }) => find(drivePath),
        list: async ({ path: drivePath }: { path: string }, { signal }: Request) =>
            children(await find(drivePath), signal),
        create: async ({ parent, name }: { parent: string; name: string }) =>
            (await sdk.createFolder(await find(parent), name)).uid,
        rename: async ({ path: drivePath, name }: { path: string; name: string }) => {
            await sdk.renameNode(await find(drivePath), name);
        },
        move: async ({ paths, parent }: { paths: string[]; parent: string }) => {
            const target = await find(parent);
            return each(paths, (nodes) => sdk.moveNodes(nodes, target));
        },
        trash: ({ paths }: { paths: string[] }) => each(paths, (nodes) => sdk.trashNodes(nodes)),
        restore: ({ paths }: { paths: string[] }) => each(paths, (nodes) => sdk.restoreNodes(nodes)),
        upload,
        download,
        changes,
    };
}

/** An error in one line, with the system's code for it: ezproton goes by those to decide on a retry. */
export function explain(error: unknown): string {
    const { message, code, cause } = error as { message?: string; code?: unknown; cause?: { code?: unknown } };
    const symbol = [code, cause?.code].find((value) => typeof value === 'string');
    const text = (message || String(error)).replace(/\s+/g, ' ');
    return symbol && !text.includes(symbol as string) ? `${text} (${symbol})` : text;
}

/** The item that already has the name, if that's what the error is about. Throws any other error. */
function takenBy(error: unknown): string {
    const uid = (error as { existingNodeUid?: string }).existingNodeUid;
    if (!uid) {
        throw error;
    }
    return uid;
}

/** Drive allows names that would lead out of the folder. */
function localName(node: NodeEntity): string {
    const name = node.name.ok ? node.name.value : '';
    if (['', '.', '..'].includes(name) || /[/\0]/.test(name)) {
        throw new Error(`this computer doesn't allow the name ${JSON.stringify(name)}`);
    }
    return name;
}

/** The SDK reports how much of a file is done; this passes on how much was added. */
function steps(progress: (bytes: number) => void) {
    let before = 0;
    return (total: number) => {
        progress(total - before);
        before = total;
    };
}

/** Runs what it's given, but only so many at the same time. */
function slots(count: number) {
    const waiting: (() => void)[] = [];
    return async <T>(work: () => Promise<T>): Promise<T> => {
        if (count > 0) {
            count--;
        } else {
            await new Promise<void>((resolve) => waiting.push(resolve));
        }
        try {
            return await work();
        } finally {
            const next = waiting.shift();
            if (next) {
                next();
            } else {
                count++;
            }
        }
    };
}
