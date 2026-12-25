/**
 * Video Synchronization Hook
 * 
 * Handles synchronized video playback across multiple clients
 * Manages play/pause state, seeking, and timestamp synchronization
 */

import { useEffect, useRef, useCallback } from 'react';
import { logger } from '@/lib/logger';
import { expectedPosition } from '@/lib/playbackClock';
import type { MediaState } from '@/types';

interface UseVideoSyncOptions {
    videoRef: React.RefObject<HTMLVideoElement | null>;
    currentMedia: MediaState;
    canControl: boolean;
    onPlayPause: (action: 'play' | 'pause', timestamp: number) => void;
    onSeek: (timestamp: number) => void;
}

export const useVideoSync = ({
    videoRef,
    currentMedia,
    canControl,
    onPlayPause,
    onSeek
}: UseVideoSyncOptions) => {
    // Where the room is now. Changes identity on every server update, which is
    // what re-runs the sync effects below.
    const { state, timestamp, receivedAt } = currentMedia;
    const roomPosition = useCallback(
        () => expectedPosition({ state, timestamp, receivedAt }),
        [state, timestamp, receivedAt]
    );

    // Track if we're updating from socket to prevent feedback loops
    const isUpdatingFromSocket = useRef(false);
    const syncTimeoutRef = useRef<NodeJS.Timeout | undefined>(undefined);
    const socketFlagTimeoutRef = useRef<NodeJS.Timeout | undefined>(undefined);
    const lastSyncTime = useRef<number>(0);

    // Track buffering state to ignore pause/play events caused by buffering
    const isBufferingRef = useRef(false);

    // Track last known valid currentTime to detect buffer reset glitches
    const lastKnownTimeRef = useRef<number>(0);

    // Constants for sync behavior
    const SYNC_THRESHOLD = 1.0; // seconds - only sync if diff > this
    const SYNC_DEBOUNCE = 100; // ms - debounce time for sync operations
    const MIN_SYNC_INTERVAL = 500; // ms - minimum time between syncs

    /**
     * Sync video state (play/pause) with socket events
     */
    const syncPlayState = useCallback(() => {
        if (!videoRef.current || !currentMedia.url) return;

        const video = videoRef.current;

        // Skip if video not ready
        if (video.readyState === 0) {
            logger.debug('Video not ready for sync');
            return;
        }

        isUpdatingFromSocket.current = true;

        try {
            if (currentMedia.state === 'playing' && video.paused) {
                logger.info('Syncing video: PLAY');
                video.play().catch(err => {
                    logger.error('Failed to play video', err);
                });
            } else if (currentMedia.state === 'paused' && !video.paused) {
                logger.info('Syncing video: PAUSE');
                video.pause();

                // Sync timestamp when pausing to ensure everyone is at same point
                const timeDiff = Math.abs(video.currentTime - roomPosition());
                if (timeDiff > SYNC_THRESHOLD) {
                    video.currentTime = roomPosition();
                    logger.debug('Synced timestamp on pause', {
                        from: video.currentTime,
                        to: roomPosition()
                    });
                }
            }
        } finally {
            // Reset flag after a brief delay, clearing any previous timer
            if (socketFlagTimeoutRef.current) {
                clearTimeout(socketFlagTimeoutRef.current);
            }
            socketFlagTimeoutRef.current = setTimeout(() => {
                isUpdatingFromSocket.current = false;
            }, SYNC_DEBOUNCE);
        }
    }, [currentMedia.state, roomPosition, currentMedia.url, videoRef]);

    /**
     * Sync video timestamp (seeking)
     */
    const syncTimestamp = useCallback(() => {
        if (!videoRef.current || !currentMedia.url) return;

        const video = videoRef.current;
        const timeDiff = Math.abs(video.currentTime - roomPosition());

        // Only sync if difference is significant
        if (timeDiff > SYNC_THRESHOLD) {
            // Prevent too frequent syncs
            const now = Date.now();
            if (now - lastSyncTime.current < MIN_SYNC_INTERVAL) {
                return;
            }

            isUpdatingFromSocket.current = true;
            video.currentTime = roomPosition();
            lastSyncTime.current = now;

            logger.debug('Synced timestamp', {
                from: video.currentTime,
                to: roomPosition(),
                diff: timeDiff
            });

            if (socketFlagTimeoutRef.current) {
                clearTimeout(socketFlagTimeoutRef.current);
            }
            socketFlagTimeoutRef.current = setTimeout(() => {
                isUpdatingFromSocket.current = false;
            }, SYNC_DEBOUNCE);
        }
    }, [roomPosition, currentMedia.url, videoRef]);

    /**
     * Handle video entering buffering state
     */
    const handleWaiting = useCallback(() => {
        isBufferingRef.current = true;
        logger.debug('Video buffering (sync hook)');
    }, []);

    /**
     * Handle video exiting buffering state
     */
    const handleCanPlay = useCallback(() => {
        isBufferingRef.current = false;
        logger.debug('Video can play (sync hook)');
    }, []);

    /**
     * Handle video play event (host only)
     */
    const handleVideoPlay = useCallback(() => {
        if (!videoRef.current || !canControl || isUpdatingFromSocket.current) return;

        // Ignore play events triggered by buffering recovery
        if (isBufferingRef.current) {
            logger.debug('Ignoring play event during buffering');
            return;
        }

        const currentTime = videoRef.current.currentTime;

        // Reject buffer-glitch resets: the video element occasionally snaps
        // to a near-zero time mid-playback. Using a small threshold (< 0.1)
        // catches floating-point near-zero cases, and a delta-based check
        // (> 3) makes this symmetric with the threshold we trust elsewhere.
        // See bug #5 in docs/polishing/02-sync-playback.md.
        const delta = lastKnownTimeRef.current - currentTime;
        if (currentTime < 0.1 && delta > 3) {
            logger.warn('Ignoring play event with reset timestamp', {
                currentTime,
                lastKnownTime: lastKnownTimeRef.current,
                delta,
            });
            return;
        }

        logger.debug('Video play event (controller)');
        onPlayPause('play', currentTime);
    }, [canControl, onPlayPause, videoRef]);

    /**
     * Handle video pause event (host only)
     */
    const handleVideoPause = useCallback(() => {
        if (!videoRef.current || !canControl || isUpdatingFromSocket.current) return;

        // Ignore pause events triggered by buffering
        if (isBufferingRef.current) {
            logger.debug('Ignoring pause event during buffering');
            return;
        }

        const currentTime = videoRef.current.currentTime;

        // Reject buffer-glitch resets (see handleVideoPlay for rationale).
        const delta = lastKnownTimeRef.current - currentTime;
        if (currentTime < 0.1 && delta > 3) {
            logger.warn('Ignoring pause event with reset timestamp', {
                currentTime,
                lastKnownTime: lastKnownTimeRef.current,
                delta,
            });
            return;
        }

        // If the timestamp jumped backwards by more than 30 seconds, it's likely a buffer glitch
        if (lastKnownTimeRef.current - currentTime > 30) {
            logger.warn('Ignoring pause event with stale timestamp', {
                currentTime,
                lastKnownTime: lastKnownTimeRef.current,
                diff: lastKnownTimeRef.current - currentTime
            });
            return;
        }

        logger.debug('Video pause event (controller)');
        onPlayPause('pause', currentTime);
    }, [canControl, onPlayPause, videoRef]);

    /**
     * Handle video seek event (host only)
     */
    const handleVideoSeeked = useCallback(() => {
        if (!videoRef.current || !canControl || isUpdatingFromSocket.current) return;

        // Ignore seek events triggered by buffering
        if (isBufferingRef.current) {
            logger.debug('Ignoring seek event during buffering');
            return;
        }

        logger.debug('Video seeked event (controller)', { time: videoRef.current.currentTime });
        onSeek(videoRef.current.currentTime);
    }, [canControl, onSeek, videoRef]);

    /**
     * Handle video time update for drift detection
     */
    const handleTimeUpdate = useCallback(() => {
        if (!videoRef.current || !currentMedia.url) return;

        // Always update lastKnownTimeRef for timestamp validation
        const currentTime = videoRef.current.currentTime;
        if (currentTime > 0) {
            lastKnownTimeRef.current = currentTime;
        }

        if (currentMedia.state !== 'playing') return;
        if (canControl || isUpdatingFromSocket.current) return;

        const video = videoRef.current;
        const timeDiff = Math.abs(video.currentTime - roomPosition());

        // If drift is too large, resync
        if (timeDiff > SYNC_THRESHOLD * 2) {
            logger.warn('Video drift detected, resyncing', {
                currentTime: video.currentTime,
                expectedTime: roomPosition(),
                diff: timeDiff
            });
            syncTimestamp();
        }
    }, [roomPosition, currentMedia.url, currentMedia.state, canControl, syncTimestamp, videoRef]);

    // Sync play/pause state when it changes
    useEffect(() => {
        syncPlayState();
    }, [syncPlayState]);

    // Sync timestamp when it changes significantly
    useEffect(() => {
        // Clear any pending sync
        if (syncTimeoutRef.current) {
            clearTimeout(syncTimeoutRef.current);
        }

        // Debounce timestamp syncs
        syncTimeoutRef.current = setTimeout(() => {
            syncTimestamp();
        }, SYNC_DEBOUNCE);

        return () => {
            if (syncTimeoutRef.current) {
                clearTimeout(syncTimeoutRef.current);
            }
        };
    }, [syncTimestamp]);

    // Cleanup on unmount
    useEffect(() => {
        return () => {
            if (syncTimeoutRef.current) {
                clearTimeout(syncTimeoutRef.current);
            }
            if (socketFlagTimeoutRef.current) {
                clearTimeout(socketFlagTimeoutRef.current);
            }
        };
    }, []);

    return {
        handleVideoPlay,
        handleVideoPause,
        handleVideoSeeked,
        handleTimeUpdate,
        handleWaiting,
        handleCanPlay,
        isUpdatingFromSocket: isUpdatingFromSocket.current
    };
};
