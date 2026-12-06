let lastHeartbeatCount = null;

document.addEventListener(
    "DOMContentLoaded",
    () => {
        connectStatusStream();
    }
);

function connectStatusStream() {
    const source = new EventSource("/api/status/stream");
    const topbar = document.getElementById("topbar-status");

    source.onopen = () => {
        setText("topbar-status", "Conectado");
        topbar?.classList.remove("is-off");
    };

    source.onerror = () => {
        setText("topbar-status", "Desconectado");
        topbar?.classList.add("is-off");
    };

    source.onmessage = event => {
        const status = JSON.parse(event.data);

        updateDashboard(status);
    };
}

function updateDashboard(status) {
    updateRuntime(status);
    updateEventBus(status);
    updateSystem(status);
    updateProcess(status);
    updateVision(status);
    updateDatabase(status);
    updateBehavior(status);
    updatePersonality(status);
    updateAlerts(status);
}

// Barra de 0 a 100. level=true colore por faixa (uso de máquina).
function setMeter(id, value, level = false) {
    const bar = document.getElementById(id);

    if (!bar) {
        return;
    }

    const number = Number(value);
    const pct = Number.isFinite(number) ? Math.max(0, Math.min(100, number)) : 0;

    bar.style.width = `${pct}%`;

    if (level) {
        bar.classList.remove("level-ok", "level-warn", "level-bad");
        bar.classList.add(pct >= 90 ? "level-bad" : pct >= 75 ? "level-warn" : "level-ok");
    }
}

function setFlag(id, value) {
    const element = document.getElementById(id);

    if (!element) {
        return;
    }

    element.textContent = value ? "sim" : "não";
    element.closest(".flag")?.classList.toggle("is-on", Boolean(value));
}

// Contadores de falha ficam vermelhos quando passam de zero.
function setCounter(id, value) {
    setText(id, value ?? 0);

    const tile = document.getElementById(id)?.closest("[data-bad-when-positive]");

    tile?.classList.toggle("is-bad", Number(value ?? 0) > 0);
}

function updateRuntime(status) {
    const mode = status.mode ?? "unknown";
    const runtimeMode = document.getElementById("runtime-mode");

    if (runtimeMode) {
        runtimeMode.textContent = mode;
        runtimeMode.className = `runtime-mode mode-${mode}`;
    }

    setText("previous-mode", status.previous_mode ?? "-");
    setText("system-uptime", status.uptime_human ?? "00:00:00");
    setFlag("tts-active", status.tts_active);
    setFlag("llm-active", status.llm_active);
    setFlag("capture-active", status.capture_active);

    updateHeartbeat(status);
}

function updateHeartbeat(status) {
    const heart = document.getElementById("heartbeat-heart");
    const sub = document.getElementById("heartbeat-sub");

    if (!heart || !sub) {
        return;
    }

    const alive = Boolean(status.heartbeat_alive);
    const count = status.heartbeat_count ?? 0;

    heart.classList.toggle("alive", alive);
    heart.classList.toggle("dead", !alive);

    sub.textContent = alive
        ? `Batendo normal. Contagem: ${count}`
        : "Batimento indisponível.";

    if (
        lastHeartbeatCount !== null &&
        count !== lastHeartbeatCount
    ) {
        heart.classList.remove("beat");

        void heart.offsetWidth;

        heart.classList.add("beat");
    }

    lastHeartbeatCount = count;
}

function updateEventBus(status) {
    setText("queue-size", status.queue_size ?? 0);
    setText("events-received", status.events_received ?? 0);
    setText("events-completed", status.events_completed ?? 0);
    setText("events-no-listeners", status.events_no_listeners ?? 0);
    setCounter("events-failed", status.events_failed);
    setCounter("listener-timeouts", status.listener_timeouts);
    setCounter("listener-errors", status.listener_errors);
    setText("heartbeat-count", status.heartbeat_count ?? 0);
    setText("heartbeat-alive", status.heartbeat_alive ? "vivo" : "parado");
}

function updateSystem(status) {
    const system = status.system ?? {};

    setText("system-cpu", `${system.cpu_percent ?? 0}%`);
    setText("system-ram", `${system.memory_percent ?? 0}%`);
    setText("system-disk", `${system.disk_percent ?? 0}%`);
    setMeter("system-cpu-bar", system.cpu_percent, true);
    setMeter("system-ram-bar", system.memory_percent, true);
    setMeter("system-disk-bar", system.disk_percent, true);

    setText(
        "system-temperature",
        system.temperature_celsius === null ||
        system.temperature_celsius === undefined
            ? "-"
            : `${system.temperature_celsius} °C`
    );

    setText("system-download", system.network_download_human ?? "0 B/s");
    setText("system-upload", system.network_upload_human ?? "0 B/s");
}

function updateProcess(status) {
    const process = status.system?.process ?? {};

    setText("process-pid", process.pid ?? "-");
    setText("process-status", process.status ?? "-");
    setText("process-cpu", `${process.cpu_percent ?? 0}%`);
    setText("process-memory-rss", process.memory_rss_human ?? "0 MB");
    setText("process-memory-percent", `${process.memory_percent ?? 0}%`);
    setText("process-threads", process.threads ?? 0);
    setText("process-open-files", process.open_files ?? 0);
}

function updateVision(status) {
    const vision = status.vision ?? {};

    const cameraStatus = vision.camera_active
        ? (
            vision.camera_available
                ? "ativa"
                : "indisponível"
        )
        : "inativa";

    // Câmera aberta mas entregando quadros pretos não é "ativa" de verdade.
    const black = vision.camera_state === "black";
    const snapshot = describeVisionSnapshot(vision);
    const stateText = black ? " · quadros pretos" : "";

    setText(
        "vision-camera-status",
        (vision.auto_capture
            ? `${cameraStatus} / auto`
            : cameraStatus) + stateText
    );

    const pill = document.getElementById("vision-camera-status")?.parentElement;

    if (pill) {
        const bad = Boolean(vision.camera_active && (!vision.camera_available || black));

        pill.classList.toggle("is-on", Boolean(vision.camera_active && vision.camera_available && !black));
        pill.classList.toggle("is-bad", bad);
    }

    setText(
        "vision-snapshot-note",
        snapshot.text || "-"
    );

    document.getElementById("vision-snapshot-note")?.classList.toggle(
        "has-error",
        snapshot.stale
    );

    setText(
        "vision-resolution",
        vision.width && vision.height
            ? `${vision.width}×${vision.height}`
            : "-"
    );

    setText(
        "vision-brightness",
        vision.last_brightness === null ||
        vision.last_brightness === undefined
            ? "-"
            : Number(vision.last_brightness).toFixed(2)
    );

    const quality = vision.image_quality ?? "unknown";
    const qualityElement = document.getElementById("vision-quality");

    if (qualityElement) {
        qualityElement.textContent = quality;
        qualityElement.className = "tile-value tile-text";
        qualityElement.classList.add(`vision-quality-${quality}`);
    }

    const errorElement = document.getElementById("vision-error");

    if (errorElement) {
        if (vision.last_error) {
            errorElement.textContent = vision.last_error;
            errorElement.classList.add("has-error");
        } else {
            errorElement.textContent = "Sem erros na visão.";
            errorElement.classList.remove("has-error");
        }
    }
}

function updateDatabase(status) {
    const database = status.database ?? {};

    setText("database-size", database.database_size_human ?? "0 B");
    setText("database-users", database.users_count ?? 0);
    setText("database-memories", database.memories_count ?? 0);
    setText("database-conversations", database.conversations_count ?? 0);
    setText("database-events", database.events_count ?? 0);
    setText("database-logs", database.logs_count ?? 0);
    setText("database-last-event", database.last_event_type ?? "-");
}

const PRESENCE_LABELS = {
    present: "tem gente por perto",
    absent: "ninguém por perto",
    unknown: "não sei ainda",
};

function updateBehavior(status) {
    const behavior = status.behavior ?? {};
    const drives = behavior.drives ?? {};

    for (const key of ["energy", "boredom", "curiosity", "sociability"]) {
        setText(`behavior-${key}`, drives[key] ?? "-");
        setMeter(`behavior-${key}-bar`, drives[key]);
    }

    const presence = behavior.presence ?? "unknown";
    const presenceElement = document.getElementById("behavior-presence");

    if (presenceElement) {
        presenceElement.textContent = PRESENCE_LABELS[presence]
            ? `${PRESENCE_LABELS[presence]} (${presence})`
            : presence;
        presenceElement.className = `presence-big presence-${presence}`;
    }

    setText(
        "behavior-spoken",
        `${behavior.spoken_last_hour ?? 0} / ${behavior.max_per_hour ?? "-"}`
    );

    let state = "ativo";

    if (behavior.enabled === false) {
        state = "desligado";
    } else if (behavior.paused) {
        state = `pausado (${behavior.paused_minutes_left} min)`;
    } else if (behavior.quiet_now) {
        state = "horário de silêncio";
    } else if (behavior.blocked_by) {
        state = `esperando: ${behavior.blocked_by}`;
    }

    setText("behavior-state", state);
    setText("behavior-mood", behavior.mood ?? "-");
    setText("behavior-last", behavior.last_behavior ?? "-");
}

let lastPersonalityJson = null;

function updatePersonality(status) {
    const personality = status.personality ?? {};
    const json = JSON.stringify(personality);

    // O snapshot muda pouco: só redesenha quando muda.
    if (json === lastPersonalityJson) {
        return;
    }

    lastPersonalityJson = json;

    const traits = document.getElementById("personality-traits");

    if (traits && Array.isArray(personality.traits)) {
        traits.innerHTML = personality.traits.map(trait => {
            const trend = trait.trend_7d ?? 0;
            const arrow = trend > 0
                ? `<span class="trend trend-up">▲ +${escapeHtml(trend)}</span>`
                : trend < 0
                    ? `<span class="trend trend-down">▼ ${escapeHtml(trend)}</span>`
                    : `<span class="trend">=</span>`;
            const value = Number(trait.value);
            const base = Number(trait.base);
            const width = Number.isFinite(value) ? Math.max(0, Math.min(100, value)) : 0;
            const mark = Number.isFinite(base)
                ? `<i class="meter-mark" style="left: ${Math.max(0, Math.min(100, base))}%"></i>`
                : "";

            return `
                <div class="meter-row">
                    <span class="meter-label">${escapeHtml(trait.label)}</span>
                    <span class="meter-value">${escapeHtml(trait.value ?? "-")}</span>
                    <div class="meter"><span style="width: ${width}%"></span>${mark}</div>
                    <div class="meter-extra">
                        <span>partida ${escapeHtml(trait.base ?? "-")}</span>
                        <span>7 dias: ${arrow}</span>
                    </div>
                </div>
            `;
        }).join("");
    }

    const last = personality.last_reflection ?? {};
    let reflection = last.day ? `${last.day} (${last.mode ?? "-"})` : "nenhuma ainda";

    if (personality.pending_sessions) {
        reflection += ` / ${personality.pending_sessions} conversas na fila`;
    }

    setText("personality-reflection", reflection);

    const changes = document.getElementById("personality-changes");

    if (changes) {
        const items = personality.recent_changes ?? [];

        changes.innerHTML = items.length
            ? items.map(change => `
                <div class="change-item">
                    <div class="change-top">
                        <span class="change-what">
                            ${escapeHtml(change.label ?? change.parameter)}
                            ${escapeHtml(change.from)} → ${escapeHtml(change.to)}
                        </span>
                        <span class="change-date">${escapeHtml(String(change.at ?? "").slice(0, 10))}</span>
                    </div>
                    ${change.reason ? `<div class="change-reason">${escapeHtml(change.reason)}</div>` : ""}
                </div>
            `).join("")
            : `<div class="empty-note">Nenhuma mudança ainda.</div>`;
    }
}

function updateAlerts(status) {
    const alerts = [];
    const system = status.system ?? {};
    const process = system.process ?? {};
    const vision = status.vision ?? {};

    if (!status.heartbeat_alive) {
        alerts.push({
            level: "error",
            text: "Batimento parado ou indisponível."
        });
    }

    if ((status.events_failed ?? 0) > 0) {
        alerts.push({
            level: "warning",
            text: `Barramento com ${status.events_failed} evento(s) que falharam.`
        });
    }

    if ((status.listener_errors ?? 0) > 0) {
        alerts.push({
            level: "warning",
            text: `${status.listener_errors} erro(s) de ouvinte.`
        });
    }

    if ((status.listener_timeouts ?? 0) > 0) {
        alerts.push({
            level: "warning",
            text: `${status.listener_timeouts} timeout(s) de ouvinte.`
        });
    }

    if (status.last_error) {
        alerts.push({
            level: "error",
            text: `Erro no runtime: ${status.last_error}`
        });
    }

    if ((system.memory_percent ?? 0) >= 85) {
        alerts.push({
            level: "warning",
            text: `RAM alta: ${system.memory_percent}%.`
        });
    }

    if ((system.disk_percent ?? 0) >= 90) {
        alerts.push({
            level: "warning",
            text: `Disco quase cheio: ${system.disk_percent}%.`
        });
    }

    if (
        system.temperature_celsius !== null &&
        system.temperature_celsius !== undefined &&
        system.temperature_celsius >= 80
    ) {
        alerts.push({
            level: "warning",
            text: `Temperatura alta: ${system.temperature_celsius} °C.`
        });
    }

    if ((process.cpu_percent ?? 0) >= 40) {
        alerts.push({
            level: "warning",
            text: `CPU do Cosmo alta: ${process.cpu_percent}%.`
        });
    }

    if (
        vision.enabled &&
        vision.camera_active &&
        vision.image_quality === "dark"
    ) {
        alerts.push({
            level: "warning",
            text: "Imagem da câmera escura demais."
        });
    }

    if (
        vision.enabled &&
        vision.camera_active &&
        vision.image_quality === "low_light"
    ) {
        alerts.push({
            level: "warning",
            text: "Pouca luz na imagem da câmera."
        });
    }

    if (vision.last_error) {
        alerts.push({
            level: "warning",
            text: `Erro na visão: ${vision.last_error}`
        });
    }

    const card = document.getElementById("alerts-card");
    const container = document.getElementById("alerts-list");
    const count = document.getElementById("alerts-count");

    if (!card || !container || !count) {
        return;
    }

    count.textContent = alerts.length;
    count.classList.toggle("has-alerts", alerts.length > 0);

    if (!alerts.length) {
        container.innerHTML = `
            <div class="alert-item alert-ok">
                Nenhum alerta.
            </div>
        `;

        return;
    }

    container.innerHTML = alerts.map(
        alert => `
            <div class="alert-item alert-${alert.level}">
                ${escapeHtml(alert.text)}
            </div>
        `
    ).join("");
}