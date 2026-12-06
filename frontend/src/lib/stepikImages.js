import api from '../api';
import { useEffect, useRef } from 'react';

const STEPIK_IMAGE = /^\/api\/blocks\/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\/stepik-images\/[0-9a-f]{64}\.png$/;
const unavailable = 'Изображение недоступно.';

export function isStepikImage(source) {
    return typeof source === 'string' && STEPIK_IMAGE.test(source);
}

export function loadStepikImage(source, { sampleTicket, onLoad, onError }) {
    const controller = new AbortController();
    let blobUrl;
    api.get(source.slice('/api'.length), {
        responseType: 'blob', signal: controller.signal,
        ...(sampleTicket && { headers: { 'X-Quiz-Sample': sampleTicket } }),
    }).then(({ data }) => {
        if (controller.signal.aborted) return;
        if (data.type !== 'image/png') throw new Error('Expected a PNG');
        blobUrl = URL.createObjectURL(data);
        onLoad(blobUrl);
    }).catch(() => {
        if (!controller.signal.aborted) onError?.(unavailable);
    });
    return () => {
        controller.abort();
        if (blobUrl) URL.revokeObjectURL(blobUrl);
    };
}

export function useStepikImages() {
    const ref = useRef(null);
    useEffect(() => watchStepikImages(ref.current), []);
    return ref;
}

function sampleTicket(image) {
    return image.closest('[data-quiz-sample]')?.dataset.quizSample;
}

// Change only rendered images. Native image requests do not go through the
// API client's JWT and refresh interceptors.
export function watchStepikImages(root) {
    if (!root) return undefined;
    const images = new Map();
    const owns = image => root.contains(image) && image.closest('[data-stepik-image-scope]') === root;

    function release(image, entry) {
        entry.cancel();
        if (entry.blobUrl && image.getAttribute('src') === entry.blobUrl) image.src = entry.source;
        if (entry.failed && image.getAttribute('alt') === entry.fallback) {
            if (entry.alt === null) image.removeAttribute('alt');
            else image.setAttribute('alt', entry.alt);
        }
        images.delete(image);
    }

    function refresh() {
        for (const [image, entry] of images) {
            const src = image.getAttribute('src');
            if (!owns(image) || entry.ticket !== sampleTicket(image) || (src !== entry.source && src !== entry.blobUrl)) {
                release(image, entry);
            }
        }
        for (const image of root.querySelectorAll('img[src^="/api/blocks/"]')) {
            const source = image.getAttribute('src');
            if (!owns(image) || !isStepikImage(source) || images.has(image)) continue;
            const entry = { source, ticket: sampleTicket(image) };
            images.set(image, entry);
            entry.cancel = loadStepikImage(source, {
                sampleTicket: entry.ticket,
                onLoad(blobUrl) {
                    if (!owns(image) || image.getAttribute('src') !== source) return;
                    entry.blobUrl = blobUrl;
                    image.src = blobUrl;
                },
                onError(message) {
                    if (!owns(image) || image.getAttribute('src') !== source) return;
                    entry.failed = true;
                    entry.alt = image.getAttribute('alt');
                    entry.fallback = [entry.alt, message].filter(Boolean).join(' — ');
                    image.alt = entry.fallback;
                },
            });
        }
    }

    const observer = new MutationObserver(refresh);
    observer.observe(root, { childList: true, subtree: true, attributes: true, attributeFilter: ['src', 'data-quiz-sample'] });
    refresh();
    return () => {
        observer.disconnect();
        for (const [image, entry] of images) release(image, entry);
    };
}
