/**
 * What Monaco knows about a Python logic script: its colours and its completions.
 *
 * The completions come from the engine's own stub, so the editor offers exactly the API the engine
 * installs -- see `completions.ts`.
 */
import * as monaco from './monaco';
import { parseStub, resolveChain, type Api, type Entry } from './completions';
import type { SecretInfo } from './types';
import stub from '../../python/iobpython/scripting.pyi?raw';
import { conf as pythonConf, language as pythonGrammar } from 'monaco-editor/languages/definitions/python/python.js';

const API: Api = parseStub(stub);

/**
 * The credentials this installation has. Unlike everything else the editor offers, these cannot
 * come from the stub: they are what the user created, so the engine is asked at runtime.
 */
let secrets: SecretInfo[] = [];

/** Hand the editor the credentials the engine reported, or none when reading them is switched off. */
export function setSecrets(list: SecretInfo[]): void {
    secrets = list;
}

/** What `SECRETS.` and `SECRETS.Name.` offer. */
function secretSuggestions(parts: string[], range: monaco.IRange): monaco.languages.CompletionItem[] {
    if (parts.length === 1) {
        return secrets.map(secret => ({
            label: secret.name,
            kind: monaco.languages.CompletionItemKind.Field,
            detail: secret.fields.join(', '),
            documentation: { value: 'A credential of the central store.' },
            insertText: secret.name,
            range,
        }));
    }
    if (parts.length === 2) {
        const secret = secrets.find(item => item.name === parts[1]);
        return (secret?.fields || []).map(field => ({
            label: field,
            kind: monaco.languages.CompletionItemKind.Field,
            detail: 'str',
            insertText: field,
            range,
        }));
    }
    return [];
}

/**
 * The type a chain like `event.state.` starts in.
 *
 * A handler's parameter is an Event. Which name that is varies -- `event`, `obj`, `e` -- so it is
 * read off the enclosing `def` rather than guessed, by walking back to the nearest one and taking
 * its first parameter. Anything else starts at module level, where `log` is the only name that
 * leads anywhere.
 */
function startType(model: monaco.editor.ITextModel, line: number, root: string): string {
    for (let at = line; at > 0; at--) {
        const text = model.getLineContent(at);
        const def = /^\s*(?:async\s+)?def\s+\w+\s*\(\s*([A-Za-z_]\w*)/.exec(text);
        if (def) {
            return def[1] === root ? 'Event' : '';
        }
    }
    return '';
}

function toCompletion(entry: Entry, range: monaco.IRange): monaco.languages.CompletionItem {
    return {
        label: entry.name,
        kind: entry.callable ? monaco.languages.CompletionItemKind.Function : monaco.languages.CompletionItemKind.Field,
        detail: entry.detail,
        documentation: entry.doc ? { value: entry.doc } : undefined,
        // A call gets its parentheses and the cursor between them; an attribute is just the name.
        insertText: entry.callable ? `${entry.name}($0)` : entry.name,
        insertTextRules: entry.callable ? monaco.languages.CompletionItemInsertTextRule.InsertAsSnippet : undefined,
        range,
    };
}

let registered = false;

/** Register the language and its completion provider once, whatever number of editors come and go. */
export function registerPythonLanguage(): void {
    if (registered) {
        return;
    }
    registered = true;

    // Registered eagerly. `python/register` registers a *lazy* grammar: the tokenizer arrives
    // through a dynamic import the first time a Python model is tokenized. That indirection buys
    // nothing when there is one language and it is always the one in use -- and it costs: the
    // chunk it loads is a separate request that has to succeed before a single keyword is
    // coloured, and a build that rewrites dynamic imports (a dev server pre-bundling this package,
    // say) silently leaves the editor monochrome. Registering the grammar here makes it part of
    // this module and removes the failure.
    monaco.languages.register({ id: 'python', extensions: ['.py', '.pyw'], aliases: ['Python', 'py'] });
    monaco.languages.setLanguageConfiguration('python', pythonConf);
    monaco.languages.setMonarchTokensProvider('python', pythonGrammar);

    monaco.languages.registerCompletionItemProvider('python', {
        triggerCharacters: ['.'],
        provideCompletionItems: (model, position) => {
            const upToCursor = model.getValueInRange({
                startLineNumber: position.lineNumber,
                startColumn: 1,
                endLineNumber: position.lineNumber,
                endColumn: position.column,
            });

            // Nothing is offered inside a comment or an unclosed string -- least of all while the
            // object id in `@on("...")` is being typed, which is most of what a script contains.
            const bare = upToCursor.replace(/\\./g, '');
            if (bare.includes('#') || (bare.match(/["']/g) || []).length % 2 === 1) {
                return { suggestions: [] };
            }

            // After a dot: complete the members of whatever the chain in front of it resolves to.
            const chain = /([A-Za-z_]\w*(?:\s*\.\s*[A-Za-z_]\w*)*)\s*\.\s*(\w*)$/.exec(upToCursor);
            if (chain) {
                const parts = chain[1].split('.').map(part => part.trim());
                const written = chain[2];
                const range: monaco.IRange = {
                    startLineNumber: position.lineNumber,
                    startColumn: position.column - written.length,
                    endLineNumber: position.lineNumber,
                    endColumn: position.column,
                };

                // The credentials are the one part of the API the stub cannot describe: their
                // names belong to this installation, so they come from the engine.
                if (parts[0] === 'SECRETS') {
                    return { suggestions: secretSuggestions(parts, range) };
                }

                // A chain rooted in the handler's parameter starts as an Event; anything else
                // starts at module level, where `log` is the only name that leads on.
                const handler = startType(model, position.lineNumber, parts[0]);
                const type = handler ? resolveChain(API, parts.slice(1), handler) : resolveChain(API, parts, '');
                const members = API.members[type];
                if (!members) {
                    return { suggestions: [] };
                }
                return { suggestions: members.map(entry => toCompletion(entry, range)) };
            }

            // Otherwise the names a script starts with.
            const word = model.getWordUntilPosition(position);
            const range: monaco.IRange = {
                startLineNumber: position.lineNumber,
                startColumn: word.startColumn,
                endLineNumber: position.lineNumber,
                endColumn: word.endColumn,
            };
            return { suggestions: API.globals.map(entry => toCompletion(entry, range)) };
        },
    });
}
