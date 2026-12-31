/**
 * Everything that makes this tab the Python editor.
 *
 * The rest of the tab reads these values and hardcodes none of them, so another script engine can
 * reuse the tab by replacing this one file. What the members mean is described on `EngineConfig`.
 */
import type { EngineConfig } from './types';
import { parseLog } from './log';
import { registerPythonLanguage, setSecrets } from './python-language';
import enDoc from './assets/doc/en.md?raw';
import deDoc from './assets/doc/de.md?raw';

export const ENGINE: EngineConfig = {
    adapter: 'python',
    engineType: 'Python/py',
    prefix: 'script.py.',
    storagePrefix: 'python',
    language: 'python',
    extension: 'py',
    // Python is indentation, so four spaces, the way PEP 8 has it.
    tabSize: 4,
    registerLanguage: registerPythonLanguage,
    template: `# A Python logic script.
# on, schedule, set_state, get_state, send_to, log, on_stop and SECRETS are
# provided -- there is nothing to import.
#
# The handler receives one event object: id, state, old_state, name,
# channel_name, device_name, enum_names, common, native.

@on("system.adapter.admin.0.alive")
def react(event):
    log.info(f"{event.id} is now {event.state.val}")
`,
    cron: {
        // Five fields only: the engine's parser is a plain cron, no seconds.
        maxFields: 5,
        // A fresh expression needs the decorator written around it.
        snippet: expression => `@schedule("${expression}")\n`,
    },
    parseLog,
    texts: {
        title: {
            en: 'Python scripts',
            de: 'Python-Skripte',
            ru: 'Скрипты Python',
            pt: 'Scripts Python',
            nl: 'Python-scripts',
            fr: 'Scripts Python',
            it: 'Script Python',
            es: 'Scripts de Python',
            pl: 'Skrypty Pythona',
            uk: 'Скрипти Python',
            'zh-cn': 'Python 脚本',
        },
        noScripts: {
            en: 'No Python scripts yet. Use "New" to create one.',
            de: 'Noch keine Python-Skripte. Mit "Neu" eines anlegen.',
            ru: 'Скриптов Python пока нет. Нажмите «Создать».',
            pt: 'Ainda não há scripts Python. Use "Novo" para criar um.',
            nl: 'Nog geen Python-scripts. Gebruik "Nieuw" om er een aan te maken.',
            fr: 'Aucun script Python pour l\'instant. Utilisez "Nouveau" pour en créer un.',
            it: 'Nessuno script Python ancora. Usa "Nuovo" per crearne uno.',
            es: 'Todavía no hay scripts de Python. Use "Nuevo" para crear uno.',
            pl: 'Brak skryptów Pythona. Użyj "Nowy", aby utworzyć skrypt.',
            uk: 'Python-скриптів ще немає. Скористайтеся "Новий", щоб створити.',
            'zh-cn': '还没有 Python 脚本。使用"新建"创建一个。',
        },
        noInstance: {
            en: 'no python instance',
            de: 'keine python-Instanz',
            ru: 'нет экземпляра python',
            pt: 'nenhuma instância python',
            nl: 'geen python-instantie',
            fr: 'aucune instance python',
            it: 'nessuna istanza python',
            es: 'sin instancia de python',
            pl: 'brak instancji python',
            uk: 'немає екземпляра python',
            'zh-cn': '无 python 实例',
        },
        noInstanceToAssign: {
            en: 'There is no python instance to assign the script to.',
            de: 'Es gibt keine python-Instanz, der das Skript zugeordnet werden kann.',
            ru: 'Нет экземпляра python, которому можно назначить скрипт.',
            pt: 'Não há nenhuma instância python à qual atribuir o script.',
            nl: 'Er is geen python-instantie om het script aan toe te wijzen.',
            fr: "Il n'y a aucune instance python à laquelle attribuer le script.",
            it: "Non c'è nessuna istanza python a cui assegnare lo script.",
            es: 'No hay ninguna instancia de python a la que asignar el script.',
            pl: 'Brak instancji python, do której można przypisać skrypt.',
            uk: 'Немає екземпляра python, якому можна призначити скрипт.',
            'zh-cn': '没有可分配该脚本的 python 实例。',
        },
    },
    // ruff, from the engine's own environment.
    format: true,
    setSecrets,
    execution: true,
    // Only the languages the documentation is actually written in; anything else reads English.
    docs: { en: enDoc, de: deDoc },
};
