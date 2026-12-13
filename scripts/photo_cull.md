# Concert Photo Culling (`photo_cull.py`)

`scripts/photo_cull.py` helps cull a large raw concert photo folder (e.g. 100–250 camera JPEGs) down to a varied album of **20–35 photos** (never more than 38). It uses only Python 3.11+ and `Pillow`.

---

## 1. Quick Usage

1. **Pack `750 px` previews on your machine:**
   ```bash
   .venv/bin/python scripts/photo_cull.py pack ~/soc/gerontius/fotos-all -o /tmp/gerontius_mids.tar.gz
   ```
2. **Give `/tmp/gerontius_mids.tar.gz` and this `scripts/photo_cull.md` to an AI agent** (it runs `prep`, visually curates `selection.json`, and starts `review`).
3. **Verify in your browser (`http://<host>:8081/`):**
   - Toggle any photo with a click or `Space` in the lightbox (`←` / `→` to browse).
   - Download **`copy_selected.sh`** from the top bar and copy the final selection into a fresh folder:
     ```bash
     bash copy_selected.sh ~/soc/gerontius/fotos-all ~/soc/gerontius/fotos-neu
     ```

---

## 2. Instructions for the AI Curation Agent

You are curating a classical choir & orchestra concert album for **Schwäbischer Oratorienchor e.V. (SOC)**. No external project files (`AGENTS.md`, `PROJECT.md`) are required.

1. **Prepare contact sheets:**
   ```bash
   .venv/bin/python scripts/photo_cull.py prep /path/to/mids.tar.gz -d /tmp/cull_work
   ```
   This unpacks `mid/<md5>.jpg`, writes `/tmp/cull_work/meta.json`, and renders `3×4` contact sheets in `/tmp/cull_work/sheets/sheet_01.jpg` … `sheet_NN.jpg` (each cell shows `#idx`, filename, burst group `Bxx (sim=...)`, and Laplacian `sharp=...`).

2. **Inspect every contact sheet visually** with your image-reading tool (and open individual `750 px` `mid_path` JPEGs when choosing the best shot from a close burst). Never decide from metadata numbers alone.

3. **Select 20–35 photos (`"keep": true`, hard maximum 38)** with a balanced concert mix:
   - `"chor"` (**8–13 kept**): Clear choir / section views suitable for Who-is-Who face tagging (visible faces, varied angles, no near-duplicate takes).
   - `"panorama"` (**3–6 kept**): Wide total views of ensemble, church/hall architecture, organ loft, or final applause.
   - `"solisten_dirigent"` (**4–8 kept**): Sharp, expressive shots covering the soloists and conductor without repetitive duplicates.
   - `"orchester"` (**3–6 kept**): Varied views of orchestra sections and instruments.
   - `"impression"` (**2–6 kept**): Atmosphere, architecture, rehearsal, flowers, or backstage moments.

4. **Write `/tmp/cull_work/selection.json`** covering **all** photos from `meta.json` in `idx` order:
   ```json
   {
     "decisions": [
       {
         "idx": 1,
         "name": "IMG_0001.JPG",
         "hash": "0123456789abcdef0123456789abcdef",
         "keep": true,
         "category": "panorama",
         "note": "Scharfe Kirchentotale zum Auftakt"
       }
     ]
   }
   ```

5. **Validate & launch review UI:**
   Check that `len(decisions) == meta["total"]` and `sum(d["keep"] for d in decisions) <= 38`, then start:
   ```bash
   .venv/bin/python scripts/photo_cull.py review /tmp/cull_work --port 8081
   ```
