// Din GitHub Pages-adress (där docs/index.html publiceras)
const ALLOWED_ORIGIN = "https://shsalesconsulting.github.io";

// Rate limiting: max failed PIN attempts per IP
const MAX_FAILURES = 5;
const LOCKOUT_SECONDS = 900; // 15 min

function corsHeaders(origin) {
  return {
    "Access-Control-Allow-Origin": origin === ALLOWED_ORIGIN ? ALLOWED_ORIGIN : "",
    "Access-Control-Allow-Methods": "GET, PUT, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, X-Pin",
  };
}

function json(data, status = 200, origin = "") {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json", ...corsHeaders(origin) },
  });
}

async function readJson(request) {
  try {
    return await request.json();
  } catch {
    return null;
  }
}

async function checkRateLimit(ip, kv) {
  const key = `fail:${ip}`;
  const val = await kv.get(key);
  return val ? parseInt(val, 10) >= MAX_FAILURES : false;
}

async function recordFailure(ip, kv) {
  const key = `fail:${ip}`;
  const val = await kv.get(key);
  const failures = val ? parseInt(val, 10) : 0;
  await kv.put(key, String(failures + 1), { expirationTtl: LOCKOUT_SECONDS });
}

async function clearFailures(ip, kv) {
  await kv.delete(`fail:${ip}`);
}

// --- Schemalagd triggning av bokningen ---
// GitHub Actions egna cron-körningar kommer ofta timmar sent. Workern kör därför
// varje minut, läser när nästa pass öppnar för bokning (KV-nyckeln "windows",
// skrivs av `friskis booking-windows`) och startar book.yml via workflow_dispatch
// precis när fönstret öppnar, plus ett omförsök några minuter senare.
const GITHUB_REPO = "SHSalesConsulting/boka2";
const GITHUB_WORKFLOW = "book.yml";
const GITHUB_REF = "main";
const TRIGGER_OFFSETS_MIN = [0, 4]; // vid öppning + omförsök
const MAX_LATE_MIN = 20; // trigga inte om cron-körningen är mer än så här sen
const MINUTE = 60 * 1000;

async function dispatchWorkflow(env) {
  const resp = await fetch(
    `https://api.github.com/repos/${GITHUB_REPO}/actions/workflows/${GITHUB_WORKFLOW}/dispatches`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${env.GITHUB_PAT}`,
        Accept: "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "friskis-schedule-worker",
      },
      body: JSON.stringify({ ref: GITHUB_REF }),
    },
  );
  if (resp.status !== 204) {
    throw new Error(`GitHub svarade ${resp.status}: ${await resp.text()}`);
  }
}

// Returnerar de triggers (fönster + offset) som ska köras vid tidpunkten `now`.
function dueTriggers(windows, now) {
  const due = [];
  for (const iso of new Set(windows)) {
    const opens = Date.parse(iso);
    if (Number.isNaN(opens)) continue;
    TRIGGER_OFFSETS_MIN.forEach((offset, i) => {
      const at = opens + offset * MINUTE;
      if (now >= at && now < at + MAX_LATE_MIN * MINUTE) {
        due.push(`triggered:${iso}:${i}`);
      }
    });
  }
  return due;
}

async function runScheduled(scheduledTime, env) {
  const raw = await env.DATA.get("windows");
  if (!raw) return;
  const { windows = [] } = JSON.parse(raw);

  const pending = [];
  for (const key of dueTriggers(windows, scheduledTime)) {
    if (!(await env.DATA.get(key))) pending.push(key);
  }
  if (pending.length === 0) return;

  if (!env.GITHUB_PAT) {
    console.error("GITHUB_PAT saknas — kan inte starta bokningen");
    return;
  }

  // En körning bokar alla öppna pass, så flera samtidiga fönster ger bara en dispatch
  try {
    await dispatchWorkflow(env);
  } catch (e) {
    // Markeras inte som klar — nästa minut försöker workern igen
    console.error(`Kunde inte starta ${GITHUB_WORKFLOW}: ${e.message}`);
    return;
  }
  console.log(`Startade ${GITHUB_WORKFLOW} för ${pending.join(", ")}`);
  await Promise.all(
    pending.map((key) => env.DATA.put(key, "1", { expirationTtl: 2 * 24 * 3600 })),
  );
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(runScheduled(event.scheduledTime, env));
  },

  async fetch(request, env) {
    const origin = request.headers.get("Origin") || "";

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: corsHeaders(origin) });
    }

    const url = new URL(request.url);
    const path = url.pathname;
    const ip = request.headers.get("CF-Connecting-IP") || "unknown";

    // Rate limit check
    const blocked = await checkRateLimit(ip, env.RATE_LIMIT);
    if (blocked) {
      return json({ error: "För många misslyckade försök. Vänta 15 minuter." }, 429, origin);
    }

    // PIN auth
    const pin = request.headers.get("X-Pin") || "";
    if (!pin || pin !== env.PIN) {
      await recordFailure(ip, env.RATE_LIMIT);
      return json({ error: "Fel PIN-kod" }, 401, origin);
    }
    await clearFailures(ip, env.RATE_LIMIT);

    // GET /activities
    if (path === "/activities" && request.method === "GET") {
      const raw = await env.DATA.get("activities");
      const activities = raw ? JSON.parse(raw) : [];
      return json({ activities }, 200, origin);
    }

    // PUT /activities
    if (path === "/activities" && request.method === "PUT") {
      const body = await readJson(request);
      if (!body || !Array.isArray(body.activities)) {
        return json({ error: "Ogiltigt format" }, 400, origin);
      }
      await env.DATA.put("activities", JSON.stringify(body.activities));
      return json({ ok: true }, 200, origin);
    }

    // GET /windows — kommande öppningstider (ISO, UTC)
    if (path === "/windows" && request.method === "GET") {
      const raw = await env.DATA.get("windows");
      return json(raw ? JSON.parse(raw) : { windows: [] }, 200, origin);
    }

    // PUT /windows
    if (path === "/windows" && request.method === "PUT") {
      const body = await readJson(request);
      if (
        !body ||
        !Array.isArray(body.windows) ||
        !body.windows.every((w) => typeof w === "string" && !Number.isNaN(Date.parse(w)))
      ) {
        return json({ error: "Ogiltigt format" }, 400, origin);
      }
      await env.DATA.put(
        "windows",
        JSON.stringify({ windows: body.windows, updated: new Date().toISOString() }),
      );
      return json({ ok: true }, 200, origin);
    }

    // GET /bookings
    if (path === "/bookings" && request.method === "GET") {
      const raw = await env.DATA.get("bookings");
      const bookings = raw ? JSON.parse(raw) : [];
      return json({ bookings }, 200, origin);
    }

    // PUT /bookings
    if (path === "/bookings" && request.method === "PUT") {
      const body = await readJson(request);
      if (!body || !Array.isArray(body.bookings)) {
        return json({ error: "Ogiltigt format" }, 400, origin);
      }
      await env.DATA.put("bookings", JSON.stringify(body.bookings));
      return json({ ok: true }, 200, origin);
    }

    // GET /schedule
    if (path === "/schedule" && request.method === "GET") {
      const raw = await env.DATA.get("schedule");
      const schedule = raw ? JSON.parse(raw) : [];
      return json({ schedule }, 200, origin);
    }

    // PUT /schedule
    if (path === "/schedule" && request.method === "PUT") {
      const body = await readJson(request);
      if (!body || !Array.isArray(body.schedule)) {
        return json({ error: "Ogiltigt format" }, 400, origin);
      }
      await env.DATA.put("schedule", JSON.stringify(body.schedule));
      return json({ ok: true }, 200, origin);
    }

    return json({ error: "Not found" }, 404, origin);
  },
};
