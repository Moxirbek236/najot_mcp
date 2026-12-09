const axios = require("axios");
const cron = require("node-cron");

const baseUrl = (
  process.env.MCP_PUBLIC_URL ||
  process.env.RENDER_EXTERNAL_URL ||
  ""
).trim().replace(/\/+$/, "");

const enabled = !["0", "false", "off", "no"].includes(
  String(process.env.KEEP_ALIVE_ENABLED || "true").toLowerCase()
);
const intervalMinutes = Math.max(
  1,
  Number.parseInt(process.env.KEEP_ALIVE_INTERVAL_MINUTES || "2", 10) || 2
);

if (!enabled) {
  console.log("[keep-alive] Disabled by KEEP_ALIVE_ENABLED.");
  process.exit(0);
}

if (!baseUrl) {
  console.warn("[keep-alive] No public URL. Set RENDER_EXTERNAL_URL or MCP_PUBLIC_URL; scheduler not started.");
  process.exit(0);
}

const healthUrl = `${baseUrl}/healthz`;
let lastState = null;

async function ping() {
  try {
    const response = await axios.get(healthUrl, {
      timeout: 15000,
      validateStatus: () => true,
      headers: { "User-Agent": "Najot-MCP-KeepAlive/1.0" }
    });

    const state = response.status >= 200 && response.status < 300
      ? "healthy"
      : `http-${response.status}`;

    if (state !== lastState) {
      console.log(`[keep-alive] ${healthUrl} -> HTTP ${response.status}`);
      lastState = state;
    }
  } catch (error) {
    const state = `error-${error.code || error.name}`;
    if (state !== lastState) {
      console.error(`[keep-alive] Request failed: ${error.message}`);
      lastState = state;
    }
  }
}

// First request shortly after startup, then every N minutes.
void ping();
cron.schedule(`*/${intervalMinutes} * * * *`, () => {
  void ping();
}, { timezone: "UTC" });

console.log(`[keep-alive] Scheduled every ${intervalMinutes} minute(s).`);
