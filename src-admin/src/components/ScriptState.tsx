import type { JSX } from 'react';
import { Box, Tooltip, Typography } from '@mui/material';
import { CallSplit as IconProcess, Groups as IconShared, OpenInNew as IconExternal } from '@mui/icons-material';
import { I18n } from '@iobroker/gui-components';

import type { ExecutionMode, ScriptStatus } from '../types';

/** The sign of a mode, the same one in the settings, the tree and the toolbar. */
export function modeIcon(mode: ExecutionMode, size = 18): JSX.Element {
    const sx = { fontSize: size, color: 'text.secondary' };
    switch (mode) {
        case 'process':
            return <IconProcess sx={sx} />;
        case 'external':
            return <IconExternal sx={sx} />;
        default:
            return <IconShared sx={sx} />;
    }
}

export function modeName(mode: ExecutionMode): string {
    switch (mode) {
        case 'process':
            return I18n.t('Own process');
        case 'external':
            return I18n.t('External Python');
        default:
            return I18n.t('Shared process');
    }
}

/** A point in time, with the day only when it is not today. */
function when(ts: number): string {
    const date = new Date(ts);
    return date.toDateString() === new Date().toDateString() ? date.toLocaleTimeString() : date.toLocaleString();
}

/** The colour of a script that is switched on. Green only when it really runs. */
export function stateColor(status: ScriptStatus | undefined): string {
    switch (status?.state) {
        case 'running':
            return 'success.main';
        case 'finished':
            return 'info.main';
        default:
            return 'warning.main';
    }
}

/** What the button of a script that is switched on says when pointed at. */
export function stateHint(status: ScriptStatus | undefined): string {
    if (status?.state === 'running') {
        return I18n.t('Running -- click to stop');
    }
    if (status?.state === 'finished') {
        return I18n.t('Finished. Click to switch it off');
    }
    return status?.error || I18n.t('Enabled but not running -- click to stop');
}

/**
 * What a script that is switched on is doing, in the toolbar above its source.
 *
 * Silent for the ordinary case, a script running with the others: the green button says it. Anything
 * else is said in words, and an error above all -- the log has it as well, but further down every
 * time something else is logged.
 */
export function ScriptState({ status }: { status: ScriptStatus | undefined }): JSX.Element | null {
    let text: string;
    let hint = '';
    let color = 'text.secondary';
    let icon: JSX.Element | null = null;

    if (status?.state === 'running') {
        if (!status.mode || status.mode === 'shared') {
            return null;
        }
        const details = [`PID ${status.pid}`];
        if (status.memory) {
            details.push(`${Math.round(status.memory / 1048576)} MB`);
        }
        text = details.join(', ');
        icon = modeIcon(status.mode, 16);
        hint = `${modeName(status.mode)}, Python ${status.python}, ${when(status.since || 0)}`;
    } else if (status?.state === 'finished') {
        text = I18n.t('Finished: %s', when(status.since || 0));
        color = 'info.main';
    } else if (status?.state === 'starting') {
        text = I18n.t('Starting');
    } else {
        text = status?.error || I18n.t('Enabled, but the engine did not start it -- check the log');
        hint = status?.error || '';
        color = 'warning.main';
    }

    return (
        <Tooltip
            title={hint}
            slotProps={{ popper: { sx: { pointerEvents: 'none' } } }}
        >
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5, minWidth: 0, maxWidth: 420 }}>
                {icon}
                <Typography
                    variant="caption"
                    color={color}
                    noWrap
                >
                    {text}
                </Typography>
            </Box>
        </Tooltip>
    );
}
