document.addEventListener(
    "DOMContentLoaded",
    () => {
        document
            .getElementById("persons-refresh")
            ?.addEventListener("click", loadPersons);

        for (const id of ["persons-output", "persons-memories"]) {
            document
                .getElementById(id)
                ?.addEventListener("click", onPersonAction);
        }

        loadPersons();
        setInterval(loadPersons, 10000);
    }
);

function formatEpoch(value) {
    if (!value) {
        return "-";
    }

    const date = new Date(Number(value) * 1000);

    if (Number.isNaN(date.getTime())) {
        return "-";
    }

    return date.toLocaleString("pt-BR");
}

function describeCurrent(current) {
    if (!current) {
        return "ninguém reconhecido";
    }

    const certeza = current.confidence === "acho" ? "acho que é" : "certeza";

    return `${current.name} (${certeza}, cos ${current.similarity})`;
}

async function loadPersons() {
    setText("persons-status", "Carregando...");

    try {
        const response = await fetch("/api/persons");

        if (!response.ok) {
            throw new Error(`HTTP ${response.status}`);
        }

        const data = await response.json();
        const status = data.reconhecimento || {};
        const people = data.pessoas || [];

        setText("persons-current", describeCurrent(status.current));

        const enrollment = status.enrollment;
        setText(
            "persons-enrollment",
            enrollment
                ? `${enrollment.name}: ${enrollment.samples} amostra(s)`
                : "nenhum"
        );

        const last = status.last_enrollment;
        setText(
            "persons-last-enrollment",
            last
                ? `${last.name}: ${last.status}, ${last.samples} amostra(s) em ${formatEpoch(last.at)}`
                : "-"
        );

        renderPersons(people);

        const ligado = status.enabled ? "reconhecimento ligado" : "reconhecimento desligado";
        setText("persons-status", `${people.length} pessoa(s), ${ligado}`);
    } catch (error) {
        setText("persons-status", "Falhou");

        const output = document.getElementById("persons-output");

        if (output) {
            output.innerHTML = `
                <div class="empty-state error-state">
                    Não consegui carregar as pessoas: ${escapeHtml(error.message)}
                </div>
            `;
        }
    }
}

function renderPersons(people) {
    const output = document.getElementById("persons-output");

    if (!output) {
        return;
    }

    if (!people.length) {
        output.innerHTML = `
            <div class="empty-state">
                Ninguém cadastrado ainda. Diga "Cosmo, esse sou eu, (seu nome)" olhando para ele.
            </div>
        `;
        return;
    }

    const rows = people.map(
        person => `
            <tr>
                <td>${person.id}</td>
                <td>${escapeHtml(person.rotulo || person.nome)}${person.nome_repetido ? ' <strong title="Outra pessoa tem o mesmo nome">(nome repetido)</strong>' : ""}${person.na_frente ? " (na frente)" : ""}</td>
                <td>${person.provisoria ? "provisória" : "nomeada"}</td>
                <td>${person.intimidade ?? "-"} (${escapeHtml(person.faixa || "-")})</td>
                <td>
                    <button data-action="memories" data-id="${person.id}" data-name="${escapeHtml(person.rotulo || person.nome)}">${person.memorias}</button>
                </td>
                <td>${person.amostras}</td>
                <td>${person.aparicoes}</td>
                <td>${escapeHtml(formatEpoch(person.visto_em))}</td>
                <td>
                    <button data-action="rename" data-id="${person.id}" data-name="${escapeHtml(person.nome)}">Renomear</button>
                    <button data-action="merge" data-id="${person.id}" data-name="${escapeHtml(person.rotulo || person.nome)}">Juntar com…</button>
                    <button data-action="delete" data-id="${person.id}" data-name="${escapeHtml(person.nome)}">Apagar</button>
                </td>
            </tr>
        `
    ).join("");

    output.innerHTML = `
        <div class="table-wrap">
            <table>
                <thead>
                    <tr>
                        <th>Id</th>
                        <th>Nome</th>
                        <th>Tipo</th>
                        <th>Intimidade</th>
                        <th>Memórias</th>
                        <th>Amostras</th>
                        <th>Aparições</th>
                        <th>Visto por último</th>
                        <th>Ações</th>
                    </tr>
                </thead>
                <tbody>${rows}</tbody>
            </table>
        </div>
    `;
}

async function showMemories(id, name) {
    const target = document.getElementById("persons-memories");

    if (!target) {
        return;
    }

    const response = await fetch(`/api/persons/${id}/memories`);

    if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
    }

    const rows = await response.json();

    if (!rows.length) {
        target.innerHTML = `<div class="empty-state">${escapeHtml(name)} (#${id}): nenhuma memória.</div>`;
        return;
    }

    target.innerHTML = `
        <h3>Memórias de ${escapeHtml(name)} (#${id})</h3>
        <div class="table-wrap">
            <table>
                <thead>
                    <tr><th>Categoria</th><th>Memória</th><th>Criada em</th><th></th></tr>
                </thead>
                <tbody>
                    ${rows.map(row => `
                        <tr>
                            <td>${escapeHtml(row.categoria)}</td>
                            <td>${escapeHtml(row.conteudo)}</td>
                            <td>${escapeHtml(formatTimestamp(row.criada_em))}</td>
                            <td><button data-action="forget" data-memory="${row.id}" data-id="${id}" data-name="${escapeHtml(name)}">Apagar</button></td>
                        </tr>
                    `).join("")}
                </tbody>
            </table>
        </div>
    `;
}

async function onPersonAction(event) {
    const button = event.target.closest("button[data-action]");

    if (!button) {
        return;
    }

    const id = button.dataset.id;
    const name = button.dataset.name;

    try {
        if (button.dataset.action === "rename") {
            const novo = window.prompt(`Novo nome para ${name} (#${id}):`, name);

            if (!novo || !novo.trim()) {
                return;
            }

            const response = await fetch(
                `/api/persons/${id}/rename`,
                {
                    method: "POST",
                    headers: {"Content-Type": "application/json"},
                    body: JSON.stringify({nome: novo.trim()})
                }
            );

            const data = await response.json();

            if (!response.ok) {
                throw new Error(data.erro || `HTTP ${response.status}`);
            }
        }

        if (button.dataset.action === "memories") {
            await showMemories(id, name);
            return;
        }

        if (button.dataset.action === "forget") {
            if (!window.confirm("Apagar esta memória?")) {
                return;
            }

            const response = await fetch(`/api/memories/${button.dataset.memory}`, {method: "DELETE"});

            if (!response.ok) {
                const data = await response.json();
                throw new Error(data.erro || `HTTP ${response.status}`);
            }

            await showMemories(id, name);
            loadPersons();
            return;
        }

        if (button.dataset.action === "merge") {
            const alvo = window.prompt(
                `Juntar ${name} (#${id}) com qual pessoa? Digite o id dela. ` +
                `${name} some e as amostras e memórias passam para a outra.`
            );

            if (!alvo || !alvo.trim()) {
                return;
            }

            const response = await fetch(
                `/api/persons/${id}/merge`,
                {
                    method: "POST",
                    headers: {"Content-Type": "application/json"},
                    body: JSON.stringify({com: Number(alvo.trim())})
                }
            );

            const data = await response.json();

            if (!response.ok) {
                throw new Error(data.erro || `HTTP ${response.status}`);
            }
        }

        if (button.dataset.action === "delete") {
            if (!window.confirm(`Apagar ${name} (#${id})? Somem também todas as amostras do rosto e as memórias e curiosidades ligadas a essa pessoa.`)) {
                return;
            }

            const response = await fetch(`/api/persons/${id}`, {method: "DELETE"});
            const data = await response.json();

            if (!response.ok) {
                throw new Error(data.erro || `HTTP ${response.status}`);
            }
        }
    } catch (error) {
        window.alert(`Não deu: ${error.message}`);
    }

    loadPersons();
}
