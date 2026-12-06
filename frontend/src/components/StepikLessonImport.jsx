import { useRef, useState } from 'react';
import api from '../api';
import { useStepikReturn } from '../lib/useStepikReturn';
import StepikSkippedSteps from './StepikSkippedSteps';

const stepNouns = { one: 'шаг', few: 'шага', many: 'шагов' };
const plurals = new Intl.PluralRules('ru');

function PartialImport({ preview, busy, onConfirm }) {
    const dialog = useRef(null);
    const { rows, title } = preview.report;
    const skipped = rows.filter(row => !row.ready);
    const count = rows.length - skipped.length;
    return <>
        <button type="button" className="btn btn-primary btn-sm" disabled={busy}
            onClick={() => dialog.current.showModal()}>Импортировать совместимые шаги…</button>
        <dialog ref={dialog} aria-labelledby="stepik-partial-title" className="stepik-partial-dialog">
            <h3 id="stepik-partial-title">Частичный импорт урока «{title}»</h3>
            <p>Всего шагов: {rows.length}. К импорту: {count}. Будут пропущены:</p>
            <StepikSkippedSteps steps={skipped} />
            {skipped.some(row => row.retryable) &&
                <p>При временном сбое можно отменить импорт и нажать «Проверить урок» позже.</p>}
            <form method="dialog" className="inline-form">
                <button type="submit" className="btn btn-secondary" autoFocus>Отмена</button>
                <button type="button" className="btn btn-primary" disabled={busy} onClick={() => {
                    dialog.current.close();
                    onConfirm(skipped.map(row => row.position));
                }}>Импортировать {count} {stepNouns[plurals.select(count)]}</button>
            </form>
        </dialog>
    </>;
}

function BlockedSteps({ rows }) {
    const blocked = rows.filter(row => !row.ready);
    if (!blocked.length) return null;
    const positions = items => items.map(row => row.position).join(', ');
    const transient = blocked.filter(row => row.retryable);
    const incompatible = blocked.filter(row => row.stage === 'compatibility');
    const other = blocked.filter(row => !row.retryable && row.stage !== 'compatibility');
    return <div>
        <p>Импорт всего урока недоступен. Заблокированные шаги: {positions(blocked)}.</p>
        {transient.length > 0 && <p>Сбой получения данных (шаги: {positions(transient)}). Попробуйте «Проверить урок» позже.</p>}
        {incompatible.length > 0 && <p>Несовместимость (шаги: {positions(incompatible)}). Повторная проверка поможет после обновления поддержки этих заданий в УЧЁБУСе.</p>}
        {other.length > 0 && <p>Для шагов {positions(other)} повторите проверку после устранения причины, указанной в таблице.</p>}
    </div>;
}

export default function StepikLessonImport({ courseId, onImported }) {
    const [url, setUrl] = useState('');
    const [preview, setPreview] = useState(null);
    const [authorize, setAuthorize] = useState('');
    const [error, setError] = useState('');
    const [busy, setBusy] = useState(false);
    const active = useRef(false);
    const receipt = useStepikReturn(busy, receipt => submit({ mode: 'resume', receipt }));

    async function submit(body) {
        if (active.current) return;
        active.current = true;
        setBusy(true);
        setError('');
        setAuthorize('');
        if (body.mode !== 'import') setPreview(null);
        try {
            const { data } = await api.post(`/courses/${courseId}/import-stepik/lesson/`, body);
            if (data.authorize_url) setAuthorize(data.authorize_url);
            else if (data.lesson) onImported(data.lesson, data.warnings);
            else {
                setPreview(data);
                setUrl(data.url);
            }
        } catch (err) {
            const detail = err.response?.data?.detail;
            if (body.mode === 'import' && err.response?.status < 500) setPreview(null);
            setError(typeof detail === 'string' ? detail : body.mode === 'import'
                ? 'Не получено подтверждение. Можно повторить импорт с этим предпросмотром.'
                : 'Не удалось проверить урок Stepik. Попробуйте ещё раз.');
        } finally {
            active.current = false;
            setBusy(false);
        }
    }

    return <details className="section" open={receipt ? true : undefined}>
        <summary>Импорт урока из Stepik</summary>
        <form className="inline-form" onSubmit={event => {
            event.preventDefault();
            submit({ mode: 'preview', url });
        }}>
            <label>Ссылка на урок Stepik
                <input type="url" className="input" required disabled={busy} value={url}
                    placeholder="https://stepik.org/lesson/123" onChange={event => {
                        setUrl(event.target.value); setPreview(null); setAuthorize(''); setError('');
                    }} />
            </label>
            <button type="submit" className="btn btn-secondary btn-sm" disabled={busy || !url.trim()}>Проверить урок</button>
        </form>
        {busy && <p role="status">Обрабатываем запрос…</p>}
        {error && <p role="alert" className="notice notice-danger">{error}</p>}
        {authorize && <a href={authorize} rel="noreferrer">Авторизоваться на Stepik</a>}
        {preview && <section aria-label="Предпросмотр урока Stepik">
            <h3>{preview.report.title}</h3>
            <p>Готово шагов: {preview.report.rows.filter(row => row.ready).length} из {preview.report.rows.length}.</p>
            {preview.report.problem && <p role="alert">{preview.report.problem}</p>}
            <table><thead><tr><th>Шаг</th><th>Тип Stepik</th><th>Результат</th></tr></thead>
                <tbody>{preview.report.rows.map(row => <tr key={row.position}>
                    <td>{row.position}</td><td>{row.type || 'Неизвестен'}</td>
                    <td>{row.ready ? `Готово · ${row.native_type}` : row.reason}
                        {row.warnings?.map(warning => <div key={warning} className="muted">{warning}</div>)}
                    </td>
                </tr>)}</tbody>
            </table>
            <BlockedSteps rows={preview.report.rows} />
            {preview.preview_id && (preview.report.rows.every(row => row.ready)
                ? <button type="button" className="btn btn-primary btn-sm" disabled={busy}
                    onClick={() => submit({ mode: 'import', preview_id: preview.preview_id })}>Импортировать весь урок</button>
                : <PartialImport preview={preview} busy={busy} onConfirm={positions => submit({
                    mode: 'import', preview_id: preview.preview_id, skip_positions: positions,
                })} />)}
        </section>}
    </details>;
}
