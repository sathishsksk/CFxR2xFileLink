/**
 * File-To-Link Bot — Cloudflare Worker
 * =====================================
 * Public routes (no auth needed):
 *   GET  /                    → Home page
 *   GET  /file/{token}        → Beautiful download page
 *   GET  /dl/{token}          → Direct download (streams from R2)
 *
 * API routes (requires X-API-Secret header):
 *   POST   /api/save          → Save file metadata to D1
 *   GET    /api/get/{token}   → Get file metadata from D1
 *   GET    /api/list          → List all files from D1
 *   DELETE /api/delete/{token}→ Delete metadata from D1
 *   DELETE /api/clear         → Delete ALL metadata from D1
 */

export default {
  async fetch(request, env) {
    const url    = new URL(request.url);
    const path   = url.pathname;
    const method = request.method;

    // ── Route: Home ──────────────────────────────────────────────────────────
    if (path === "/" && method === "GET") {
      return homePage();
    }

    // ── Route: Download page ─────────────────────────────────────────────────
    if (path.startsWith("/file/") && method === "GET") {
      const token = path.replace("/file/", "").trim();
      return downloadPage(token, env);
    }

    // ── Route: Direct download / stream ─────────────────────────────────────
    if (path.startsWith("/dl/") && method === "GET") {
      const token = path.replace("/dl/", "").trim();
      return streamFile(token, request, env);
    }

    // ── API Routes (protected by X-API-Secret) ───────────────────────────────
    if (path.startsWith("/api/")) {
      const secret = request.headers.get("X-API-Secret") || "";
      if (secret !== env.API_SECRET) {
        return resp({ error: "Unauthorized" }, 401);
      }

      // POST /api/save
      if (path === "/api/save" && method === "POST") {
        return apiSave(request, env);
      }

      // GET /api/get/{token}
      if (path.startsWith("/api/get/") && method === "GET") {
        const token = path.replace("/api/get/", "").trim();
        return apiGet(token, env);
      }

      // GET /api/list
      if (path === "/api/list" && method === "GET") {
        return apiList(env);
      }

      // DELETE /api/delete/{token}
      if (path.startsWith("/api/delete/") && method === "DELETE") {
        const token = path.replace("/api/delete/", "").trim();
        return apiDelete(token, env);
      }

      // DELETE /api/clear
      if (path === "/api/clear" && method === "DELETE") {
        return apiClear(env);
      }

      return resp({ error: "Not found" }, 404);
    }

    return resp({ error: "Not found" }, 404);
  },
};

// ══════════════════════════════════════════════════════════════════════════════
// STREAM FILE FROM R2
// ══════════════════════════════════════════════════════════════════════════════

async function streamFile(token, request, env) {
  // Look up metadata in D1
  const meta = await dbGet(token, env);
  if (!meta) {
    return new Response("File not found or has been deleted.", { status: 404 });
  }

  const rangeHeader = request.headers.get("Range");

  // Fetch object from R2
  let r2Object;
  try {
    if (rangeHeader) {
      r2Object = await env.R2.get(meta.r2_key, { range: rangeHeader });
    } else {
      r2Object = await env.R2.get(meta.r2_key);
    }
  } catch (e) {
    return new Response("Failed to fetch file from R2.", { status: 500 });
  }

  if (!r2Object) {
    return new Response("File not found in storage.", { status: 404 });
  }

  const headers = new Headers({
    "Content-Type"               : meta.mime_type || "application/octet-stream",
    "Content-Disposition"        : `attachment; filename="${encodeURIComponent(meta.file_name)}"`,
    "Accept-Ranges"              : "bytes",
    "Access-Control-Allow-Origin": "*",
    "Cache-Control"              : "public, max-age=3600",
  });

  // Set Content-Length and Content-Range for Range requests
  if (meta.file_size) {
    if (rangeHeader && r2Object.range) {
      const { offset = 0, length } = r2Object.range;
      const end   = length ? offset + length - 1 : meta.file_size - 1;
      headers.set("Content-Range",  `bytes ${offset}-${end}/${meta.file_size}`);
      headers.set("Content-Length", String(length || meta.file_size));
    } else {
      headers.set("Content-Length", String(meta.file_size));
    }
  }

  const status = rangeHeader ? 206 : 200;
  return new Response(r2Object.body, { status, headers });
}

// ══════════════════════════════════════════════════════════════════════════════
// PAGES
// ══════════════════════════════════════════════════════════════════════════════

async function downloadPage(token, env) {
  const meta = await dbGet(token, env);

  if (!meta) {
    return new Response(notFoundHtml(), {
      status: 404,
      headers: { "Content-Type": "text/html;charset=UTF-8" },
    });
  }

  const dlUrl  = `/dl/${token}`;
  const size   = formatSize(meta.file_size);
  const date   = meta.uploaded_at
    ? new Date(meta.uploaded_at).toLocaleDateString("en-US", {
        year: "numeric", month: "short", day: "numeric",
      })
    : "Unknown";

  const html = `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>${escHtml(meta.file_name)} — File To Link Bot</title>
  <style>
    *{box-sizing:border-box;margin:0;padding:0}
    body{background:#0f0f0f;color:#eee;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
    min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}
    .card{background:#1a1a1a;border:1px solid #2a2a2a;border-radius:16px;
    padding:40px;max-width:480px;width:100%;text-align:center}
    .icon{font-size:3rem;margin-bottom:16px}
    .filename{font-size:1.1rem;font-weight:600;color:#fff;word-break:break-all;margin-bottom:24px}
    .meta{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:28px}
    .meta-item{background:#111;border-radius:10px;padding:12px}
    .meta-label{font-size:.7rem;color:#666;text-transform:uppercase;letter-spacing:.05em;margin-bottom:4px}
    .meta-value{font-size:.9rem;color:#ccc;font-weight:500}
    .btn{display:block;background:#f6821f;color:#fff;text-decoration:none;
    padding:14px 28px;border-radius:10px;font-weight:600;font-size:1rem;
    transition:opacity .2s;margin-bottom:12px}
    .btn:hover{opacity:.85}
    .btn-sec{background:#1e3a5f;font-size:.85rem;padding:10px 20px}
    .footer{margin-top:24px;font-size:.75rem;color:#444}
    .badge{display:inline-block;background:#0f3d0f;color:#22c55e;border-radius:999px;
    padding:3px 10px;font-size:.7rem;margin-bottom:16px}
  </style>
</head>
<body>
  <div class="card">
    <div class="icon">📁</div>
    <div class="badge">✅ Stored on Cloudflare R2</div>
    <div class="filename">${escHtml(meta.file_name)}</div>
    <div class="meta">
      <div class="meta-item">
        <div class="meta-label">Size</div>
        <div class="meta-value">${size}</div>
      </div>
      <div class="meta-item">
        <div class="meta-label">Type</div>
        <div class="meta-value">${escHtml((meta.mime_type || "").split("/")[1] || "file")}</div>
      </div>
      <div class="meta-item">
        <div class="meta-label">Uploaded</div>
        <div class="meta-value">${date}</div>
      </div>
      <div class="meta-item">
        <div class="meta-label">CDN</div>
        <div class="meta-value">Cloudflare</div>
      </div>
    </div>
    <a class="btn" href="${dlUrl}" download="${escHtml(meta.file_name)}">⬇️ Download File</a>
    <div class="footer">Powered by Cloudflare R2 + Pyrogram MTProto</div>
  </div>
</body>
</html>`;

  return new Response(html, {
    headers: { "Content-Type": "text/html;charset=UTF-8" },
  });
}

function homePage() {
  const html = `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>File To Link Bot</title>
  <style>
    *{box-sizing:border-box;margin:0;padding:0}
    body{background:#0f0f0f;color:#eee;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
    min-height:100vh;display:flex;align-items:center;justify-content:center}
    .b{text-align:center;padding:40px}
    h1{color:#f6821f;font-size:2.5rem;margin-bottom:12px}
    p{color:#888;margin-bottom:8px}
    .ok{color:#22c55e;margin-top:20px;font-size:.95rem}
    .tags{display:flex;gap:10px;justify-content:center;margin-top:16px;flex-wrap:wrap}
    .tag{background:#1a1a2e;border:1px solid #333;border-radius:999px;
    padding:4px 14px;font-size:.8rem;color:#94a3b8}
  </style>
</head>
<body>
  <div class="b">
    <h1>📁 File To Link Bot</h1>
    <p>Pyrogram MTProto · Cloudflare R2 Storage · D1 Database</p>
    <p style="font-size:.85rem;color:#555;margin-top:8px">4 GB file support · Global CDN · Zero egress fees</p>
    <div class="tags">
      <span class="tag">✅ Private Chats</span>
      <span class="tag">✅ Groups</span>
      <span class="tag">✅ Channels</span>
    </div>
    <div class="ok">🟢 Worker is running</div>
  </div>
</body>
</html>`;
  return new Response(html, {
    headers: { "Content-Type": "text/html;charset=UTF-8" },
  });
}

function notFoundHtml() {
  return `<!DOCTYPE html>
<html><head><meta charset="UTF-8"><title>File Not Found</title>
<style>body{background:#0f0f0f;color:#eee;font-family:sans-serif;
display:flex;align-items:center;justify-content:center;height:100vh}
.b{text-align:center}h1{color:#ef4444;font-size:2rem}p{color:#888;margin-top:12px}</style>
</head><body><div class="b">
<h1>404 — File Not Found</h1>
<p>This file has been deleted or never existed.</p>
</div></body></html>`;
}

// ══════════════════════════════════════════════════════════════════════════════
// API HANDLERS — called by Koyeb Python bot
// ══════════════════════════════════════════════════════════════════════════════

async function apiSave(request, env) {
  try {
    const body = await request.json();
    const { token, file_name, file_size, mime_type, r2_key, uploaded_at } = body;

    if (!token || !file_name || !r2_key) {
      return resp({ error: "Missing required fields" }, 400);
    }

    await env.DB.prepare(
      `INSERT OR REPLACE INTO files (token, file_name, file_size, mime_type, r2_key, uploaded_at)
       VALUES (?, ?, ?, ?, ?, ?)`
    ).bind(
      token, file_name, file_size || 0,
      mime_type || "application/octet-stream",
      r2_key,
      uploaded_at || new Date().toISOString()
    ).run();

    return resp({ success: true, token });
  } catch (e) {
    return resp({ error: e.message }, 500);
  }
}

async function apiGet(token, env) {
  try {
    const meta = await dbGet(token, env);
    if (!meta) return resp({ error: "Not found" }, 404);
    return resp({ success: true, file: meta });
  } catch (e) {
    return resp({ error: e.message }, 500);
  }
}

async function apiList(env) {
  try {
    const result = await env.DB.prepare(
      "SELECT token, file_name, file_size, mime_type, uploaded_at FROM files ORDER BY uploaded_at DESC"
    ).all();
    return resp({ success: true, files: result.results || [] });
  } catch (e) {
    return resp({ error: e.message }, 500);
  }
}

async function apiDelete(token, env) {
  try {
    const result = await env.DB.prepare(
      "DELETE FROM files WHERE token = ?"
    ).bind(token).run();
    const deleted = result.meta?.changes > 0;
    return resp({ success: deleted, token });
  } catch (e) {
    return resp({ error: e.message }, 500);
  }
}

async function apiClear(env) {
  try {
    const result = await env.DB.prepare("DELETE FROM files").run();
    return resp({ success: true, deleted: result.meta?.changes || 0 });
  } catch (e) {
    return resp({ error: e.message }, 500);
  }
}

// ══════════════════════════════════════════════════════════════════════════════
// UTILITIES
// ══════════════════════════════════════════════════════════════════════════════

async function dbGet(token, env) {
  try {
    const row = await env.DB.prepare(
      "SELECT * FROM files WHERE token = ?"
    ).bind(token).first();
    return row || null;
  } catch {
    return null;
  }
}

function resp(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function formatSize(bytes) {
  if (!bytes) return "Unknown";
  const units = ["B", "KB", "MB", "GB"];
  for (const u of units) {
    if (bytes < 1024) return `${bytes.toFixed(1)} ${u}`;
    bytes /= 1024;
  }
  return `${bytes.toFixed(2)} TB`;
}

function escHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}
