// estama-r2 gateway Worker.
// Maps the URL path to an R2 key in the bucket bound as DB.
// Auth: "Authorization: Bearer <token>" where the token is either
//   (a) the GATEWAY_TOKEN Worker secret (VM runner), or
//   (b) a GitHub Actions OIDC JWT for this repo's main branch
//       (stateless GHA runner; no shared secret to provision).
// Fails closed: anything else is 401 before any R2 access.
//   PUT    /<key>   store the request body under <key>
//   GET    /<key>   return the object body (404 when missing)
//   HEAD   /<key>   200 with X-Object-Size + ETag headers (404 when missing)
//   DELETE /<key>   delete the object
//   POST   /__copy  JSON {"src": "<key>", "dst": "<key>"} server-side copy

const OIDC_ISSUER = "https://token.actions.githubusercontent.com";
const OIDC_AUDIENCE = "estama-r2-gateway";
const OIDC_REPOSITORY = "yamahei21python/estama-tracker";
const OIDC_REF = "refs/heads/main";
const JWKS_URL = OIDC_ISSUER + "/.well-known/jwks";
const JWKS_TTL_MS = 60 * 60 * 1000;

// Module-scope JWKS cache: key id -> imported CryptoKey. Workers reuse
// isolates, so this avoids a JWKS fetch per request; the TTL bounds
// how long a rotated-out GitHub key stays trusted.
let jwksCache = { fetchedAt: 0, keys: new Map() };

function b64urlToBytes(s) {
  const b64 = s.replace(/-/g, "+").replace(/_/g, "/")
    + "=".repeat((4 - (s.length % 4)) % 4);
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return bytes;
}

function b64urlToJson(s) {
  return JSON.parse(new TextDecoder().decode(b64urlToBytes(s)));
}

async function oidcKey(kid) {
  const now = Date.now();
  if (now - jwksCache.fetchedAt > JWKS_TTL_MS || !jwksCache.keys.has(kid)) {
    const res = await fetch(JWKS_URL);
    if (!res.ok) throw new Error("jwks fetch failed");
    const { keys } = await res.json();
    const imported = new Map();
    for (const jwk of keys || []) {
      if (jwk.kty !== "RSA" || !jwk.kid) continue;
      imported.set(jwk.kid, await crypto.subtle.importKey(
        "jwk", jwk,
        { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
        false, ["verify"]));
    }
    jwksCache = { fetchedAt: now, keys: imported };
  }
  return jwksCache.keys.get(kid) || null;
}

// Verify a GitHub Actions OIDC JWT. Claims pin the token to this
// repo's main branch and our audience, so a workflow in any other
// repo (or a fork PR ref) cannot write the bucket.
async function verifyOidc(token) {
  const parts = token.split(".");
  if (parts.length !== 3) return false;
  let header, claims;
  try {
    header = b64urlToJson(parts[0]);
    claims = b64urlToJson(parts[1]);
  } catch {
    return false;
  }
  if (header.alg !== "RS256" || !header.kid) return false;
  if (claims.iss !== OIDC_ISSUER) return false;
  const aud = Array.isArray(claims.aud) ? claims.aud : [claims.aud];
  if (!aud.includes(OIDC_AUDIENCE)) return false;
  if (typeof claims.exp !== "number"
      || claims.exp * 1000 <= Date.now()) return false;
  if (claims.repository !== OIDC_REPOSITORY) return false;
  if (claims.ref !== OIDC_REF) return false;
  let key;
  try {
    key = await oidcKey(header.kid);
  } catch {
    return false;
  }
  if (!key) return false;
  try {
    return await crypto.subtle.verify(
      "RSASSA-PKCS1-v1_5", key,
      b64urlToBytes(parts[2]),
      new TextEncoder().encode(parts[0] + "." + parts[1]));
  } catch {
    return false;
  }
}

// Cron Triggers (UTC): checkpoint hourly at :10 JST, ranking daily
// 06:20 JST. GitHub's own schedule dropped/delayed runs by up to an
// hour (2026-12-26), so the Worker dispatches the workflow instead;
// the GitHub schedule stays as fallback and the workflow concurrency
// group plus heartbeat guard absorb double runs. Auth is a
// fine-grained PAT (this repo only, Actions: write) in the
// GH_DISPATCH_TOKEN Worker secret.
const CRON_JOBS = {
  "10 * * * *": "checkpoint",
  "20 21 * * *": "ranking",
};

async function dispatchWorkflow(env, job) {
  if (!env.GH_DISPATCH_TOKEN) {
    console.log(`cron dispatch skipped (${job}): GH_DISPATCH_TOKEN unset`);
    return;
  }
  const resp = await fetch(
    "https://api.github.com/repos/yamahei21python/estama-tracker"
      + "/actions/workflows/collect.yml/dispatches",
    {
      method: "POST",
      headers: {
        "Authorization": `Bearer ${env.GH_DISPATCH_TOKEN}`,
        "Accept": "application/vnd.github+json",
        "User-Agent": "estama-r2-gateway",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        ref: "main",
        inputs: { job, mode: "primary" },
      }),
    });
  console.log(`cron dispatch ${job}: HTTP ${resp.status}`);
  if (!resp.ok) {
    throw new Error(`workflow_dispatch ${job} failed: HTTP ${resp.status}`);
  }
}

export default {
  async scheduled(event, env, ctx) {
    const job = CRON_JOBS[event.cron];
    if (!job) {
      console.log(`cron ignored: ${event.cron}`);
      return;
    }
    ctx.waitUntil(dispatchWorkflow(env, job));
  },

  async fetch(request, env) {
    const auth = request.headers.get("Authorization") || "";
    const bearer = auth.startsWith("Bearer ") ? auth.slice(7) : "";
    const authorized = bearer !== ""
      && ((env.GATEWAY_TOKEN && bearer === env.GATEWAY_TOKEN)
          || await verifyOidc(bearer));
    if (!authorized) {
      return new Response("unauthorized", { status: 401 });
    }

    const url = new URL(request.url);

    if (request.method === "POST" && url.pathname === "/__copy") {
      let payload;
      try {
        payload = await request.json();
      } catch {
        return new Response("bad json", { status: 400 });
      }
      const { src, dst } = payload || {};
      if (!src || !dst) {
        return new Response("src and dst are required", { status: 400 });
      }
      const obj = await env.DB.get(src);
      if (!obj) {
        return new Response("src not found", { status: 404 });
      }
      await env.DB.put(dst, obj.body);
      return new Response("ok", { status: 200 });
    }

    const key = decodeURIComponent(url.pathname.replace(/^\//, ""));
    if (!key) {
      return new Response("no key", { status: 400 });
    }

    switch (request.method) {
      case "PUT":
        await env.DB.put(key, request.body);
        return new Response("ok", { status: 200 });
      case "GET": {
        const obj = await env.DB.get(key);
        if (!obj) {
          return new Response("not found", { status: 404 });
        }
        return new Response(obj.body, { status: 200 });
      }
      case "HEAD": {
        const obj = await env.DB.head(key);
        if (!obj) {
          return new Response("not found", { status: 404 });
        }
        // The Workers runtime ignores a user-set Content-Length, so the
        // size travels in a custom header. ETag is R2's httpEtag (the
        // object MD5 for non-multipart uploads) for content checks.
        return new Response(null, {
          status: 200,
          headers: {
            "X-Object-Size": String(obj.size),
            "ETag": obj.httpEtag,
          },
        });
      }
      case "DELETE":
        await env.DB.delete(key);
        return new Response(null, { status: 204 });
      default:
        return new Response("method not allowed", { status: 405 });
    }
  },
};
