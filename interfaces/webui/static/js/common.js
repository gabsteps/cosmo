function setText(id, value) {
    const element = document.getElementById(id);

    if (!element) {
        return;
    }

    element.textContent = value ?? "-";
}

function formatBoolean(value) {
    return value ? "true" : "false";
}

function escapeHtml(value) {
    return String(value ?? "")
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#039;");
}

function formatTimestamp(value) {
    if (!value) {
        return "-";
    }

    let normalized = String(value);

    if (
        normalized.includes("T") &&
        (
            normalized.endsWith("Z") ||
            normalized.includes("+00:00")
        )
    ) {
        const date = new Date(normalized);

        if (!Number.isNaN(date.getTime())) {
            return date.toLocaleString(
                "pt-BR",
                {
                    year: "numeric",
                    month: "2-digit",
                    day: "2-digit",
                    hour: "2-digit",
                    minute: "2-digit",
                    second: "2-digit"
                }
            );
        }
    }

    normalized = normalized.replace(" ", "T");

    const date = new Date(`${normalized}Z`);

    if (Number.isNaN(date.getTime())) {
        return value;
    }

    return date.toLocaleString(
        "pt-BR",
        {
            year: "numeric",
            month: "2-digit",
            day: "2-digit",
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit"
        }
    );
}

// Situação da imagem da câmera servida pela WebUI (vision.snapshot_status):
// diz se a foto exibida é atual ou velha e por quê.
function formatAge(seconds) {
    const value = Number(seconds);

    if (!Number.isFinite(value)) {
        return "?";
    }

    if (value < 60) {
        return `${Math.round(value)} s`;
    }

    if (value < 3600) {
        return `${Math.round(value / 60)} min`;
    }

    return `${(value / 3600).toFixed(1)} h`;
}

function formatClock(value) {
    if (!value) {
        return "?";
    }

    const date = new Date(value);

    if (Number.isNaN(date.getTime())) {
        return String(value);
    }

    return date.toLocaleTimeString("pt-BR");
}

function describeVisionSnapshot(vision) {
    const status = vision?.snapshot_status ?? null;
    const when = `de ${formatClock(vision?.snapshot_file_at)} (há ${formatAge(vision?.snapshot_age_seconds)})`;

    switch (status) {
        case "live":
            return { status, stale: false, level: "ok", text: `Ao vivo · ${formatClock(vision.snapshot_file_at)}` };
        case "black":
            return { status, stale: true, level: "error", text: `Câmera entregando quadros PRETOS agora · mostrando a última imagem boa, ${when}` };
        case "error":
            return { status, stale: true, level: "error", text: `Câmera sem imagem (erro ou parada) · mostrando imagem antiga, ${when}` };
        case "dark":
            return { status, stale: true, level: "warning", text: `Cena escura agora · mostrando a última imagem clara, ${when}` };
        case "stale":
            return { status, stale: true, level: "warning", text: `Imagem velha, ${when}` };
        case "none":
            return { status, stale: true, level: "warning", text: "Sem imagem da câmera" };
        default:
            return { status, stale: false, level: "unknown", text: "" };
    }
}
