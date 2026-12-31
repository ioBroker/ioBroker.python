import { useState, type JSX } from 'react';
import {
    Box,
    Button,
    Dialog,
    DialogActions,
    DialogContent,
    DialogTitle,
    IconButton,
    ListItemText,
    MenuItem,
    TextField,
    Tooltip,
    Typography,
} from '@mui/material';
import {
    Add as IconAdd,
    Check as IconCheck,
    Close as IconClose,
    Delete as IconDelete,
    PlayArrow as IconTest,
} from '@mui/icons-material';
import { I18n } from '@iobroker/gui-components';

import { EXECUTION_MODES, type Execution, type ExecutionMode } from '../types';
import { modeIcon, modeName } from './ScriptState';

/** What the engine says about an interpreter. */
export interface InterpreterCheck {
    path?: string;
    version?: string;
    error?: string;
}

export interface ScriptSettingsValues {
    name: string;
    instance: string;
    execution: Execution;
}

interface ScriptSettingsProps extends ScriptSettingsValues {
    instances: string[];
    /** Offer where the script runs. An engine that cannot do it has the choice hidden. */
    withExecution: boolean;
    /** Whether that instance is up, and so can be asked about an interpreter. */
    isAlive: (instance: string) => boolean;
    /** What a typed name becomes; empty when nothing usable is left of it. */
    cleanName: (name: string) => string;
    onCheck: (instance: string, execution: Execution) => Promise<InterpreterCheck>;
    onApply: (values: ScriptSettingsValues) => void;
    onClose: () => void;
}

interface Variable {
    /** Only for React: rows are added and removed, and names are not unique while typing. */
    key: number;
    name: string;
    value: string;
}

function modeHelp(mode: ExecutionMode): string {
    switch (mode) {
        case 'process':
            return I18n.t('For scripts that compute for long, block or need much memory');
        case 'external':
            return I18n.t('A program with its own interpreter, packages and environment variables');
        default:
            return I18n.t('Together with the other scripts, the right choice for almost all');
    }
}

/**
 * The things *about* a script rather than in it: its name, the instance that runs it, and where.
 *
 * All of them live on the object and are written in one go, because ioBroker has no rename -- the
 * object is rewritten either way.
 */
export function ScriptSettings(props: ScriptSettingsProps): JSX.Element {
    const [name, setName] = useState(props.name);
    const [instance, setInstance] = useState(props.instance);
    const [mode, setMode] = useState(props.execution.mode);
    const [interpreter, setInterpreter] = useState(props.execution.interpreter || '');
    const [cwd, setCwd] = useState(props.execution.cwd || '');
    const [variables, setVariables] = useState<Variable[]>(() =>
        Object.entries(props.execution.env || {}).map(([name, value], key) => ({ key, name, value })),
    );
    const [check, setCheck] = useState<InterpreterCheck | 'running' | null>(null);

    // A row nobody filled in is not a mistake, it is a row nobody filled in.
    const used = variables.filter(({ name, value }) => name.trim() || value);
    const names = used.map(variable => variable.name.trim());
    const variableProblem = names.some((name, i) => !name || name.includes('=') || names.indexOf(name) !== i);
    const usable = !!props.cleanName(name) && !(mode === 'external' && variableProblem);

    const execution = (): Execution => {
        const result: Execution = { mode };
        // Kept when another mode is chosen, so trying one out does not cost the settings.
        if (interpreter.trim()) {
            result.interpreter = interpreter.trim();
        }
        if (cwd.trim()) {
            result.cwd = cwd.trim();
        }
        if (used.length && !variableProblem) {
            result.env = Object.fromEntries(used.map(({ name, value }) => [name.trim(), value]));
        }
        return result;
    };

    const setVariable = (key: number, patch: Partial<Variable>): void => {
        setVariables(variables.map(one => (one.key === key ? { ...one, ...patch } : one)));
        setCheck(null);
    };

    const test = async (): Promise<void> => {
        setCheck('running');
        setCheck(await props.onCheck(instance, execution()));
    };

    const result = check === 'running' ? null : check;

    return (
        <Dialog
            open
            maxWidth="sm"
            fullWidth
            disableRestoreFocus
            onClose={props.onClose}
        >
            {/* A form, so Enter in a field applies -- guarded by exactly what disables the button. */}
            <Box
                component="form"
                sx={{ display: 'flex', flexDirection: 'column', minHeight: 0 }}
                onSubmit={event => {
                    event.preventDefault();
                    if (usable) {
                        props.onApply({ name, instance, execution: execution() });
                    }
                }}
            >
                <DialogTitle>{I18n.t('Script settings')}</DialogTitle>
                <DialogContent>
                    <Box sx={{ display: 'flex', gap: 2, flexWrap: 'wrap' }}>
                        <TextField
                            autoFocus
                            sx={{ flex: '2 1 220px' }}
                            variant="standard"
                            margin="dense"
                            label={I18n.t('Name')}
                            value={name}
                            onChange={event => setName(event.target.value)}
                        />
                        <TextField
                            select
                            sx={{ flex: '1 1 160px' }}
                            variant="standard"
                            margin="dense"
                            label={I18n.t('Instance')}
                            helperText={I18n.t('Which engine runs this script')}
                            value={instance}
                            onChange={event => {
                                setInstance(event.target.value);
                                setCheck(null);
                            }}
                        >
                            {props.instances.map(id => (
                                <MenuItem
                                    key={id}
                                    value={id}
                                >
                                    {id}
                                </MenuItem>
                            ))}
                        </TextField>
                    </Box>

                    {props.withExecution ? (
                        <TextField
                            select
                            fullWidth
                            variant="standard"
                            margin="dense"
                            label={I18n.t('Execution')}
                            helperText={modeHelp(mode)}
                            value={mode}
                            onChange={event => {
                                setMode(event.target.value as ExecutionMode);
                                setCheck(null);
                            }}
                            slotProps={{
                                select: {
                                    // Closed, the field shows the name alone; the explanation of the
                                    // chosen mode stands below it already.
                                    renderValue: value => (
                                        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                                            {modeIcon(value as ExecutionMode)}
                                            {modeName(value as ExecutionMode)}
                                        </Box>
                                    ),
                                },
                            }}
                        >
                            {EXECUTION_MODES.map(one => (
                                <MenuItem
                                    key={one}
                                    value={one}
                                    sx={{ gap: 1.5, whiteSpace: 'normal' }}
                                >
                                    {modeIcon(one)}
                                    <ListItemText
                                        primary={modeName(one)}
                                        secondary={modeHelp(one)}
                                    />
                                </MenuItem>
                            ))}
                        </TextField>
                    ) : null}

                    {props.withExecution && mode === 'external' ? (
                        <>
                            <Box sx={{ display: 'flex', alignItems: 'flex-start', gap: 1 }}>
                                <TextField
                                    fullWidth
                                    variant="standard"
                                    margin="dense"
                                    label={I18n.t('Python interpreter')}
                                    placeholder="/home/iobroker/my-env"
                                    error={!!result?.error}
                                    helperText={
                                        result?.error ||
                                        (result?.version ? (
                                            <Box
                                                component="span"
                                                sx={{ color: 'success.main' }}
                                            >
                                                {`Python ${result.version}: ${result.path}`}
                                            </Box>
                                        ) : (
                                            I18n.t(
                                                'A file, or the folder of a virtual environment. Empty: as the engine',
                                            )
                                        ))
                                    }
                                    value={interpreter}
                                    onChange={event => {
                                        setInterpreter(event.target.value);
                                        setCheck(null);
                                    }}
                                    slotProps={{ htmlInput: { spellCheck: false, style: { fontFamily: 'monospace' } } }}
                                />
                                {/* The path is one on the engine's machine, so only the engine can say. */}
                                <Tooltip title={props.isAlive(instance) ? '' : I18n.t('Instance is disabled')}>
                                    <Box
                                        component="span"
                                        sx={{ mt: 2.5 }}
                                    >
                                        <Button
                                            size="small"
                                            variant="outlined"
                                            startIcon={<IconTest />}
                                            disabled={
                                                !props.isAlive(instance) || check === 'running' || variableProblem
                                            }
                                            onClick={() => void test()}
                                        >
                                            {I18n.t('Test')}
                                        </Button>
                                    </Box>
                                </Tooltip>
                            </Box>

                            <TextField
                                fullWidth
                                variant="standard"
                                margin="dense"
                                label={I18n.t('Working directory')}
                                helperText={I18n.t('Empty: the home directory of the user ioBroker runs as')}
                                value={cwd}
                                onChange={event => {
                                    setCwd(event.target.value);
                                    setCheck(null);
                                }}
                                slotProps={{ htmlInput: { spellCheck: false, style: { fontFamily: 'monospace' } } }}
                            />

                            <Box sx={{ display: 'flex', alignItems: 'center', mt: 2 }}>
                                <Typography
                                    variant="body2"
                                    sx={{ flex: 1 }}
                                >
                                    {I18n.t('Environment variables')}
                                </Typography>
                                <Button
                                    size="small"
                                    startIcon={<IconAdd />}
                                    onClick={() =>
                                        setVariables([
                                            ...variables,
                                            {
                                                key: Math.max(-1, ...variables.map(one => one.key)) + 1,
                                                name: '',
                                                value: '',
                                            },
                                        ])
                                    }
                                >
                                    {I18n.t('Add')}
                                </Button>
                            </Box>
                            {variables.map(({ key, name, value }) => (
                                <Box
                                    key={key}
                                    sx={{ display: 'flex', gap: 1, alignItems: 'center' }}
                                >
                                    <TextField
                                        size="small"
                                        variant="standard"
                                        sx={{ flex: 1 }}
                                        placeholder={I18n.t('Name')}
                                        value={name}
                                        onChange={event => setVariable(key, { name: event.target.value })}
                                        slotProps={{
                                            htmlInput: { spellCheck: false, style: { fontFamily: 'monospace' } },
                                        }}
                                    />
                                    <TextField
                                        size="small"
                                        variant="standard"
                                        sx={{ flex: 2 }}
                                        placeholder={I18n.t('Value')}
                                        value={value}
                                        onChange={event => setVariable(key, { value: event.target.value })}
                                        slotProps={{
                                            htmlInput: { spellCheck: false, style: { fontFamily: 'monospace' } },
                                        }}
                                    />
                                    <IconButton
                                        size="small"
                                        aria-label={I18n.t('Delete')}
                                        onClick={() => {
                                            setVariables(variables.filter(one => one.key !== key));
                                            setCheck(null);
                                        }}
                                    >
                                        <IconDelete sx={{ fontSize: 18 }} />
                                    </IconButton>
                                </Box>
                            ))}
                            <Typography
                                variant="caption"
                                color={variableProblem ? 'error' : 'text.secondary'}
                                sx={{ display: 'block', mt: 0.5 }}
                            >
                                {variableProblem
                                    ? I18n.t('Every variable needs a name of its own, without an equals sign')
                                    : I18n.t('Stored as plain text. For passwords use SECRETS in the script')}
                            </Typography>
                        </>
                    ) : null}
                </DialogContent>
                <DialogActions>
                    <Button
                        type="submit"
                        variant="contained"
                        color="primary"
                        startIcon={<IconCheck />}
                        disabled={!usable}
                    >
                        {I18n.t('Apply')}
                    </Button>
                    <Button
                        type="button"
                        variant="contained"
                        color="grey"
                        startIcon={<IconClose />}
                        onClick={props.onClose}
                    >
                        {I18n.t('Cancel')}
                    </Button>
                </DialogActions>
            </Box>
        </Dialog>
    );
}
