// The SDK remembers what it saw of Drive, and only Drive's list of events tells it what changed
// since. Proton's CLI reads that list in the background, so its first answers can be out of date.
// Here, nothing is answered before the list was read to its end.

import { readFile, rename, writeFile } from 'node:fs/promises';

import type { ProtonDriveClient } from '@protontech/drive-sdk';

/** How long ago the list may have been read, in milliseconds. Proton's own apps read it this often. */
const FRESH = 30_000;

export function freshness(
    sdk: Pick<ProtonDriveClient, 'getMyFilesRootFolder' | 'iterateEvents'>,
    /** Remembers the last event the cache knows about. */
    file: string,
    clearCaches: () => Promise<unknown>,
    now = Date.now,
): () => Promise<void> {
    let reading: Promise<void> | undefined;
    let startedAt = 0;

    async function read(): Promise<void> {
        const scope = (await sdk.getMyFilesRootFolder()).treeEventScopeId;
        const before = await lastEvent(scope);
        let last = before;
        for await (const event of sdk.iterateEvents(scope, before)) {
            last = event.eventId;
        }
        if (!before) {
            // Nobody knows how old the cache is. This comes after asking for the newest event, so
            // that all that enters the cache from now on is newer than that.
            await clearCaches();
        }
        if (last !== before) {
            // Another one of these programs may be doing the same. Either result is right.
            const temporary = `${file}.${process.pid}`;
            await writeFile(temporary, JSON.stringify({ scope, last }));
            await rename(temporary, file);
        }
    }

    async function lastEvent(scope: string): Promise<string | undefined> {
        try {
            const saved = JSON.parse(await readFile(file, 'utf8'));
            return saved.scope === scope ? saved.last : undefined;
        } catch {
            return undefined;
        }
    }

    return () => {
        if (!reading || now() - startedAt >= FRESH) {
            startedAt = now();
            const current = read();
            reading = current;
            current.catch(() => {
                if (reading === current) {
                    reading = undefined; // the next question tries again
                }
            });
        }
        return reading;
    };
}
