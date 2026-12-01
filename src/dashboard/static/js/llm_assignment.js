// Use-Case-Konfiguration: Modell suchen, pruefen und zuordnen in einem Schritt.
// Die Regeln (Probe vor dem Speichern, Katalog-Abgleich) liegen auf dem Server
// (core/llm/model_assignment.py); dieses Skript zeigt nur an, was der Server meldet.
(function () {
    'use strict';

    const API = '/llm-config/api/assignment';
    const defaults = (window.LLM_ASSIGNMENT && window.LLM_ASSIGNMENT.defaults) || {};
    let catalogProviders = [];
    let useCasesWithoutCatalog = [];
    const rows = {};

    function esc(text) {
        const div = document.createElement('div');
        div.textContent = text === null || text === undefined ? '' : String(text);
        return div.innerHTML;
    }

    function seconds(ms) {
        return (ms / 1000).toLocaleString('de-DE', { maximumFractionDigits: 1 }) + ' s';
    }

    function providerOf(modelId) {
        return modelId && modelId.includes('/') ? modelId.split('/')[0] : '';
    }

    function contextText(length) {
        if (!length) return '';
        if (length >= 1000000) return (length / 1000000).toLocaleString('de-DE', { maximumFractionDigits: 1 }) + ' Mio. Token Kontext';
        return Math.round(length / 1000).toLocaleString('de-DE') + ' Tsd. Token Kontext';
    }

    function priceText(hit) {
        const input = hit.price_input_per_million;
        const output = hit.price_output_per_million;
        if (input === null || input === undefined) return '';
        if (input === 0 && !output) return 'kostenlos';
        const fmt = v => '$' + Number(v).toLocaleString('de-DE', { maximumFractionDigits: 2 });
        return `${fmt(input)} Eingabe / ${fmt(output || 0)} Ausgabe je 1 Mio. Token`;
    }

    const BADGES = {
        listed: ['bg-success', 'im OpenRouter-Katalog'],
        missing: ['bg-danger', 'nicht mehr bei OpenRouter'],
        unchecked: ['bg-warning text-dark', 'Katalog nicht geprüft'],
        no_catalog: ['bg-secondary', 'kein Katalog-Abgleich'],
        unassigned: ['bg-light text-dark border', 'nichts zugeordnet'],
    };

    function renderCurrent(row) {
        const info = row.info;
        const badge = BADGES[info.catalog_status];
        if (!badge) {
            // Unbekannter Status vom Server: sichtbar machen statt raten.
            row.current.innerHTML = `<span class="text-danger">Unbekannter Status: ${esc(info.catalog_status)}</span>`;
            return;
        }
        const model = info.model_id ? `<code>${esc(info.model_id)}</code> ` : '';
        row.current.innerHTML = `${model}<span class="badge ${badge[0]}">${badge[1]}</span>`;
    }

    function renderHint(row) {
        const provider = row.provider.value;
        const info = row.info;
        const parts = [];
        const viaCatalog = catalogProviders.includes(provider) && !useCasesWithoutCatalog.includes(info.use_case);
        if (viaCatalog) {
            parts.push('Treffer kommen aus dem OpenRouter-Katalog.');
        } else {
            parts.push('Für diesen Anbieter gibt es hier keinen Katalog-Abgleich: Die Liste zeigt bekannte Modelle, ein neuer Name lässt sich frei eingeben.');
        }
        if (info.has_probe) {
            parts.push(`Vor dem Speichern läuft eine Probe (${esc(info.probe_label)}).` +
                (viaCatalog ? '' : ' Sie ist hier die einzige Rückkontrolle.'));
            row.assign.textContent = 'Prüfen und zuordnen';
        } else {
            parts.push(`<strong>Keine Probe möglich:</strong> ${esc(info.no_probe_reason)} Zuordnen geht nur ausdrücklich ohne Probe.`);
            row.assign.textContent = 'Ohne Probe zuordnen';
        }
        row.hint.innerHTML = parts.join(' ');
    }

    function clearSelection(row) {
        row.selected = null;
        row.assign.disabled = true;
    }

    function select(row, hit) {
        row.selected = hit.model_name;
        row.search.value = hit.model_name;
        row.hits.innerHTML = '';
        row.assign.disabled = false;
    }

    function renderHits(row, data) {
        row.hits.innerHTML = '';
        if (data.message) {
            row.hits.innerHTML = `<div class="list-group-item list-group-item-warning small">${esc(data.message)}</div>`;
            return;
        }
        if (!data.hits.length) {
            row.hits.innerHTML = '<div class="list-group-item small text-muted">Keine Treffer.</div>';
            return;
        }
        data.hits.forEach(hit => {
            const item = document.createElement('button');
            item.type = 'button';
            item.className = 'list-group-item list-group-item-action';
            const details = [contextText(hit.context_length), priceText(hit)].filter(Boolean).join(' · ');
            let note = '';
            if (hit.free_entry) note = '<span class="badge bg-info text-dark">neuer Name – wird durch die Probe geprüft</span>';
            else if (!hit.known) note = '<span class="badge bg-info text-dark">neu – wird beim Zuordnen angelegt</span>';
            else if (hit.enabled === false) note = '<span class="badge bg-secondary">abgeschaltet – wird beim Zuordnen aktiviert</span>';
            const title = hit.name && hit.name !== hit.model_name ? ` <span class="text-muted">– ${esc(hit.name)}</span>` : '';
            item.innerHTML = `<div><code>${esc(hit.model_name)}</code>${title} ${note}</div>` +
                (details ? `<div class="small text-muted">${esc(details)}</div>` : '');
            // mousedown statt click: sonst schliesst das Verlassen des Feldes die Liste vor dem Klick.
            item.addEventListener('mousedown', event => { event.preventDefault(); select(row, hit); });
            row.hits.appendChild(item);
        });
    }

    function search(row) {
        const params = new URLSearchParams({ use_case: row.info.use_case, provider: row.provider.value, q: row.search.value });
        const ticket = ++row.ticket;
        fetch(`${API}/search?${params}`)
            .then(response => response.json())
            .then(body => {
                if (ticket !== row.ticket) return; // aeltere Antwort, inzwischen ueberholt
                if (body.status !== 'success') throw new Error(body.message || 'Suche fehlgeschlagen');
                renderHits(row, body.data);
            })
            .catch(error => {
                row.hits.innerHTML = `<div class="list-group-item list-group-item-danger small">Suche fehlgeschlagen: ${esc(error.message)}</div>`;
            });
    }

    const ACTION_TEXT = {
        created: 'neu unter „Available LLMs“ angelegt',
        use_case_added: 'Use-Case am Modell ergänzt',
        enabled: 'Modell wieder aktiviert',
    };

    function renderResult(row, data) {
        const probe = data.probe;
        if (data.saved) {
            const parts = ['✓ Zugeordnet'];
            parts.push(probe ? `Probe bestanden in ${seconds(probe.duration_ms)}` : 'ohne Probe gespeichert');
            (data.actions || []).forEach(action => parts.push(ACTION_TEXT[action] || action));
            row.result.innerHTML = `<div class="alert alert-success py-2 mb-0">${esc(parts.join(' · '))}</div>`;
            return;
        }
        const duration = probe ? ` (nach ${seconds(probe.duration_ms)})` : '';
        const kept = row.info.model_id ? `Die bisherige Zuordnung bleibt: ${row.info.model_id}.` : 'Es bleibt bei „nichts zugeordnet“.';
        const reason = probe ? probe.message : data.message;
        row.result.innerHTML = `<div class="alert alert-danger py-2 mb-0"><strong>✗ Nicht gespeichert${esc(duration)}.</strong> ` +
            `${esc(reason)}<br><span class="small">${esc(kept)}</span></div>`;
    }

    function assign(row) {
        if (!row.selected) return;
        const withoutProbe = !row.info.has_probe;
        if (withoutProbe && !window.confirm(
            `Für diesen Use-Case gibt es keine Probe (${row.info.no_probe_reason})\n\n` +
            `"${row.provider.value}/${row.selected}" wirklich ungeprüft zuordnen?`)) {
            return;
        }
        row.assign.disabled = true;
        row.search.disabled = true;
        row.result.innerHTML = `<div class="alert alert-secondary py-2 mb-0">${withoutProbe ? 'Speichere …' : 'Probe läuft …'}</div>`;
        fetch(`${API}/assign`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                use_case: row.info.use_case,
                provider: row.provider.value,
                model_name: row.selected,
                force_without_probe: withoutProbe,
            }),
        })
            .then(response => response.json())
            .then(body => {
                if (!body.data) throw new Error(body.message || 'Unbekannter Fehler');
                renderResult(row, body.data);
                if (body.data.saved) {
                    row.search.value = '';
                    clearSelection(row);
                    return loadOverview();
                }
            })
            .catch(error => {
                row.result.innerHTML = `<div class="alert alert-danger py-2 mb-0"><strong>✗ Nicht gespeichert.</strong> ${esc(error.message)}</div>`;
            })
            .finally(() => {
                row.search.disabled = false;
                row.assign.disabled = !row.selected;
            });
    }

    function setupRow(element) {
        const row = {
            element,
            provider: element.querySelector('.uc-provider'),
            search: element.querySelector('.uc-search'),
            hits: element.querySelector('.uc-hits'),
            assign: element.querySelector('.uc-assign'),
            current: element.querySelector('.uc-current'),
            hint: element.querySelector('.uc-hint'),
            result: element.querySelector('.uc-result'),
            selected: null,
            ticket: 0,
            timer: null,
            providerTouched: false,
            info: null,
        };
        row.provider.addEventListener('change', () => {
            row.providerTouched = true;
            row.search.value = '';
            clearSelection(row);
            renderHint(row);
        });
        row.search.addEventListener('input', () => {
            clearSelection(row);
            clearTimeout(row.timer);
            row.timer = setTimeout(() => search(row), 250);
        });
        row.search.addEventListener('focus', () => search(row));
        row.search.addEventListener('blur', () => { row.ticket++; row.hits.innerHTML = ''; });
        row.assign.addEventListener('click', () => assign(row));
        rows[element.dataset.useCase] = row;
    }

    function loadOverview(refresh) {
        const note = document.getElementById('assignment-catalog-note');
        return fetch(`${API}/overview${refresh ? '?refresh=1' : ''}`)
            .then(response => response.json())
            .then(body => {
                if (body.status !== 'success') throw new Error(body.message || 'Übersicht nicht ladbar');
                catalogProviders = body.data.catalog_providers;
                useCasesWithoutCatalog = body.data.use_cases_without_catalog;
                const catalog = body.data.catalog;
                note.className = 'alert py-2 ' + (catalog.state === 'ok' ? 'alert-light border' : 'alert-warning');
                note.textContent = catalog.message;
                body.data.use_cases.forEach(info => {
                    const row = rows[info.use_case];
                    if (!row) return;
                    row.info = info;
                    if (!row.providerTouched) {
                        const wanted = providerOf(info.model_id) || (defaults[info.use_case] || {}).provider;
                        if (wanted && Array.from(row.provider.options).some(option => option.value === wanted)) {
                            row.provider.value = wanted;
                        }
                    }
                    row.search.disabled = false;
                    renderCurrent(row);
                    renderHint(row);
                });
            })
            .catch(error => {
                note.className = 'alert alert-danger py-2';
                note.textContent = `Die Zuordnungen konnten nicht geladen werden: ${error.message}`;
            });
    }

    document.querySelectorAll('.uc-row').forEach(setupRow);
    const refreshButton = document.getElementById('assignment-refresh');
    if (refreshButton) refreshButton.addEventListener('click', () => loadOverview(true));
    // Wird nach einem Import im Reiter "Available LLMs" aufgerufen.
    window.reloadAllUseCaseDropdowns = () => loadOverview();
    loadOverview();
})();
