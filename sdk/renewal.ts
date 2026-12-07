// A login is renewed every now and then, and the old one stops working. When two of these programs run
// at once and one renews it, Proton's code in the other would try that with the old login, be refused,
// and sign out: that deletes the new login as well. So it looks here first (see proton.patch).

import { setTimeout as sleep } from 'node:timers/promises';

interface Credentials {
    readonly accessToken: string | undefined;
    load(): Promise<void>;
}

/** Whether another program has renewed the login. This one uses the new one from then on. */
export async function renewedElsewhere(credentials: Credentials, wait = 0): Promise<boolean> {
    const before = credentials.accessToken;
    await sleep(wait); // the other one may have renewed it, but not have saved it yet
    await credentials.load();
    return credentials.accessToken !== before;
}
