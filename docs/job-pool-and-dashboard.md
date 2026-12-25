# Job Pool & Dashboard

Enable the built-in Three.js dashboard with `--dashboard` or `SCULTA_GEN_DASHBOARD=1`. All live updates flow over a single WebSocket (`WS /ws`) — **zero HTTP polling**.

![sculta-gen 3D dashboard preview showing the excavator rigged on a reflective matte studio floor](dashboard-3d.png)

## Persistent `paused` / `queued` Pool

You do not need an external batch script to process dozens of images. Upload the entire batch upfront as `paused`, then let the server drain it at your own pace:

1. Open **[http://localhost:8000/dashboard](http://localhost:8000/dashboard)** and click **+ New Job**.
2. Select multiple reference images (batch upload).
3. Check **Add paused (to pool)** (or pass `paused=true` to `POST /jobs`).
4. When ready, start individual jobs (**Resume**) or click **Resume all**.

### Job & queue controls

| Scope | Action | HTTP Endpoint |
|---|---|---|
| Global queue | Pause dispatching new queued jobs (in-flight jobs finish cleanly) | `POST /queue/pause` |
| Global queue | Resume dispatching queued jobs | `POST /queue/resume` |
| All jobs | Resume every `paused` job in creation order | `POST /jobs/resume-all` |
| All jobs | Pause every `queued` job | `POST /jobs/pause-all` |
| Single job | Pause a `queued` job | `POST /jobs/{id}/pause` |
| Single job | Resume a `paused` job | `POST /jobs/{id}/resume` |

### Restart persistence & secret safety

- Every `paused` and `queued` job stores its image and non-secret parameters in `SCULTA_GEN_JOBS_DIR/<job_id>/request.json`.
- API keys, `SCULTA_GEN_AUTH_TOKEN`, `SCULTA_GEN_BRIDGE_TOKEN`, and URL userinfo are **never** written to `request.json`, `job.json`, or `queue_state.json`.
- When you upgrade or restart the Docker container, `paused` and `queued` jobs reload automatically from disk.

### Automatic pause on `429` rate limits

With `SCULTA_GEN_AUTO_PAUSE_ON_RATE_LIMIT=true` (the **default**):

- For `provider=worker`, per-worker failover runs first across all healthy matching workers.
- If **no** healthy worker remains (or when using `openai-compat` / `cli` / cloud API keys), the server pauses the global queue and returns the affected job to `paused` instead of failing the rest of your pool.
- Once your subscription window resets, call **Resume all** + **Resume queue** in `/dashboard` (or `POST /jobs/resume-all` and `POST /queue/resume`).

## The Three-Page Dashboard

### 1. Jobs (`/dashboard`)

- Live queue bar (paused/running state, queued/paused/running/done counts, Pause/Resume Queue, Resume All, Pause All).
- Live **Workers** status strip showing connected `sculta-gen connect` peers, backends, active slots, completed counts, and cooldown timers.
- Job cards with thumbnails, status, USD cost estimate, connectivity/lint badges, and per-job Pause/Resume actions.
- Multi-file **+ New Job** modal with **Add paused (to pool)**.

### 2. Job Detail (`/dashboard/jobs/{id}`)

- **Input vs Render**: side-by-side comparison of the normalized reference photo and the studio 2×2 Cycles render sheet.
- **3D Preview** (Three.js): orbit camera, wireframe toggle, reflective matte studio floor, and interactive **Rig Controls** (open hinged doors, swing booms/arms/buckets, spin wheels, toggle emissive headlights/beacons, recolor `paint_*` materials).
- **Iterations**: browse every `v1`, `v2`, `v3` sheet, hero render, repair count, and eval JSON.
- **Downloads & Exports**: `model.glb`, `model_raw.glb`, `rig.json`, `build.py`, `model.sculta`, `STL`, `STEP`, `3MF`, `USDZ`, `OBJ`, and 3-view orthographic `SVG` blueprint.
- **Live Log Tail**: real-time streaming of LLM chunks, connectivity reports, lint findings, and Blender progress.

![Headless Blender Cycles 2×2 studio render sheet](cycles-render.png)

### 3. Settings (`/dashboard/settings`)

- Browser-saved defaults (provider, model, iterations, lint profile).
- Server health summary (versions, Blender availability, concurrency, queue state — never secrets).
- Token sign-out button when `SCULTA_GEN_AUTH_TOKEN` is enabled.

### Token prompt when auth is enabled

When `SCULTA_GEN_AUTH_TOKEN` is set on the server, `/dashboard` HTML stays reachable and displays a clean token modal. The token is stored only in that browser's `localStorage` and attached automatically to REST requests, downloads, GLB/image fetches, and `WS /ws`.
