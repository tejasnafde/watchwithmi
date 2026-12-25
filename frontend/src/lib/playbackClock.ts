import type { MediaState } from '@/types';

/**
 * Where playback should be right now, in seconds.
 *
 * The server sends the live position; `receivedAt` is when it reached this
 * browser. Counting on from there needs no clock sync with the server, and is
 * off only by the one-way network delay, well inside the sync threshold.
 */
export const expectedPosition = (
    media: Pick<MediaState, 'state' | 'timestamp' | 'receivedAt'>,
    now: number = Date.now()
): number => {
    if (media.state !== 'playing' || !media.receivedAt) return media.timestamp;
    return media.timestamp + Math.max(0, now - media.receivedAt) / 1000;
};
