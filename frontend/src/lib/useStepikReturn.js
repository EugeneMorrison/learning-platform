import { useEffect, useEffectEvent, useState } from 'react';

// Restored in the same tab after OAuth. Remove the single-use receipt before
// starting the authenticated preview, including under React StrictMode.
export function useStepikReturn(disabled, onReturn) {
    const [receipt] = useState(() => /^#stepik-return=([A-Za-z0-9_-]{43})$/.exec(window.location?.hash)?.[1]);
    const resume = useEffectEvent(() => onReturn(receipt));
    useEffect(() => {
        if (receipt && !disabled && window.location.hash === '#stepik-return=' + receipt) {
            window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search);
            resume();
        }
    }, [receipt, disabled]);
    return receipt;
}
