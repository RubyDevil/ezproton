// The program that install.sh compiles together with Proton's own CLI. The login, the keys, the cache
// and everything else between here and the SDK come from there.

import path from 'node:path';
import { createInterface } from 'node:readline';

import { FeatureFlags } from '@protontech/drive-sdk';

import { openBrowserUrl } from '../cli';
import { getFileMetadata } from '../commands/fileSystem/commandFileSystemUpload';
import { getLocalFileMediaType } from '../commands/fileSystem/mediaType';
import { init } from '../init';
import { freshness } from './freshness.ts';
import { explain, type LocalFile, operations } from './operations.ts';
import { serve } from './serve.ts';

declare const APP_VERSION: string;
declare const SDK_VERSION: string;

const USAGE = `ezproton-drive: gives ezproton access to Proton Drive, through Proton's SDK.
Unofficial: not made by, affiliated with or supported by Proton.

  ezproton-drive login     Sign in, in your browser
  ezproton-drive logout    Sign out, and forget what it knows about your Drive
  ezproton-drive version   Show the versions of this program and the SDK
  ezproton-drive serve     Answer ezproton, which starts this by itself`;

type Session = Awaited<ReturnType<typeof init>>;

async function login({ auth }: Session): Promise<void> {
    // Proton's guidelines ask for this sentence.
    console.log('This is a third-party application not officially supported by Proton.');
    await auth.authViaWeb((url) => {
        openBrowserUrl(url);
        console.log(`Sign in in your browser. If it didn't open, go to:\n  ${url}`);
    });
    console.log('Signed in.');
}

async function logout({ auth, clearCaches }: Session): Promise<void> {
    await auth.logout();
    await clearCaches();
    console.log('Signed out.');
}

async function answer({ auth, clearCaches, config, logger, paths, sdk }: Session): Promise<void> {
    const upToDate = freshness(sdk, path.join(config.appDir, 'position.json'), clearCaches);

    async function find(drivePath: string) {
        if (!auth.isLoggedIn()) {
            throw new Error('You need to login first');
        }
        await upToDate();
        return paths.getNode(drivePath);
    }

    async function read(localPath: string): Promise<LocalFile> {
        type Item = Parameters<typeof getFileMetadata>[1];
        const item = { kind: 'file', localPath, baseName: path.basename(localPath) } as Item;
        const mediaType = getLocalFileMediaType(logger, localPath);
        const metadata = (skipThumbnails: boolean) => getFileMetadata({ skipThumbnails, logger }, item, mediaType);
        // A picture it can't make a thumbnail of is uploaded without one.
        const { file, ...rest } = await metadata(false).catch(() => metadata(true));
        return { ...rest, stream: () => file.stream() };
    }

    process.stdout.on('error', () => {}); // ezproton is gone, and so will this be
    await serve(
        createInterface({ input: process.stdin }),
        (line) => process.stdout.write(`${line}\n`),
        operations({ sdk, find, read }),
    );
}

const COMMANDS: Record<string, (session: Session) => Promise<void>> = { login, logout, serve: answer };

const command = process.argv[2] ?? '';
if (command === 'version') {
    console.log(`${APP_VERSION} ${SDK_VERSION}`);
} else if (!Object.hasOwn(COMMANDS, command)) {
    console.log(USAGE);
    process.exitCode = ['help', '--help', '-h'].includes(command) ? 0 : 1;
} else {
    process.env.PROTON_DRIVE_LOG_LEVEL ??= 'WARNING';
    try {
        const session = await init({
            clientUidPrefix: 'ezproton',
            appVersion: APP_VERSION,
            sdkVersion: SDK_VERSION,
            flags: { [FeatureFlags.DriveSmallFileUpload]: true },
        });
        await COMMANDS[command](session);
        await session.dispose();
        process.exit(0);
    } catch (error) {
        console.error(explain(error));
        process.exit(1);
    }
}
