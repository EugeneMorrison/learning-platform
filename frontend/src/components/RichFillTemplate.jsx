import { createElement, Fragment, useMemo } from 'react';
import { parseTemplate } from '../lib/fillTemplate';

const elements = new Set('p br pre code img strong b em i u s sub sup'.split(' '));

// Parse once as an inert fragment so formatting can span a blank. Only create
// supported React elements, including while the author is editing unsaved HTML.
export default function RichFillTemplate({ template, renderBlank }) {
    const fragment = useMemo(() => {
        const el = document.createElement('template');
        el.innerHTML = parseTemplate(template).map(s => s.type === 'text' ? s.value :
            `<uchebus-gap data-index="${s.index}"></uchebus-gap>`).join('');
        return el.content;
    }, [template]);

    function render(node, key) {
        if (node.nodeType === Node.TEXT_NODE) return node.textContent;
        if (node.nodeType !== Node.ELEMENT_NODE) return null;
        const tag = node.localName;
        if (tag === 'uchebus-gap') return <Fragment key={key}>{renderBlank(Number(node.dataset.index))}</Fragment>;
        if (!elements.has(tag)) return null;
        const props = { key };
        if (tag === 'img') {
            const src = node.getAttribute('src');
            if (src && URL.canParse(src, document.baseURI) && ['http:', 'https:'].includes(new URL(src, document.baseURI).protocol)) props.src = src;
            for (const attr of ['alt', 'title', 'width', 'height', 'name']) {
                if (node.hasAttribute(attr)) props[attr] = node.getAttribute(attr);
            }
            return createElement(tag, props);
        }
        if (tag === 'br') return createElement(tag, props);
        if ((tag === 'code' || tag === 'pre') && node.className) props.className = node.className;
        return createElement(tag, props, Array.from(node.childNodes, render));
    }
    return Array.from(fragment.childNodes, render);
}
