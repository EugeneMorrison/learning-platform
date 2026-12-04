import { useState } from 'react';
import api from '../api';
import { DiscussionBadge } from './DiscussionPanel';
import { highlightPreBlocks } from '../lib/pythonHighlight';
import { wrapImages, wrapTables } from '../lib/contentImages';
import { renderMath } from '../lib/contentMath';

export default function NumberBlock({ blockId, content, number, savedProgress, onSubmitted, onAsk, discussion }) {
    const [value, setValue] = useState(savedProgress?.answer?.number ?? '');
    const [result, setResult] = useState(savedProgress);
    const [checking, setChecking] = useState(false);
    const [error, setError] = useState('');
    const solved = result?.is_correct === true;

    async function submit(event) {
        event.preventDefault();
        if (checking || solved || !value.trim()) return;
        setChecking(true);
        setError('');
        try {
            const { data } = await api.post('/progress/submit/', { block: blockId, answer: { number: value } });
            setResult(data);
            onSubmitted?.(data);
        } catch (err) {
            setError(err.response?.data?.detail || 'Не удалось проверить ответ. Попробуйте ещё раз.');
        } finally {
            setChecking(false);
        }
    }

    return <div className={`lesson-block${solved ? ' lesson-block--solved' : ''}`}>
        <div className="lesson-block__head">
            <span className="lesson-block__badge">Численная задача {number}</span>
            {solved && <span className="lesson-block__solved">✓ Решено</span>}
            {onAsk && <button className="lesson-block__ask" onClick={() => onAsk()}>Задать вопрос</button>}
            <DiscussionBadge blockId={blockId} discussion={discussion} />
        </div>
        <div className="text-content lesson-block__prompt" dangerouslySetInnerHTML={{
            __html: wrapTables(wrapImages(renderMath(highlightPreBlocks(content.prompt)))),
        }} />
        <form onSubmit={submit}>
            <label>Численный ответ
                <input className="input" type="text" inputMode="decimal" maxLength={4096} value={value}
                    disabled={solved || checking} onChange={event => {
                        setValue(event.target.value); setResult(null); setError('');
                    }} />
            </label>
            {error && <p className="check-error" role="alert">{error}</p>}
            {result && <p role="status" className={`verdict verdict--${solved ? 'success' : 'danger'}`}>
                {solved ? 'Верно!' : result.feedback?.comment || 'Неверно. Попробуйте ещё раз.'}
            </p>}
            <div className="lesson-block__actions">{solved
                ? <button type="button" className="btn btn-secondary" onClick={() => {
                    setValue(''); setResult(null);
                }}>Решить снова</button>
                : <button className="btn btn-primary" disabled={checking || !value.trim()}>Проверить</button>}
            </div>
        </form>
    </div>;
}
