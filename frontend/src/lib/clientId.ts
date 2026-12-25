const KEY = 'watchwithmi-client-id';

/**
 * Private id for this tab. sessionStorage survives a refresh, so the server can
 * give the same person their seat (and host role) back. Never show or share it.
 */
export const getClientId = (): string => {
    let id = sessionStorage.getItem(KEY);
    if (!id) {
        id = Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('');
        sessionStorage.setItem(KEY, id);
    }
    return id;
};
