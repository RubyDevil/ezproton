// How ezproton talks to this program: one JSON object per line, many requests at the same time.
//
//   ezproton asks     {"id": 1, "do": "list", "path": "/my-files/Music"}
//   the answer        {"id": 1, "result": [...]}  or  {"id": 1, "error": "Item not found"}
//   during transfers  {"id": 1, "progress": 65536}
//   to stop one       {"cancel": 1}
//
// ezproton writes only ASCII, with the rest as \uXXXX: some characters in names would end a line here.
// It ends when its input does, so it never outlives ezproton.

import { explain, type Request } from './operations.ts';

// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Operation = (args: any, request: Request) => Promise<unknown>;

/** Progress is passed on at most this often, in milliseconds. */
const PROGRESS_EVERY = 200;

export async function serve(
    lines: AsyncIterable<string>,
    send: (line: string) => void,
    operations: Record<string, Operation>,
): Promise<void> {
    const running = new Map<number, { abort: AbortController; done: Promise<void> }>();

    async function answer(id: number, name: string, args: object, signal: AbortSignal): Promise<void> {
        const reply = (what: object) => send(JSON.stringify({ id, ...what }));
        let bytes = 0;
        let sentAt = 0;
        const progress = (more: number) => {
            bytes += more;
            if (Date.now() - sentAt >= PROGRESS_EVERY) {
                reply({ progress: bytes });
                bytes = 0;
                sentAt = Date.now();
            }
        };
        try {
            if (!Object.hasOwn(operations, name)) {
                throw new Error(`unknown request: ${name}`);
            }
            reply({ result: (await operations[name](args, { progress, signal })) ?? null });
        } catch (error) {
            reply({ error: explain(error) });
        }
    }

    for await (const line of lines) {
        const { id, do: name, cancel, ...args } = JSON.parse(line);
        if (cancel !== undefined) {
            running.get(cancel)?.abort.abort();
            continue;
        }
        const abort = new AbortController();
        const done = answer(id, name, args, abort.signal);
        running.set(id, { abort, done });
        done.then(() => running.delete(id));
    }
    const left = [...running.values()];
    left.forEach(({ abort }) => abort.abort());
    await Promise.all(left.map(({ done }) => done));
}
