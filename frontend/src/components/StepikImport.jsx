import { useRef, useState } from 'react';
import api from '../api';
import { useStepikReturn } from '../lib/useStepikReturn';

export default function StepikImport({ lessonId, disabled, onImported, onBusyChange }) {
    const receipt = useStepikReturn(disabled, () => submit('resume'));
    const [source, setSource] = useState(receipt ? 'link' : 'file');
    const [url, setUrl] = useState('');
    const [authorization, setAuthorization] = useState('');
    const [previewId, setPreviewId] = useState('');
    const [file, setFile] = useState(null);
    const [report, setReport] = useState(null);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState('');
    const [status, setStatus] = useState('');
    const active = useRef(false);
    const input = useRef(null);

    function clearPreview() {
        setReport(null);
        setPreviewId('');
        setAuthorization('');
        setError('');
        setStatus('');
    }

    async function submit(mode) {
        const link = source === 'link';
        if ((!link && !file) || active.current || disabled) return;
        active.current = true;
        setBusy(true);
        onBusyChange(true);
        setError('');
        setAuthorization('');
        setStatus(mode === 'import' ? 'Добавляем шаг…' : 'Проверяем шаг…');
        let body;
        if (link) {
            body = { mode, url };
            if (mode === 'resume') body = { mode, receipt };
            if (mode === 'import') body = { mode, preview_id: previewId };
        } else {
            body = new FormData();
            body.append('file', file);
            body.append('mode', mode);
        }
        try {
            const endpoint = `/lessons/${lessonId}/import-stepik/${link ? 'link/' : ''}`;
            const { data } = await api.post(endpoint, body);
            if (data.authorize_url) {
                clearPreview();
                setAuthorization(data.authorize_url);
                setStatus('Сохраните изменения перед переходом. После входа вы вернётесь в этот урок.');
                return;
            }
            setReport(data.report);
            setPreviewId(data.preview_id || '');
            if (data.url) setUrl(data.url);
            if (mode === 'import') {
                setFile(null);
                if (input.current) input.current.value = '';
                setStatus('Шаг добавлен в конец урока. Его можно редактировать ниже.');
                onImported(data.block);
            } else {
                setStatus('Шаг совместим. Проверьте параметры перед импортом.');
            }
        } catch (err) {
            setStatus('');
            setReport(null);
            const detail = err.response?.data?.detail;
            setError(typeof detail === 'string' ? detail :
                (mode === 'import' ? 'Не удалось подтвердить импорт. Обновите урок и проверьте, появился ли шаг, прежде чем повторять.' : 'Не удалось проверить шаг. Попробуйте ещё раз.'));
        } finally {
            active.current = false;
            setBusy(false);
            onBusyChange(false);
        }
    }

    return <details open={receipt ? true : undefined} style={{ margin: '16px 0' }}>
        <summary>Импорт шага из Stepik</summary>
        <section aria-label="Импорт шага из Stepik" style={{ padding: '16px 0' }}>
            <p>Выберите авторский файл .step до 1 МиБ или вставьте ссылку на один шаг. Поддерживаются теория, тесты с выбором ответа,
                задачи на Python 3.12, сопоставление, сортировка, пропуски, таблицы и численные задачи. Шаг появится в конце урока.</p>
            <details><summary>Какие варианты можно загрузить?</summary>
                <p>Для сопоставления нужны явные непустые пары, для сортировки — варианты в правильном порядке.
                    В обоих случаях требуется условие. Поддерживается простая разметка элементов, включая код.</p>
                <p>Для пропусков поддерживаются ввод с клавиатуры или выпадающие списки, текст с переносами строк, оформлением, кодом или изображениями, проверка каждого поля
                    и зачёт за полностью верное решение. Для таблицы нужны все строки и столбцы, текстовые названия,
                    непустое условие и пустое отдельное описание.</p>
            </details>
            <div role="group" aria-label="Источник шага">
                {[['file', 'Из файла .step'], ['link', 'По ссылке Stepik']].map(([value, label]) =>
                    <button key={value} type="button" className="btn btn-secondary btn-sm" aria-pressed={source === value}
                        disabled={busy || disabled} onClick={() => {
                            if (source !== value) { setSource(value); setFile(null); clearPreview(); }
                        }}>{label}</button>)}
            </div>
            {source === 'file' ? <><label>Файл Stepik{' '}
                <input ref={input} type="file" accept=".step" disabled={busy || disabled}
                    onChange={event => {
                        setFile(event.target.files?.[0] || null);
                        clearPreview();
                    }} />
            </label>{' '}
            <button type="button" className="btn btn-secondary btn-sm" disabled={!file || busy || disabled}
                onClick={() => submit('preview')}>Проверить файл</button></> : <>
                <label>Ссылка на шаг Stepik{' '}
                    <input type="url" value={url} disabled={busy || disabled}
                        placeholder="https://stepik.org/lesson/123/step/1"
                        onChange={e => { setUrl(e.target.value); clearPreview(); }} />
                </label>{' '}
                <button type="button" className="btn btn-secondary btn-sm" disabled={!url.trim() || busy || disabled}
                    onClick={() => submit('preview')}>Проверить ссылку</button>
            </>}
            {authorization && <a href={authorization} rel="noreferrer">Авторизоваться на Stepik</a>}
            <p role="status">{status}</p>
            {error && <p className="notice notice-danger" role="alert">{error}</p>}
            {report && <div>
                {report.excerpt && <p>{report.excerpt}</p>}
                {report.type === 'MATCH' && <p>Сопоставление. Пар: {report.count}.
                    {' '}{report.keep_left_order ? 'Порядок слева фиксирован.' : 'Левый столбец перемешивается.'}</p>}
                {report.type === 'SORT' && <p>Сортировка. Элементов: {report.count}.</p>}
                {report.sample_size && <p>В каждой попытке показано вариантов: {report.sample_size} из {report.option_count}.</p>}
                {report.type === 'FILL' && <p>{report.dropdowns ? 'Выпадающие списки' : 'Пропуски с вводом'}. Полей: {report.count}.
                    {' '}{report.case_sensitive ? 'Регистр учитывается.' : 'Регистр не учитывается.'}</p>}
                {report.type === 'NUMBER' && <p>Численная задача. Допустимых ответов: {report.count}. Погрешность каждого варианта сохраняется.</p>}
                {report.type === 'TABLE' && <p>Таблица. Размер: {report.rows} × {report.columns}.
                    {' '}{report.multiple_answers ? 'Несколько ответов в строке.' : 'Один ответ в строке.'}
                    {' '}{report.any_answer_correct && 'Любой ответ верный.'}</p>}
                {report.type === 'TEXT' && <p>Блок «Теория»</p>}
                {report.type === 'QUIZ' && <p>Блок «Тест». Вариантов: {report.option_count}.
                    {' '}{report.multiple_answers ? 'Для зачёта нужно выбрать все правильные ответы и только их.' : 'Один правильный ответ.'}
                    {' '}{report.shuffle_options ? 'Варианты перемешиваются.' : 'Порядок вариантов фиксирован.'}</p>}
                {report.type === 'CODE' && <>
                <p>Тесты: {report.visible_tests} открытых, {report.hidden_tests} скрытых. Пробелы и переводы строк по краям вывода не учитываются; внутри вывода сохраняются.</p>
                <p>Stepik, Python 3.12: {report.original_limits.time} с / {report.original_limits.memory} МиБ
                    {' '}(базовые: {report.original_base_limits.time} с / {report.original_base_limits.memory} МиБ).</p>
                <p>УЧЁБУС: {report.local_limits.time} с / {report.local_limits.memory} МиБ на тест. После импорта действуют ограничения УЧЁБУСа.</p>
                </>}
                {report.warnings.map(warning => <p key={warning}>{warning}</p>)}
                {(source === 'file' ? file : previewId) && <button type="button" className="btn btn-primary btn-sm" disabled={busy || disabled}
                    onClick={() => submit('import')}>Импортировать шаг</button>}
            </div>}
        </section>
    </details>;
}
