const state = {
  payload: null,
  stravaStatusEl: null,
  configRequestVersion: 0,
  envRequestVersion: 0,
};

const elements = {
  statusBox: document.getElementById("statusBox"),
  providersGrid: document.getElementById("providersGrid"),
  envSnippet: document.getElementById("envSnippet"),
  btnOpenEditor: document.getElementById("btnOpenEditor"),
  btnReload: document.getElementById("btnReload"),
  btnSave: document.getElementById("btnSave"),
  btnRefreshEnv: document.getElementById("btnRefreshEnv"),
  btnCopyEnv: document.getElementById("btnCopyEnv"),
};

function setStatus(text, tone = "neutral") {
  if (!elements.statusBox) return;
  elements.statusBox.textContent = String(text || "").trim() || "Ready";
  elements.statusBox.classList.remove("ok", "error");
  if (tone === "ok") elements.statusBox.classList.add("ok");
  if (tone === "error") elements.statusBox.classList.add("error");
}

async function requestJSON(url, options = {}) {
  let response;
  try {
    response = await fetch(url, {
      headers: {
        "Content-Type": "application/json",
        ...(options.headers || {}),
      },
      ...options,
    });
  } catch (error) {
    return { ok: false, status: 0, payload: { error: String(error) } };
  }

  const payload = await response.json().catch(() => ({}));
  return { ok: response.ok, status: response.status, payload };
}

function currentConfigRequestVersion() {
  return ++state.configRequestVersion;
}

function currentEnvRequestVersion() {
  return ++state.envRequestVersion;
}

function titleCase(text) {
  return String(text || "")
    .split("_")
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1).toLowerCase())
    .join(" ");
}

function providerTitle(providerId) {
  const labels = {
    general: "General",
    strava: "Strava",
    garmin: "Garmin",
    intervals: "Intervals.icu",
    weather: "WeatherAPI",
    smashrun: "Smashrun",
    crono: "Crono API",
  };
  return labels[String(providerId || "")] || titleCase(providerId);
}

function keyLabel(key) {
  const labels = {
    INTERVALS_USER_ID: "Intervals Athlete ID",
    STRAVA_CLIENT_ID: "Strava Client ID",
    STRAVA_CLIENT_SECRET: "Strava Client Secret",
    STRAVA_REFRESH_TOKEN: "Strava Refresh Token",
    STRAVA_ACCESS_TOKEN: "Strava Access Token",
    GARMIN_EMAIL: "Garmin Email",
    GARMIN_PASSWORD: "Garmin Password",
    WEATHER_API_KEY: "Weather API Key",
    SMASHRUN_ACCESS_TOKEN: "Smashrun Access Token",
    CRONO_API_BASE_URL: "Crono API Base URL",
    CRONO_API_KEY: "Crono API Key",
    TIMEZONE: "Timezone",
  };
  if (labels[key]) return labels[key];
  return titleCase(key);
}

function isSecretKey(key) {
  const secretKeys = Array.isArray(state.payload?.secret_keys) ? state.payload.secret_keys : [];
  return secretKeys.includes(key);
}

function currentFieldValue(key) {
  const values = state.payload?.values || {};
  return values[key];
}

function maskedFieldValue(key) {
  const values = state.payload?.masked_values || {};
  return values[key];
}

function secretFieldPresent(key) {
  const present = state.payload?.secret_presence || {};
  return Boolean(present[key]);
}


const setupMessages = {
  off: "Off", missing: "Enter the required fields", authorize: "Sign in to continue",
  configured: "Saved • check connection", checking: "Signing in…", changed: "Check connection",
  verified: "Connection verified", reauthorize: "Sign in again or check credentials",
  mfa: "Enter the code sent by Garmin", unavailable: "Could not reach service. Try later.",
  rate_limited: "Service cooldown. Wait before retrying."
};
const setupHints = {
  strava: "Register your app with callback domain " + location.hostname + ". Enter its client ID and secret, then connect.",
  garmin: "Enable Garmin and enter your Garmin Connect sign-in. You may be asked for a code.",
  weather: "Use the key from your WeatherAPI account. The check uses London as a public test location.",
  intervals: "Use your athlete ID and API key from Intervals.icu settings.",
  smashrun: "Use an access token from your Smashrun account.",
  crono: "Use your trusted Crono API server address and its key. The server must be reachable from Docker."
};

let pollSetup;
function selectedSources() {
  const requested = new URLSearchParams(location.search).get("sources");
  const ids = Object.keys(setupHints);
  let saved = "";
  try {
    if (requested !== null) sessionStorage.setItem("chronicle.sources", requested);
    saved = sessionStorage.getItem("chronicle.sources") || "";
  } catch (_) { /* Storage can be disabled. */ }
  return (requested ?? saved).split(",").filter(id => ids.includes(id));
}

function sourceActions(provider, card) {
  const hint = document.createElement("p");
  hint.className = "muted";
  hint.textContent = setupHints[provider];
  card.appendChild(hint);
  if (provider === "strava" && !state.payload.strava?.connected) return;
  const actions = document.createElement("div");
  actions.className = "inline-actions";
  const status = document.createElement("span");
  status.id = "check-" + provider;
  status.setAttribute("role", "status");
  const check = document.createElement("button");
  check.type = "button";
  if (provider === "garmin") check.className = "primary";
  check.id = "test-" + provider;
  check.textContent = provider === "garmin" ? "Save and sign in" : "Save and check";
  check.addEventListener("click", async () => {
    check.disabled = true;
    const enable = card.querySelector("input[type=checkbox]");
    if (enable) enable.checked = true;
    if (!await saveConfig()) {
      check.disabled = false;
      return;
    }
    const next = document.getElementById("test-" + provider);
    if (next) next.disabled = true;
    setStatus("Checking " + providerTitle(provider) + "…");
    const response = await requestJSON("/setup/api/verify/" + provider, { method: "POST", body: "{}" });
    const message = setupMessages[response.payload?.state] || "Check the connection and try again.";
    setStatus(message, response.ok ? "ok" : "error");
    await refreshChecks();
  });
  actions.append(check, status);
  card.appendChild(actions);
  if (provider !== "garmin") return;
  const form = document.createElement("form");
  form.hidden = true;
  form.id = "garminMfa";
  form.className = "field";
  const code = document.createElement("input");
  code.type = "password";
  code.inputMode = "numeric";
  code.autocomplete = "one-time-code";
  code.setAttribute("aria-label", "Garmin verification code");
  code.maxLength = 10;
  code.required = true;
  const send = document.createElement("button");
  send.textContent = "Verify code";
  form.append(code, send);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    const body = JSON.stringify({ code: code.value.trim() });
    code.value = "";
    const result = await requestJSON("/setup/api/garmin/mfa", { method:"POST", body });
    if (!result.ok) setStatus(result.payload?.error || "Verification failed.", "error");
    await refreshChecks();
  });
  card.appendChild(form);
}

async function refreshChecks() {
  clearTimeout(pollSetup);
  if (!state.payload?.managed) return;
  const res = await requestJSON("/setup/api/status");
  if (!res.ok) {
    setStatus("Could not check sources. Use Reload to resume.", "error");
    return;
  }
  const { sources, restart_required, coach, descriptions } = res.payload;
  const active = ["checking","mfa"].includes(sources.garmin);
  for (const [provider, value] of Object.entries(sources)) {
    const check = document.getElementById("check-" + provider);
    if (check) {
      check.textContent = setupMessages[value] || "Check connection";
      check.dataset.result = value;
    }
    const button = document.getElementById("test-" + provider);
    if (button) button.disabled = value === "rate_limited" || (provider === "garmin" && active);
  }
  const form = document.getElementById("garminMfa");
  if (form) form.hidden = sources.garmin !== "mfa";
  document.getElementById("sourceGuide").hidden = false;
  const message = {
    empty: "Ready for your first activity",
    indexed: "Activities available for analysis",
    starting: "Starting the activity index",
    stale: "Activity scan overdue", deferred: "Import paused", review: "Imports need review"
  };
  const hasStrava = document.getElementById("field-STRAVA_CLIENT_ID")?.closest(".card")?.hidden === false;
  document.getElementById("sourceProgress").textContent =
    (message[coach] || "Check Coach status") +
    (hasStrava ? descriptions ? " · Strava updates enabled" : " · Strava read-only" : "");
  if (active || state.garminBusy) {
    state.garminBusy = active;
    setStatus(setupMessages[sources.garmin] || "Check Garmin", active ? "neutral" : sources.garmin === "verified" ? "ok" : "error");
  }
  document.getElementById("sourceNext").textContent =
    active ? setupMessages[sources.garmin] : restart_required ?
    "Finish your connections, then tell Codex to resume Chronicle so it can apply the settings." :
    "Only connect sources you want. Blank secret fields keep saved values.";
  if (active) pollSetup = setTimeout(refreshChecks, 1800);
}

function renderProviders() {
  if (!elements.providersGrid) return;
  elements.providersGrid.innerHTML = "";
  state.stravaStatusEl = null;

  const providerFields = state.payload?.provider_fields || {};
  const providerLinks = state.payload?.provider_links || {};
  const providerIds = Object.keys(providerFields).sort((a, b) => {
    if (a === "general") return -1;
    if (b === "general") return 1;
    return a.localeCompare(b);
  });

  document.body.classList.toggle("managed-sources", Boolean(state.payload?.managed));
  const selected = state.payload?.managed ? selectedSources() : [];
  const showAll = document.getElementById("showAll");
  showAll.hidden = !selected.length;
  showAll.onclick = () => {
    try { sessionStorage.removeItem("chronicle.sources"); } catch (_) {}
    history.replaceState({}, "", location.pathname);
    for (const card of elements.providersGrid.children) card.hidden = false;
    showAll.hidden = true;
  };
  for (const providerId of providerIds) {
    const fields = Array.isArray(providerFields[providerId]) ? providerFields[providerId] : [];
    const card = document.createElement("section");
    card.className = providerId === "general" ? "card general" : "card";
    card.hidden = Boolean(selected.length && providerId !== "general" && !selected.includes(providerId));

    const head = document.createElement("div");
    head.className = "provider-head";

    const title = document.createElement("h3");
    title.className = "provider-title";
    title.textContent = providerTitle(providerId);
    head.appendChild(title);

    const link = String(providerLinks[providerId] || "").trim();
    if (link) {
      const anchor = document.createElement("a");
      anchor.className = "provider-link";
      anchor.href = link;
      anchor.target = "_blank";
      anchor.rel = "noopener noreferrer";
      anchor.textContent = ({general:"Time zone list",strava:"Register app",intervals:"Account settings",garmin:"Garmin Connect",weather:"API keys"})[providerId] || "Docs";
      head.appendChild(anchor);
    }

    card.appendChild(head);

    for (const key of fields) {
      if (state.payload?.managed && ["STRAVA_ACCESS_TOKEN","STRAVA_REFRESH_TOKEN"].includes(key)) continue;
      const field = document.createElement("div");
      field.className = "field";

      const label = document.createElement("label");
      label.setAttribute("for", `field-${key}`);
      label.textContent = keyLabel(key);

      const current = currentFieldValue(key);
      const secret = isSecretKey(key);
      const boolField = key.startsWith("ENABLE_");
      if (!boolField || !state.payload?.managed) field.appendChild(label);

      if (boolField) {
        const wrap = document.createElement("label");
        wrap.className = "toggle";
        const input = document.createElement("input");
        input.type = "checkbox";
        input.id = `field-${key}`;
        input.dataset.setupKey = key;
        input.dataset.fieldType = "bool";
        input.checked = Boolean(current);
        wrap.appendChild(input);
        wrap.append(state.payload?.managed ? ` Enable ${providerTitle(providerId)}` : ` Enabled (${key})`);
        field.appendChild(wrap);
      } else {
        const input = document.createElement("input");
        input.type = secret ? "password" : "text";
        input.id = `field-${key}`;
        input.dataset.setupKey = key;
        input.dataset.fieldType = secret ? "secret" : "text";
        input.autocomplete = "off";

        if (secret) {
          input.value = "";
          const present = secretFieldPresent(key);
          input.placeholder = present ? "(saved) enter new value to replace" : "not set";
          const masked = String(maskedFieldValue(key) || "").trim();
          if (present && masked) {
            const note = document.createElement("div");
            note.className = "mask-note";
            note.textContent = `Current: ${masked}`;
            field.appendChild(note);
          }
        } else {
          input.value = typeof current === "string" ? current : "";
        }

        field.appendChild(input);
      }

      card.appendChild(field);
    }

    if (state.payload?.managed && providerId !== "general") sourceActions(providerId, card);
    if (providerId === "strava") {
      const actions = document.createElement("div");
      actions.className = "inline-actions strava-actions-inline";

      const connectButton = document.createElement("button");
      connectButton.type = "button";
      connectButton.className = "primary";
      connectButton.textContent = "Connect Strava OAuth";
      connectButton.addEventListener("click", startStravaOAuth);
      actions.appendChild(connectButton);

      const disconnectButton = document.createElement("button");
      disconnectButton.type = "button";
      disconnectButton.className = "warn";
      disconnectButton.textContent = "Disconnect Strava Tokens";
      disconnectButton.addEventListener("click", disconnectStrava);
      if (state.payload?.strava?.connected) actions.appendChild(disconnectButton);

      const statusText = document.createElement("span");
      statusText.className = "muted";
      actions.appendChild(statusText);
      state.stravaStatusEl = statusText;

      card.appendChild(actions);
    }

    elements.providersGrid.appendChild(card);
  }
}

function renderStravaStatus() {
  if (!state.stravaStatusEl) return;
  const strava = state.payload?.strava || {};
  const clientConfigured = Boolean(strava.client_configured);
  const connected = Boolean(strava.connected);

  if (connected) {
    state.stravaStatusEl.textContent = "Strava OAuth: connected";
  } else if (clientConfigured) {
    state.stravaStatusEl.textContent = "Strava OAuth: ready to connect";
  } else {
    state.stravaStatusEl.textContent = state.payload?.managed ? "" : "Strava OAuth: add client ID + secret first";
  }
}

function collectSaveValues() {
  const updates = {};
  const nodes = elements.providersGrid
    ? elements.providersGrid.querySelectorAll("[data-setup-key]")
    : [];

  for (const node of nodes) {
    const key = String(node.dataset.setupKey || "").trim();
    const fieldType = String(node.dataset.fieldType || "text");
    if (!key) continue;

    if (fieldType === "bool") {
      updates[key] = Boolean(node.checked);
      continue;
    }
    if (fieldType === "secret") {
      const text = String(node.value || "").trim();
      if (!text) continue;
      updates[key] = text;
      continue;
    }
    updates[key] = String(node.value || "").trim();
  }

  return updates;
}

async function loadConfig(options = {}) {
  const requestVersion = currentConfigRequestVersion();
  const suppressSuccessStatus = Boolean(options.suppressSuccessStatus);
  if (!Boolean(options.suppressLoadingStatus)) {
    setStatus("Loading setup config...");
  }
  const res = await requestJSON("/setup/api/config");
  if (requestVersion !== state.configRequestVersion) {
    return { ok: false, stale: true };
  }
  if (!res.ok) {
    setStatus(res.payload?.error || "Failed to load setup config.", "error");
    return { ok: false };
  }
  state.payload = res.payload;
  renderProviders();
  renderStravaStatus();
  await refreshChecks();
  if (!suppressSuccessStatus) {
    setStatus("Settings loaded.", "ok");
  }
  return { ok: true, payload: res.payload };
}

async function saveConfig() {
  const requestVersion = currentConfigRequestVersion();
  const values = collectSaveValues();
  setStatus("Saving setup values...");
  const res = await requestJSON("/setup/api/config", {
    method: "PUT",
    body: JSON.stringify({ values }),
  });
  if (requestVersion !== state.configRequestVersion) {
    return;
  }
  if (!res.ok) {
    setStatus(res.payload?.error || "Save failed.", "error");
    return;
  }
  state.payload = res.payload;
  renderProviders();
  renderStravaStatus();
  const envResult = await refreshEnvSnippet({ suppressStatus: true });
  if (requestVersion !== state.configRequestVersion || envResult.stale) {
    return;
  }
  if (envResult.ok) {
    setStatus("Setup values saved.", "ok");
    await refreshChecks();
    return true;
  }
  setStatus("Setup values saved. Env snippet refresh failed; use Refresh.", "ok");
}

async function refreshEnvSnippet(options = {}) {
  if (state.payload?.managed) return { ok:true };
  const requestVersion = currentEnvRequestVersion();
  const res = await requestJSON("/setup/api/env");
  if (requestVersion !== state.envRequestVersion) {
    return { ok: false, stale: true };
  }
  if (!res.ok) {
    if (!Boolean(options.suppressStatus)) {
      setStatus(res.payload?.error || "Failed to build env snippet.", "error");
    }
    return { ok: false, error: String(res.payload?.error || "Failed to build env snippet.") };
  }
  if (elements.envSnippet) {
    elements.envSnippet.value = String(res.payload.env || "");
  }
  return { ok: true };
}

async function startStravaOAuth() {
  if (state.payload?.managed && !await saveConfig()) return;
  setStatus("Starting Strava OAuth...");
  const res = await requestJSON("/setup/api/strava/oauth/start", {
    method: "POST",
    body: JSON.stringify({
      redirect_uri: `${window.location.origin}/setup/strava/callback`,
    }),
  });
  if (!res.ok) {
    setStatus(res.payload?.error || "Failed to start Strava OAuth.", "error");
    return;
  }
  const authorizeUrl = String(res.payload.authorize_url || "").trim();
  if (!authorizeUrl) {
    setStatus("OAuth authorize URL is missing.", "error");
    return;
  }
  window.location.assign(authorizeUrl);
}

async function disconnectStrava() {
  const ok = window.confirm("Disconnect Strava tokens saved by setup wizard?");
  if (!ok) return;
  const requestVersion = currentConfigRequestVersion();
  setStatus("Disconnecting Strava tokens...");
  const res = await requestJSON("/setup/api/strava/disconnect", { method: "POST" });
  if (requestVersion !== state.configRequestVersion) {
    return;
  }
  if (!res.ok) {
    setStatus(res.payload?.error || "Failed to disconnect Strava tokens.", "error");
    return;
  }
  const configResult = await loadConfig({ suppressSuccessStatus: true, suppressLoadingStatus: true });
  if (requestVersion !== state.configRequestVersion || configResult.stale) {
    return;
  }
  const envResult = await refreshEnvSnippet({ suppressStatus: true });
  if (requestVersion !== state.configRequestVersion || envResult.stale) {
    return;
  }
  if (configResult.ok && envResult.ok) {
    setStatus("Strava tokens disconnected.", "ok");
    return;
  }
  if (configResult.ok) {
    setStatus("Strava tokens disconnected. Env snippet refresh failed; use Refresh.", "ok");
    return;
  }
  setStatus("Strava tokens disconnected, but setup reload failed. Use Reload.", "error");
}

async function copyEnvSnippet() {
  const text = String(elements.envSnippet?.value || "");
  if (!text.trim()) {
    setStatus("No env snippet to copy.", "error");
    return;
  }
  try {
    await navigator.clipboard.writeText(text);
    setStatus("Copied env snippet to clipboard.", "ok");
  } catch (_error) {
    setStatus("Clipboard copy failed. Copy manually from the text area.", "error");
  }
}

function applyQueryStatus() {
  const params = new URLSearchParams(window.location.search);
  const oauth = String(params.get("strava_oauth") || "").trim().toLowerCase();
  const reason = String(params.get("reason") || "").trim();
  if (!oauth) return;
  if (oauth === "connected") {
    setStatus("Strava OAuth connected successfully.", "ok");
  } else {
    const suffix = reason ? ` (${reason})` : "";
    setStatus(`Strava OAuth failed${suffix}.`, "error");
  }
  params.delete("strava_oauth");
  params.delete("reason");
  const next = params.toString();
  const cleanUrl = `${window.location.pathname}${next ? `?${next}` : ""}`;
  window.history.replaceState({}, "", cleanUrl);
}

function bindEvents() {
  elements.btnOpenEditor?.addEventListener("click", () => {
    window.location.assign("/editor");
  });
  elements.btnReload?.addEventListener("click", async () => {
    const configResult = await loadConfig({ suppressSuccessStatus: true });
    const envResult = await refreshEnvSnippet({ suppressStatus: true });
    if (configResult.ok && envResult.ok) {
      setStatus("Settings loaded.", "ok");
      return;
    }
    if (configResult.ok) {
      setStatus("Settings loaded. Env snippet refresh failed; use Refresh.", "ok");
    }
  });
  elements.btnSave?.addEventListener("click", saveConfig);
  elements.btnRefreshEnv?.addEventListener("click", refreshEnvSnippet);
  elements.btnCopyEnv?.addEventListener("click", copyEnvSnippet);
}

async function init() {
  bindEvents();
  await loadConfig();
  await refreshEnvSnippet();
  applyQueryStatus();
}

init();
