function category(step) {
    if (step.retryable) return 'Временный сбой получения данных';
    if (step.stage === 'compatibility') return 'Несовместимое задание';
    return 'Ошибка получения исходника';
}

export default function StepikSkippedSteps({ steps }) {
    return <ul className="stepik-skipped-steps">{steps.map(step => <li key={step.position}>
        <a href={step.url} target="_blank" rel="noreferrer">Шаг {step.position}</a>
        {' · '}{step.type || 'Тип неизвестен'}{' · '}{category(step)}. {step.reason}
    </li>)}</ul>;
}
