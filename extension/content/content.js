// ============================================================
// Echo Extension — Content Script (runs on meet.google.com)
// Responsibilities:
//   • Watch the Google Meet page for the active speaker
//   • Send speaker + timestamp to background.js periodically
//   • Show nothing on the Meet page (no overlay, no live transcript)
// ============================================================

console.log('[Echo] Content script loaded');

// Remove any overlay left behind by an older version of the extension
document.getElementById('echo-overlay')?.remove();

// ── State ─────────────────────────────────────────────────────
let speakerWatchInterval = null;
let lastSpeaker          = null;
let meetingId            = null;

const IGNORED_LABELS = [
    'turn on',
    'turn off',
    'microphone',
    'camera',
    'more options',
    'pin to',
    'unpin',
    'remove',
    'present now',
    'leave call',
    'raise hand',
    'captions',
    'settings',
];

function cleanSpeakerName(raw) {
    if (!raw) return null;
    let text = raw.replace(/\s+/g, ' ').trim();
    if (!text) return null;

    // Strip Meet accessibility suffixes like "Aryan Kumar. Microphone is on" or ", presenting"
    text = text.split(/\.\s+(?:Microphone|Camera|Muted|Unmuted|Presenting|Pin)/i)[0].trim();
    text = text.replace(/,\s*(?:you|host|co-host|presenting|muted|unmuted).*$/i, '').trim();

    if (!text || text.length > 60) return null;
    const lower = text.toLowerCase();
    if (IGNORED_LABELS.some((phrase) => lower.includes(phrase))) return null;
    return text;
}

function extractNameFromTile(tile) {
    if (!tile) return null;

    const selfNameEl = tile.querySelector('[data-self-name]');
    const fromSelfAttr = cleanSpeakerName(selfNameEl?.getAttribute('data-self-name') || selfNameEl?.textContent);
    if (fromSelfAttr) return fromSelfAttr;

    const chipSelectors = [
        '[jsname="r4nke"]',
        '[class*="zWGUib"]',
        '[class*="ZjFb7c"]',
        '[class*="name" i]',
        '[class*="Name"]',
    ];
    for (const sel of chipSelectors) {
        const el = tile.querySelector(sel);
        const name = cleanSpeakerName(el?.textContent);
        if (name) return name;
    }

    const labelledVideo = tile.querySelector('video[aria-label]');
    const fromVideo = cleanSpeakerName(labelledVideo?.getAttribute('aria-label'));
    if (fromVideo) return fromVideo;

    return cleanSpeakerName(tile.getAttribute('aria-label'));
}

// ── Message listener ──────────────────────────────────────────
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {

    switch (message.type) {

        case 'START_SPEAKER_WATCH':
            meetingId = message.meetingId;
            startSpeakerWatch();
            sendResponse({ ok: true });
            break;

        case 'STOP_SPEAKER_WATCH':
            stopSpeakerWatch();
            sendResponse({ ok: true });
            break;

        case 'BACKEND_UPDATE':
            handleBackendUpdate(message.data);
            sendResponse({ ok: true });
            break;
    }

    return true;
});

// ── Speaker Detection ─────────────────────────────────────────
//
// Google Meet marks the currently speaking participant with:
//   • data-speaking="true" on a tile or speaking indicator
//   • Active speaking ring/indicator classes inside [data-participant-id] tiles
//   • An active speaker name chip ([jsname="r4nke"]) on stage
//
// Because Meet's DOM updates dynamically, we check multiple strategies in order.

function getActiveSpeaker() {

    // Strategy 1: Explicit data-speaking="true" marker on tile or descendant
    const speakingNodes = document.querySelectorAll('[data-speaking="true"]');
    for (const node of speakingNodes) {
        const tile = node.closest('[data-participant-id], [data-requested-participant-id]') || node;
        const name = extractNameFromTile(tile);
        if (name) return name;
    }

    // Strategy 2: Participant tile with speaking indicator class or aria-label
    const tiles = document.querySelectorAll('[data-participant-id], [data-requested-participant-id]');
    for (const tile of tiles) {
        const hasSpeakingBadge = tile.querySelector(
            '[class*="speaking" i], [aria-label*="speaking" i], [data-is-speaking="true"]'
        );
        if (hasSpeakingBadge) {
            const name = extractNameFromTile(tile);
            if (name) return name;
        }
    }

    // Strategy 3: Pinned / spotlight active speaker chip
    const pinnedLabel = document.querySelector(
        '[jsname="r4nke"] [class*="name" i],' +
        '[data-participant-id] [class*="speaking" i],' +
        '.NlEcpe'
    );
    const pinnedName = cleanSpeakerName(pinnedLabel?.textContent);
    if (pinnedName) return pinnedName;

    // Strategy 4: Fallback if there is a single unmuted named video tile
    for (const tile of tiles) {
        const muted = tile.querySelector('[data-is-muted="true"]');
        if (!muted) {
            const name = extractNameFromTile(tile);
            if (name && name.toLowerCase() !== 'you') return name;
        }
    }

    return null;
}

function sampleSpeaker() {
    const speaker   = getActiveSpeaker();
    const timestamp = new Date().toISOString();

    if (!speaker || speaker === lastSpeaker) return;

    lastSpeaker = speaker;
    console.log('[Echo] Speaker change ->', speaker, '@', timestamp);

    chrome.runtime.sendMessage({
        type: 'SPEAKER_UPDATE',
        speaker,
        timestamp
    }).catch(() => {});
}

function startSpeakerWatch() {

    if (speakerWatchInterval) return;

    console.log('[Echo] Speaker watch started');
    lastSpeaker = null;
    sampleSpeaker();

    speakerWatchInterval = setInterval(sampleSpeaker, 1000);
}

function stopSpeakerWatch() {

    if (speakerWatchInterval) {
        clearInterval(speakerWatchInterval);
        speakerWatchInterval = null;
    }

    lastSpeaker = null;
    meetingId   = null;

    console.log('[Echo] Speaker watch stopped');
}

// ── Backend Update Handler ─────────────────────────────────────
// Echo shows nothing on the Meet page: transcripts and notes live on the
// dashboard only, so updates from the backend are intentionally ignored here.
function handleBackendUpdate() {}
