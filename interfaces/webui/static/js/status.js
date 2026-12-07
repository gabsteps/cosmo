let statusEventSource = null;

document.addEventListener(
    "DOMContentLoaded",
    () => {
        bindStatusControls();
        connectStatusStream();
    }
);

function bindStatusControls() {
    const refresh = document.getElementById("status-refresh");
    const live = document.getElementById("status-live");

    if (refresh) {
        refresh.addEventListener(
            "click",
            loadStatusOnce
        );
    }

    if (live) {
        live.addEventListener(
            "change",
            () => {
                if (live.checked) {
                    connectStatusStream();
                } else {
                    disconnectStatusStream();
                    setText("status-state", "Ao vivo pausado");
                }
            }
        );
    }
}

function connectStatusStream() {
    disconnectStatusStream();

    statusEventSource = new EventSource(
        "/api/status/stream"
    );

    statusEventSource.onopen = () => {
        setText("topbar-status", "Conectado");
        setText("status-state", "Ao vivo");
    };

    statusEventSource.onerror = () => {
        setText("topbar-status", "Desconectado");
        setText("status-state", "Erro no stream");
    };

    statusEventSource.onmessage = event => {
        try {
            const snapshot = JSON.parse(
                event.data
            );

            renderStatus(
                snapshot
            );

        } catch (error) {
            setText(
                "status-state",
                `Erro ao ler dados: ${error.message}`
            );
        }
    };
}

function disconnectStatusStream() {
    if (statusEventSource) {
        statusEventSource.close();
        statusEventSource = null;
    }
}

async function loadStatusOnce() {
    setText(
        "status-state",
        "Carregando..."
    );

    try {
        const response = await fetch(
            "/api/status/compact"
        );

        if (!response.ok) {
            throw new Error(
                `HTTP ${response.status}`
            );
        }

        const snapshot = await response.json();

        renderStatus(
            snapshot
        );

        setText(
            "status-state",
            "Carregado"
        );

    } catch (error) {
        setText(
            "status-state",
            "Falhou"
        );

        const output = document.getElementById(
            "status-output"
        );

        if (output) {
            output.textContent = `Falha ao carregar status: ${error.message}`;
        }
    }
}

function renderStatus(snapshot) {
    const output = document.getElementById(
        "status-output"
    );

    if (!output) {
        return;
    }

    output.textContent = JSON.stringify(
        snapshot,
        null,
        2
    );
}