// Storyboard UI: a grid of scene tiles; click one to edit it in the side panel.
const $ = (s) => document.querySelector(s);
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };

let project = null;      // current project, as /api/projects/{slug} returns it
let openId = null;       // scene open in the editor
let vopts = null;        // PixVerse models, qualities and price table, from /api/video/options
const busy = new Map();  // scene id -> generation start time (several scenes can generate at once)

// ------------------------------------------------------------------ api
async function api(method, path, body) {
  const opts = { method, headers: {} };
  if (body instanceof FormData) opts.body = body;
  else if (body !== undefined) { opts.body = JSON.stringify(body); opts.headers["Content-Type"] = "application/json"; }
  const r = await fetch(path, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || `${r.status} ${r.statusText}`);
  return data;
}
const P = () => `/api/projects/${project.slug}`;
const media = (ref) => `/media/${project.slug}/${ref}`;
const scene = (id) => project.scenes.find((s) => s.id === id);

function toast(msg, error = false, ms) {
  const t = $("#toast");
  t.textContent = msg; t.className = error ? "error" : ""; t.hidden = false;
  clearTimeout(toast.timer); toast.timer = setTimeout(() => (t.hidden = true), ms || (error ? 8000 : 2500));
}

// Cost helpers. A take's "usage" is the server's breakdown: tokens by kind and USD where priced.
const usd = (v) => (v == null ? "?" : v === 0 ? "free" : v < 0.01 ? `$${v.toFixed(4)}` : `$${v.toFixed(3)}`);
const num = (v) => (v || 0).toLocaleString();
function costLines(u) {
  if (!u) return "";
  const lines = [`${u.model}${u.calls > 1 ? ` (${u.calls} attempts)` : ""}`,
    `input: ${num(u.input_tokens)} tokens${u.input_usd != null ? `  ${usd(u.input_usd)}` : ""}`,
    `image out: ${num(u.image_tokens)} tokens${u.image_usd != null ? `  ${usd(u.image_usd)}` : ""}`];
  if (u.text_tokens) lines.push(`text/thinking out: ${num(u.text_tokens)} tokens${u.text_usd != null ? `  ${usd(u.text_usd)}` : ""}`);
  lines.push(u.usd != null ? `estimated total: ${usd(u.usd)}` : "no price on file for this model");
  return lines.join("\n");
}
const imageCost = (s) => s.images.reduce((a, im) => a + (im.cost || 0), 0);
const videoCost = (s) => (s.videos || []).reduce((a, v) => a + (v.usd || 0) +
  (v.redubs || []).reduce((b, r) => b + (r.usd || 0), 0), 0);
// The file a clip plays as: its chosen redub, else the original.
const clipRef = (v) => ((v.redubs || []).find((r) => r.id === v.redub) || v).ref;
const sceneCost = (s) => imageCost(s) + videoCost(s);

// PixVerse credits for a choice of model/quality/length/audio, from the docs' price table
// (the same table the server uses). null when the combination isn't in the table.
function videoEstimate(model, quality, duration, audio) {
  if (!vopts) return null;
  const q = vopts.qualities.indexOf(quality);
  const ps = vopts.per_second[model];
  if (ps) return ps[String(!!audio)][q] * duration;
  const row = (vopts.per_request[model] || {})[`${duration}-${!!audio}`];
  return row ? row[q] : null;
}
const credits = (c) => (c == null ? "?" : `${num(c)} credit${c === 1 ? "" : "s"}`);
const creditUsd = (c) => (c == null || !vopts ? null : c * vopts.usd_per_credit);

// Saves a field a moment after typing stops.
function debounced(fn, ms = 600) {
  let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}

// ------------------------------------------------------------------ drag and drop
// Images inside the app drag as "text/ref" (a '<scene id>/<file>' ref in this project); files from
// the desktop drag as "Files". Either can be dropped on the editor or on a board tile to become
// a reference image for that scene.
const REF = "text/ref";
const isImageDrag = (e) => { const t = e.dataTransfer.types; return t.includes("Files") || t.includes(REF); };

function dragRef(node, ref) {
  node.draggable = true;
  node.addEventListener("dragstart", (e) => { e.stopPropagation(); e.dataTransfer.setData(REF, ref); e.dataTransfer.effectAllowed = "copy"; });
}

async function dropImages(e, id) {
  const ref = e.dataTransfer.getData(REF);
  const files = [...e.dataTransfer.files].filter((f) => f.type.startsWith("image/"));
  if (ref) await linkRef(id, ref);
  else if (files.length) await uploadRefs(files, id);
  else if (e.dataTransfer.files.length) toast("Only image files can be references", true);
  else if (e.dataTransfer.types.includes("text/scene")) toast("That scene has no seed image yet", true);
}

// ------------------------------------------------------------------ projects
async function loadProjects(select) {
  const list = await api("GET", "/api/projects");
  const pick = $("#projectPick");
  pick.innerHTML = "";
  for (const p of list) {
    const o = el("option", null, `${p.title}  (${p.scenes})`); o.value = p.slug; pick.append(o);
  }
  $("#empty").hidden = list.length > 0;
  pick.hidden = list.length === 0;
  const slug = select || localStorage.getItem("project") || list[0]?.slug;
  if (slug && list.some((p) => p.slug === slug)) { pick.value = slug; await openProject(slug); }
  else if (list[0]) { pick.value = list[0].slug; await openProject(list[0].slug); }
  else {  // no projects left
    closeEditor();
    project = null;
    $("#projectBar").hidden = true;
    $("#board").innerHTML = "";
    $("#spent").hidden = true; $("#balance").textContent = "";
  }
}

// ------------------------------------------------------------------ stitching
const exportUrl = (name, download) => `/exports/${project.slug}/${encodeURIComponent(name)}${download ? "?download=1" : ""}`;
const mb = (b) => `${(b / 1048576).toFixed(1)} MB`;
const when = (t) => new Date(t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });

function renderExportButton() {
  const n = (project?.exports || []).length;
  const b = $("#showExports");
  b.hidden = n === 0;
  b.textContent = `Stitched (${n})`;
  const clips = project ? project.scenes.filter((s) => (s.videos || []).some((v) => v.ref)).length : 0;
  const st = $("#stitch");
  if (!st.dataset.busy) {
    st.disabled = clips === 0;
    st.title = clips === 0 ? "No scene has a finished clip yet"
      : `Join the chosen clip of ${clips} of ${project.scenes.length} scene${project.scenes.length === 1 ? "" : "s"}, in board order, into one video`;
  }
}

function stitchChoice() {
  const transition = $("#transition").value, fade = Number($("#fadeLength").value);
  const match_first = $("#matchFirst").checked;
  localStorage.setItem("stitchOpts", JSON.stringify({ transition, fade, match_first }));
  $("#fadeLength").hidden = transition === "cut";
  $("#fadeLength").title = { smart: "Crossfade length where a scene continues from the previous clip (sound easing at other cuts)",
                             sound: "How long the sound takes to ease out and back in",
                             dip: "Total time through black (half out, half in)",
                             crossfade: "How long the shots blend" }[transition] || "";
  return { transition, fade, match_first };
}
function loadStitchChoice() {
  const saved = JSON.parse(localStorage.getItem("stitchOpts") || "{}");
  if ([...$("#transition").options].some((o) => o.value === saved.transition)) $("#transition").value = saved.transition;
  if ([...$("#fadeLength").options].some((o) => Number(o.value) === saved.fade)) $("#fadeLength").value = String(saved.fade);
  else $("#fadeLength").value = "0.3";
  if (!saved.transition) $("#transition").value = "smart";
  $("#matchFirst").checked = saved.match_first !== false;
  stitchChoice();
}
const JOIN_NAMES = { cut: "cuts", sound: "cuts + smooth sound", dip: "dips to black", crossfade: "crossfades" };
function describeTransition(e) {
  const t = e.transition || "cut";
  if (t === "smart" && e.joins) {
    const cross = e.joins.filter((j) => j === "crossfade").length, other = e.joins.length - cross;
    const parts = [];
    if (cross) parts.push(`${cross} crossfade${cross === 1 ? "" : "s"} (${e.fade} s)`);
    const exact = e.joins.filter((j) => j === "cut").length;
    if (exact) parts.push(`${exact} seamless cut${exact === 1 ? "" : "s"}`);
    if (other - exact) parts.push(`${other - exact} cut${other - exact === 1 ? "" : "s"} with smooth sound`);
    return `smart: ${parts.join(", ") || "single clip"}`;
  }
  const name = JOIN_NAMES[t] || t;
  return t === "cut" || !e.fade ? JOIN_NAMES.cut : `${e.fade} s ${name}`;
}

const avg = (xs) => (xs.reduce((a, x) => a + x, 0) / xs.length).toFixed(1);
async function stitchVideo() {
  const withClip = project.scenes.filter((s) => (s.videos || []).some((v) => v.ref)).length;
  const missing = project.scenes.length - withClip;
  if (missing && !confirm(`${missing} scene${missing === 1 ? " has" : "s have"} no finished clip and will be left out. Stitch the other ${withClip}?`)) return;
  const st = $("#stitch");
  st.dataset.busy = "1"; st.disabled = true;
  st.innerHTML = ""; st.append(el("span", "spinner"), document.createTextNode("Stitching…"));
  const slug = project.slug;
  try {
    const e = await api("POST", `${P()}/stitch`, stitchChoice());
    if (project.slug !== slug) return;
    (project.exports = project.exports || []).push(e);
    showExports(e.name);
    const asked = stitchChoice();
    const allCuts = (e.joins || []).every((j) => j === "cut");
    const shortened = asked.transition === "cut" || !e.joins?.length ? ""
      : allCuts && e.fade === 0 ? " (plain cuts: clips too short for that length)"
      : e.fade < asked.fade ? ` (shortened to ${e.fade} s to fit the shortest clip)` : "";
    const m = e.matched || [];
    const matchedNote = m.length ? ` First frames matched for ${m.length} clip${m.length === 1 ? "" : "s"} ` +
      `(difference from the seed ${avg(m.map((x) => x.before))} → ${avg(m.map((x) => x.after))}).` : "";
    const musicNote = e.music ? ` Music: ${e.music.name}${e.music.looped ? " (looped)" : e.music.music_ends < e.duration - 0.05 ? ` (ends at ${e.music.music_ends} s)` : ""}.` : "";
    toast(`Stitched ${e.scenes.length} clip${e.scenes.length === 1 ? "" : "s"} with ${describeTransition(e)} into a ` +
          `${e.duration.toFixed(1)} s video (${mb(e.size)}) in ${e.seconds} s${shortened}.${matchedNote}${musicNote} Free: done on this computer.`, false, 9000);
  } catch (err) { toast(err.message, true, 10000); }
  finally {
    delete st.dataset.busy; st.textContent = "Stitch video"; renderExportButton();
  }
}

// ------------------------------------------------------------------ music
const pct = (v) => `${Math.round((v ?? 0) * 100)}%`;
function renderMusicButton() {
  const m = project?.music, b = $("#musicBtn");
  b.textContent = m ? `♪ ${m.enabled ? "Music" : "Music (off)"}` : "♪ Music";
  b.classList.toggle("on", !!m?.enabled);
  b.title = m ? `${m.name}, ${m.seconds.toFixed(0)} s, at ${pct(m.volume)}${m.enabled ? "" : " (not added to stitched videos)"}`
              : "Add a music track under the stitched video";
}
function renderMusic() {
  const m = project.music;
  $("#musicName").textContent = m ? `${m.name} · ${Math.floor(m.seconds / 60)}:${String(Math.round(m.seconds % 60)).padStart(2, "0")}`
    : "No track yet. Drop an audio file here (MP3, WAV, M4A, AAC, OGG, FLAC) or";
  $("#musicName").classList.toggle("muted", !m);
  $("#musicPick").textContent = m ? "Replace…" : "Choose file…";
  $("#musicRemove").hidden = !m;
  $("#musicSettings").hidden = !m;
  renderMusicButton();
  if (!m) { $("#musicPlayer").removeAttribute("src"); return; }
  const src = `/music/${project.slug}/${encodeURIComponent(m.file)}`;
  if (!$("#musicPlayer").src.endsWith(src)) $("#musicPlayer").src = src;
  $("#musicEnabled").checked = m.enabled;
  $("#musicVolume").value = Math.round(m.volume * 100);
  $("#musicVolumeLabel").textContent = pct(m.volume);
  $("#musicDuck").checked = m.duck;
  $("#musicLoop").checked = m.loop;
  $("#musicStart").value = m.start; $("#musicStart").max = Math.max(0, m.seconds - 0.5);
  $("#musicFadeIn").value = m.fade_in;
  $("#musicFadeOut").value = m.fade_out;
}
function openMusic() { renderMusic(); $("#musicModal").hidden = false; }
function closeMusic() { $("#musicModal").hidden = true; $("#musicPlayer").pause(); }
async function uploadMusic(f) {
  if (!f) return;
  const name = $("#musicName");
  name.textContent = `Uploading ${f.name}…`;
  try {
    const fd = new FormData(); fd.append("file", f);
    project.music = await api("POST", `${P()}/music`, fd);
    toast(`Music set: ${project.music.name}. It's mixed in the next time you stitch.`, false, 5000);
  } catch (e) { toast(e.message, true, 8000); }
  renderMusic();
}
async function saveMusic(fields) {
  try { project.music = await api("PATCH", `${P()}/music`, fields); }
  catch (e) { toast(e.message, true); }
  renderMusic();
}

function showExports(play) {
  const list = [...(project.exports || [])].reverse();
  if (!list.length) return;
  const current = list.find((e) => e.name === play) || list[0];
  const player = $("#exportPlayer");
  if (!player.src.endsWith(exportUrl(current.name))) player.src = exportUrl(current.name);
  const skipped = current.skipped?.length ? ` · left out (no clip): scene${current.skipped.length > 1 ? "s" : ""} ${current.skipped.join(", ")}` : "";
  $("#exportInfo").textContent = `${when(current.created)} · ${current.duration.toFixed(1)} s · ${current.width}×${current.height}, ` +
    `${current.fps} fps${current.audio ? ", with sound" : ", silent"} · ${describeTransition(current)} · ${mb(current.size)} · ` +
    `scenes ${current.scenes.map((x) => x.scene).join(", ")}${skipped}` +
    (current.music ? ` · music: ${current.music.name} at ${pct(current.music.volume)}${current.music.ducked ? ", lowered under speech" : ""}` : "");
  const box = $("#exportList"); box.innerHTML = "";
  for (const e of list) {
    const row = el("div", "export-row" + (e === current ? " playing" : ""));
    row.append(el("span", "when", `${when(e.created)} · ${e.scenes.length} clip${e.scenes.length === 1 ? "" : "s"}, ` +
                                  `${describeTransition(e)}${e.music ? ", ♪ music" : ""}, ${e.duration.toFixed(1)} s, ${mb(e.size)}`));
    const dl = el("a", null, "Download"); dl.href = exportUrl(e.name, true); dl.onclick = (ev) => ev.stopPropagation();
    const del = el("button", "link danger", "Delete");
    del.onclick = async (ev) => {
      ev.stopPropagation();
      if (!confirm(`Delete the stitched video from ${when(e.created)}? (It's moved to the project's trash folder.)`)) return;
      try {
        await api("DELETE", `${P()}/exports?name=${encodeURIComponent(e.name)}`);
        project.exports = project.exports.filter((x) => x.name !== e.name);
        renderExportButton();
        if (project.exports.length) showExports(e === current ? null : current.name); else closeExports();
      } catch (err) { toast(err.message, true); }
    };
    row.onclick = () => showExports(e.name);
    row.append(dl, del);
    box.append(row);
  }
  $("#exportsModal").hidden = false;
}
function closeExports() { $("#exportsModal").hidden = true; $("#exportPlayer").pause(); }

// ------------------------------------------------------------------ costs
const money = (v) => (v ? `$${v < 0.01 ? v.toFixed(4) : v.toFixed(2)}` : "–");
function sceneCosts(s) {
  const gemini = s.images.reduce((a, im) => a + (im.cost || 0), 0);
  const videos = s.videos || [];
  const pixverse = videos.reduce((a, v) => a + (v.usd || 0), 0);
  const pixCredits = videos.reduce((a, v) => a + (v.credits || 0), 0);
  const redubs = videos.flatMap((v) => v.redubs || []);
  const lips = redubs.filter((r) => r.service === "pixverse"), els = redubs.filter((r) => r.service !== "pixverse");
  const eleven = els.reduce((a, r) => a + (r.usd || 0), 0);
  const elCredits = els.reduce((a, r) => a + (r.credits || r.estimate?.credits || 0), 0);
  const lip = lips.reduce((a, r) => a + (r.usd || 0), 0);
  const lipCredits = lips.reduce((a, r) => a + (r.credits || 0), 0);
  // What's in use: the seed take (plus the takes a likeness fix was made from), the clip Stitch
  // video uses (the chosen one, else the newest finished) and that clip's chosen redub.
  let useImg = 0;
  const seen = new Set();
  for (let ref = s.seed; ref && !seen.has(ref);) {
    seen.add(ref);
    const im = s.images.find((x) => x.ref === ref);
    useImg += im?.cost || 0;
    ref = im?.likeness?.from;
  }
  const done = videos.filter((v) => v.ref);
  const clip = done.find((v) => v.id === s.video) || done[done.length - 1];
  const useVid = clip?.usd || 0;
  const red = clip && (clip.redubs || []).find((r) => r.id === clip.redub);
  // a lip-synced version also uses the redub it was made from
  const from = red?.lipsync_of && (clip.redubs || []).find((r) => r.id === red.lipsync_of);
  const useLip = red?.service === "pixverse" ? red.usd || 0 : 0;
  const useEl = red?.service === "pixverse" ? from?.usd || 0 : red?.usd || 0;
  const useRed = useEl + useLip;
  return { gemini, pixverse, pixCredits: pixCredits + lipCredits, eleven, elCredits, lip, redub: eleven + lip,
           total: gemini + pixverse + eleven + lip,
           takes: s.images.filter((im) => im.cost).length, clips: videos.length, redubs: redubs.length,
           useImg, useVid, useLip, useEl, useRed, use: useImg + useVid + useRed };
}
function showCosts() {
  const by = project.spent_by || (project.spent ? { gemini: project.spent } : {});
  const total = project.spent || 0;
  const rows = project.scenes.map((s, i) => ({ s, n: i + 1, c: sceneCosts(s) }));
  const sum = (k) => rows.reduce((a, r) => a + r.c[k], 0);
  $("#costsTitle").textContent = `· ${project.title}`;
  $("#costsTotal").innerHTML = "";
  $("#costsTotal").append(document.createTextNode(`~$${total.toFixed(2)}`),
    el("span", null, `so far, ${project.scenes.length} scene${project.scenes.length === 1 ? "" : "s"}`));
  const use = sum("use");
  $("#costsInUse").textContent = `~$${use.toFixed(2)} of that is what's in use now: each scene's seed image, its clip ` +
    `(the one Stitch video uses) and that clip's chosen redub. The other ~$${Math.max(0, total - use).toFixed(2)} ` +
    "went on takes, clips and redubs not in use, including removed ones.";

  const svc = $("#costsServices"); svc.innerHTML = "";
  const head = el("tr"); for (const [t, c] of [["Service", ""], ["For", ""], ["Credits (current items)", "num"], ["In use", "num"], ["All time", "num"]]) head.append(el("th", c, t));
  svc.append(head);
  const services = [
    ["Gemini", "seed images and likeness fixes", null, sum("useImg"), by.gemini || 0],
    ["PixVerse", "video clips and lip sync", sum("pixCredits"), sum("useVid") + sum("useLip"), by.pixverse || 0],
    ["ElevenLabs", "redubs", sum("elCredits"), sum("useEl"), by.elevenlabs || 0],
  ];
  if (by.lumen) services.push(["Lumen", "scripts and scenes", null, 0, by.lumen]);
  for (const [name, what, credits, u, v] of services) {
    const tr = el("tr");
    tr.append(el("td", null, name), el("td", null, what), el("td", "num", credits ? num(credits) : "–"),
      el("td", "num", money(u)), el("td", "num", money(v)));
    svc.append(tr);
  }
  const t = el("tr", "sum");
  t.append(el("td", null, "Total"), el("td"), el("td"), el("td", "num", `$${use.toFixed(2)}`), el("td", "num", `$${total.toFixed(2)}`)); svc.append(t);

  const tb = $("#costsScenes"); tb.innerHTML = "";
  const h = el("tr");
  for (const [t, c] of [["Scene", ""], ["Images", "num"], ["Video", "num"], ["Redub", "num"], ["In use", "num"], ["Scene total", "num"]]) h.append(el("th", c, t));
  tb.append(h);
  const body = el("tbody");
  for (const { s, n, c } of rows) {
    const tr = el("tr", "scene"); tr.title = "Open this scene";
    tr.append(el("td", null, `${n}. ${s.title || (s.description || "").slice(0, 40) || "untitled"}`),
      el("td", "num", c.takes ? `${money(c.gemini)} (${c.takes})` : "–"),
      el("td", "num", c.clips ? `${money(c.pixverse)} (${c.clips})` : "–"),
      el("td", "num", c.redubs ? `${money(c.redub)} (${c.redubs})` : "–"),
      el("td", "num", money(c.use)),
      el("td", "num", money(c.total)));
    tr.onclick = () => { closeCosts(); openEditor(s.id); };
    body.append(tr);
  }
  tb.append(body);
  // Spending on things since removed (takes, clips, redubs, scenes) stays in the total.
  const other = total - sum("total");
  if (other > 0.005) {
    const tr = el("tr", "other");
    tr.append(el("td", null, "Removed takes, clips, redubs or scenes"), el("td"), el("td"), el("td"), el("td"), el("td", "num", money(other)));
    tb.append(tr);
  }
  const st = el("tr", "sum");
  st.append(el("td", null, "Total"), el("td", "num", money(sum("gemini"))), el("td", "num", money(sum("pixverse"))),
    el("td", "num", money(sum("redub"))), el("td", "num", `$${use.toFixed(2)}`), el("td", "num", `$${total.toFixed(2)}`));
  tb.append(st);
  $("#costsModal").hidden = false;
}
function closeCosts() { $("#costsModal").hidden = true; }

async function deleteProject() {
  const clips = project.scenes.reduce((a, s) => a + (s.videos || []).filter((v) => v.ref).length, 0);
  const takes = project.scenes.reduce((a, s) => a + s.images.length, 0);
  const what = `${project.scenes.length} scene${project.scenes.length === 1 ? "" : "s"}, ` +
               `${takes} image${takes === 1 ? "" : "s"}, ${clips} video clip${clips === 1 ? "" : "s"}`;
  if (!confirm(`Delete the project "${project.title}" (${what})?\n\n` +
               "It disappears from Storyboard. Its folder is moved to projects/.trash/, " +
               "so it can be restored by moving it back.")) return;
  try {
    const r = await api("DELETE", P());
    localStorage.removeItem("project");
    toast(`Deleted "${project.title}" (moved to ${r.trash})`, false, 6000);
    await loadProjects();
  } catch (e) { toast(e.message, true); }
}

async function openProject(slug) {
  project = await api("GET", `/api/projects/${slug}`);
  localStorage.setItem("project", slug);
  $("#projectBar").hidden = false;
  $("#projTitle").value = project.title;
  $("#projStyle").value = project.style || "";
  const asp = $("#projAspect"); asp.innerHTML = "";
  for (const a of project.aspects) { const o = el("option", null, a); o.value = a; asp.append(o); }
  asp.value = project.aspect;
  if (!project.has_key) toast("No Gemini key found: set GEMINI_API_KEY or add storyBoard/gemini_key.txt", true);
  closeEditor();
  render();
  refreshBalance();
  refreshVoiceBalance();
  if (generatingAny()) startPolling();
}

async function newProject() {
  const title = prompt("Name of the new video:");
  if (!title || !title.trim()) return;
  const p = await api("POST", "/api/projects", { title: title.trim() });
  await loadProjects(p.slug);
}

const saveProject = debounced(async (patch) => {
  try {
    const p = await api("PATCH", P(), patch);
    Object.assign(project, { title: p.title, aspect: p.aspect, style: p.style });
    const o = $(`#projectPick option[value="${project.slug}"]`);
    if (o) o.textContent = `${project.title}  (${project.scenes.length})`;
    render();
  } catch (e) { toast(e.message, true); }
}, 500);

// ------------------------------------------------------------------ board
function render() {
  document.documentElement.style.setProperty("--aspect", project.aspect.replace(":", "/"));
  $("#spent").hidden = false;
  $("#spent").textContent = `Total ~$${(project.spent || 0).toFixed(2)}`;
  if (!$("#costsModal").hidden) showCosts();
  const board = $("#board");
  board.innerHTML = "";
  project.scenes.forEach((s, i) => board.append(tile(s, i)));
  const add = el("div", "tile add", "+ Add scene");
  add.onclick = () => addScene();
  board.append(add);
  renderExportButton();
  renderMusicButton();
  renderSeedsButton();
  if (openId) { renderEditor(); showEditor(); }
}

function tile(s, i) {
  const t = el("div", "tile");
  t.dataset.id = s.id;
  t.draggable = true;
  const frame = el("div", "frame");
  if (s.seed) { const img = el("img"); img.src = media(s.seed); img.loading = "lazy"; img.draggable = false; frame.append(img); }
  else frame.append(el("span", null, "no seed image yet"));
  frame.append(el("span", "num", String(i + 1)));
  if (s.images.length > 1) frame.append(el("span", "takes", `${s.images.length} takes`));
  const chosen = (s.videos || []).find((v) => v.id === s.video && v.ref);
  const making = (s.videos || []).some((v) => v.status === "generating");
  if (chosen || making) {
    const b = el("span", "vbadge");
    if (making) b.append(el("span", "spinner"));
    b.append(el("span", null, making ? "video…" : `▶ ${chosen.duration}s`));
    frame.append(b);
  }
  if (chosen) {
    // Play the scene's clip while the pointer is over the tile.
    t.onmouseenter = () => {
      if (frame.querySelector("video")) return;
      const v = el("video"); v.src = media(clipRef(chosen)); v.muted = true; v.loop = true; v.playsInline = true;
      frame.insertBefore(v, frame.querySelector(".num")); v.play().catch(() => {});
    };
    t.onmouseleave = () => frame.querySelector("video")?.remove();
  }
  if (busy.has(s.id)) { const b = el("div", "busy"); b.append(el("span", "spinner"), el("span", null, "generating…")); frame.append(b); }
  const meta = el("div", "meta");
  meta.append(el("div", "t", s.title || `Scene ${i + 1}`));
  meta.append(el("div", "d", s.description || "No description yet."));
  t.append(frame, meta);
  t.onclick = () => openEditor(s.id);

  // Drag a tile onto another tile to reorder; into the editor to use its seed as a reference.
  // Drop image files (or images from the editor) on a tile to add them as that scene's references.
  t.ondragstart = (e) => {
    e.dataTransfer.setData("text/scene", s.id);
    if (s.seed) e.dataTransfer.setData(REF, s.seed);
    t.classList.add("dragging");
  };
  t.ondragend = () => t.classList.remove("dragging");
  t.ondragover = (e) => {
    const types = e.dataTransfer.types;
    if (types.includes("text/scene")) {
      e.preventDefault();
      const after = e.offsetX > t.offsetWidth / 2;
      t.classList.toggle("drop-after", after); t.classList.toggle("drop-before", !after);
    } else if (isImageDrag(e)) {
      e.preventDefault(); e.dataTransfer.dropEffect = "copy"; t.classList.add("ref-over");
    }
  };
  t.ondragleave = (e) => { if (!t.contains(e.relatedTarget)) t.classList.remove("drop-after", "drop-before", "ref-over"); };
  t.ondrop = async (e) => {
    e.preventDefault(); e.stopPropagation();
    const after = t.classList.contains("drop-after");
    t.classList.remove("drop-after", "drop-before", "ref-over");
    const moving = e.dataTransfer.getData("text/scene");
    if (!moving) {
      await dropImages(e, s.id);
      if (openId !== s.id) toast(`Added to scene ${project.scenes.findIndex((x) => x.id === s.id) + 1}'s reference images`);
      return;
    }
    if (moving === s.id) return;
    const order = project.scenes.map((x) => x.id).filter((id) => id !== moving);
    order.splice(order.indexOf(s.id) + (after ? 1 : 0), 0, moving);
    project.scenes = order.map(scene);
    render();
    try { await api("PUT", `${P()}/order`, { order }); } catch (err) { toast(err.message, true); }
  };
  return t;
}

async function addScene(after) {
  const s = await api("POST", `${P()}/scenes`, after ? { after } : {});
  const idx = after ? project.scenes.findIndex((x) => x.id === after) + 1 : project.scenes.length;
  project.scenes.splice(idx, 0, s);
  openId = s.id;
  render();
  showEditor();
  $("#edDesc").focus();
}

// ------------------------------------------------------------------ editor
function openEditor(id) { openId = id; renderEditor(); showEditor(); }
function showEditor() {
  $("#editor").hidden = false;
  document.body.classList.add("editing");
  for (const t of document.querySelectorAll(".tile[data-id]")) t.classList.toggle("open", t.dataset.id === openId);
}
function closeEditor() {
  openId = null; $("#editor").hidden = true; $("#projectImages").hidden = true;
  document.body.classList.remove("editing");
  for (const t of document.querySelectorAll(".tile.open")) t.classList.remove("open");
}

function renderEditor() {
  const s = scene(openId);
  if (!s) return closeEditor();
  const i = project.scenes.indexOf(s);
  $("#edNum").textContent = i + 1;
  // Don't clobber a field the user is typing in.
  const set = (sel, v) => { const f = $(sel); if (document.activeElement !== f) f.value = v || ""; };
  set("#edTitle", s.title); $("#edTitle").placeholder = `Scene ${i + 1}`;
  set("#edDesc", s.description);
  set("#edPrompt", s.seed_prompt);

  const seed = $("#edSeed"); seed.innerHTML = "";
  if (s.seed) {
    const img = el("img"); img.src = media(s.seed);
    const info = s.images.find((x) => x.ref === s.seed);
    img.onclick = () => lightbox(media(s.seed), info?.prompt, imageDownload(s, s.seed));
    img.title = "Click to enlarge; drag onto another scene to use it as a reference there";
    dragRef(img, s.seed);
    const dl = el("a", "seed-dl", "⬇ Download");
    dl.href = imageDownload(s, s.seed);
    dl.title = "Save the seed image (full size, PNG)";
    dl.draggable = false;
    dl.onclick = (e) => e.stopPropagation();
    seed.append(img, dl);
  } else seed.append(el("span", null, busy.has(s.id) ? "" : "Write a prompt below and generate"));
  if (busy.has(s.id)) { const b = el("div", "busy"); b.append(el("span", "spinner"), el("span", null, "generating…")); seed.append(b); }

  const refs = $("#edRefs"); refs.innerHTML = "";
  if (!s.refs.length) refs.append(el("span", "hint", "Drop images here (files, or tiles and takes from this video), paste, or upload"));
  for (const r of s.refs) {
    const th = el("div", "thumb"); const img = el("img"); img.src = media(r); img.draggable = false; th.append(img);
    dragRef(th, r);
    const x = el("button", "x", "✕"); x.title = "Remove";
    x.onclick = async (e) => { e.stopPropagation(); updateScene(await api("DELETE", `${P()}/scenes/${s.id}/refs?ref=${encodeURIComponent(r)}`)); };
    th.append(x); refs.append(th);
  }

  const gen = $("#generate");
  gen.disabled = busy.has(s.id);
  gen.textContent = s.images.length ? "Generate another take" : "Generate seed image";
  $("#genStatus").textContent = busy.has(s.id) ? "working… (usually 10–40 s)" : "";

  renderLikeness(s);

  // Continue from where the previous scene's clip ends.
  const prev = previousClip(s);
  for (const [id, label] of [["#seedFromLast", (n) => `Use scene ${n}'s last frame`],
                             ["#refFromLast", (n) => `last frame of scene ${n}`]]) {
    const b = $(id);
    b.hidden = !prev;
    if (prev) {
      b.textContent = label(prev.n);
      b.title = `Takes the final frame of scene ${prev.n}'s clip (${prev.clip.duration} s, ${prev.clip.quality})` +
                (id === "#seedFromLast" ? " and makes it this scene's seed image (a new take; free)" : " as a reference image (free)");
    }
  }

  $("#historyWrap").hidden = s.images.length === 0;
  $("#sceneCost").textContent = s.images.length
    ? `${s.images.length} take${s.images.length > 1 ? "s" : ""}, ~${usd(imageCost(s))} in images` : "";
  $("#sceneTotal").textContent = sceneCost(s) ? `scene total ~${usd(sceneCost(s))}` : "";
  renderVideo(s, set);
  const hist = $("#edHistory"); hist.innerHTML = "";
  for (const im of [...s.images].reverse()) {
    const th = el("div", "thumb" + (im.ref === s.seed ? " chosen" : ""));
    const img = el("img"); img.src = media(im.ref); img.draggable = false; th.append(img);
    th.title = `${im.prompt}\n\n${im.seconds ? `${im.seconds} s · ` : ""}${costLines(im.usage) || (im.cost != null ? `estimated ${usd(im.cost)}` : "")}`;
    if (im.cost != null) th.append(el("span", "cost", usd(im.cost)));
    dragRef(th, im.ref);
    th.onclick = async () => updateScene(await api("PATCH", `${P()}/scenes/${s.id}`, { seed: im.ref }));
    th.ondblclick = () => lightbox(media(im.ref), im.prompt, imageDownload(s, im.ref, im.ref === s.seed ? "" : "_take"));
    const x = el("button", "x", "✕"); x.title = "Remove this take";
    x.onclick = async (e) => { e.stopPropagation(); updateScene(await api("DELETE", `${P()}/scenes/${s.id}/images?ref=${encodeURIComponent(im.ref)}`)); };
    th.append(x); hist.append(th);
  }
}

function renderVideo(s, set) {
  const videos = s.videos || [];
  set("#edVideoPrompt", s.video_prompt);
  const view = $("#edVideo"); view.innerHTML = "";
  const chosen = videos.find((v) => v.id === s.video && v.ref);
  if (chosen) {
    const v = el("video"); v.src = media(clipRef(chosen)); v.controls = true; v.loop = true; v.playsInline = true;
    if (s.seed) v.poster = media(chosen.image || s.seed);
    view.append(v);
  } else {
    view.append(el("span", null, !s.seed ? "Make a seed image first; the video starts from it"
      : videos.some((v) => v.status === "generating") ? "" : "Describe the motion below and generate"));
    if (videos.some((v) => v.status === "generating")) {
      const b = el("div", "busy"); b.append(el("span", "spinner"), el("span", null, "PixVerse is generating…")); view.append(b);
    }
  }
  const btn = $("#generateVideo");
  btn.disabled = !s.seed || !project.has_video_key;
  btn.textContent = videos.length ? "Generate another clip" : "Generate video";
  btn.title = !project.has_video_key ? "No PixVerse key: add storyBoard/pixverse_key.txt" : !s.seed ? "Needs a seed image" : "";
  updateEstimate();

  $("#videosWrap").hidden = videos.length === 0;
  renderRedub(s, chosen);
  const spentUsd = videoCost(s), spentCredits = videos.reduce((a, v) => a + (v.credits || 0), 0);
  $("#videoCost").textContent = videos.length
    ? `${videos.length} clip${videos.length > 1 ? "s" : ""}, ${credits(spentCredits)} (~${usd(spentUsd)})` : "";
  const list = $("#edVideos"); list.innerHTML = "";
  for (const v of [...videos].reverse()) {
    const th = el("div", "thumb" + (v.id === s.video && v.ref ? " chosen" : "") + (v.status === "failed" ? " failed" : ""));
    if (v.ref) {
      const vid = el("video"); vid.src = media(v.ref) + "#t=0.5"; vid.muted = true; vid.preload = "metadata"; th.append(vid);
      th.onmouseenter = () => vid.play().catch(() => {});
      th.onmouseleave = () => { vid.pause(); vid.currentTime = 0.5; };
      th.onclick = async () => updateScene(await api("PATCH", `${P()}/scenes/${s.id}`, { video: v.id }));
    } else {
      const img = el("img"); img.src = media(v.image); img.draggable = false; th.append(img);
      const st = el("div", "state");
      if (v.status === "generating") {
        const mins = Math.floor((Date.now() / 1000 - v.created) / 60);
        st.append(el("span", "spinner"), el("span", null, mins ? `${mins} min…` : "starting…"));
      } else st.append(el("span", null, "failed"));
      th.append(st);
    }
    th.append(el("span", "cost", v.usd != null ? usd(v.usd) : credits(v.credits)));
    th.append(el("span", "dur", `${v.duration}s ${v.quality}`));
    th.title = [v.prompt, "",
      `PixVerse ${v.model}, ${v.duration} s, ${v.quality}${v.audio ? ", audio" : ""}${v.seed != null ? `, seed ${v.seed}` : ""}`,
      `charged: ${credits(v.credits)}${v.usd != null ? ` (~${usd(v.usd)})` : ""}` +
        (v.estimate != null && v.estimate !== v.credits ? `; price table said ${credits(v.estimate)}` : ""),
      v.seconds ? `took ${v.seconds} s` : "", v.error || ""].filter((x, i) => x || i === 1).join("\n");
    const x = el("button", "x", "✕"); x.title = v.status === "generating" ? "Stop watching (PixVerse still finishes and charges)" : "Remove this clip";
    x.onclick = async (e) => { e.stopPropagation(); updateScene(await api("DELETE", `${P()}/scenes/${s.id}/videos?id=${encodeURIComponent(v.id)}`)); };
    th.append(x); list.append(th);
  }
}

// ---- video options form
function fillVideoOptions() {
  const saved = JSON.parse(localStorage.getItem("videoOpts") || "{}");
  const m = $("#vModel"); m.innerHTML = "";
  for (const [id, info] of Object.entries(vopts.models)) { const o = el("option", null, info.label); o.value = id; m.append(o); }
  m.value = vopts.models[saved.model] ? saved.model : "v6";
  const q = $("#vQuality"); q.innerHTML = "";
  for (const id of vopts.qualities) { const o = el("option", null, id); o.value = id; q.append(o); }
  q.value = vopts.qualities.includes(saved.quality) ? saved.quality : "540p";
  $("#vAudio").checked = !!saved.audio;
  fillDurations(saved.duration || 5);
}
function fillDurations(want) {
  const info = vopts.models[$("#vModel").value];
  const d = $("#vDuration"); const cur = Number(want || d.value || 5); d.innerHTML = "";
  for (const n of info.durations) { const o = el("option", null, `${n} s`); o.value = n; d.append(o); }
  d.value = info.durations.includes(cur) ? cur : info.durations.includes(5) ? 5 : info.durations[0];
  $("#vAudio").disabled = !info.audio;
  if (!info.audio) $("#vAudio").checked = false;
}
function videoChoice() {
  const seed = $("#vSeed").value.trim();
  return { model: $("#vModel").value, duration: Number($("#vDuration").value), quality: $("#vQuality").value,
           audio: $("#vAudio").checked, seed: seed === "" ? null : Number(seed) };
}
function updateEstimate() {
  if (!vopts) return;
  const c = videoChoice();
  localStorage.setItem("videoOpts", JSON.stringify({ model: c.model, duration: c.duration, quality: c.quality, audio: c.audio }));
  const est = videoEstimate(c.model, c.quality, c.duration, c.audio);
  $("#videoEstimate").textContent = est == null
    ? "not in PixVerse's price table; the real charge shows after starting"
    : `estimated ${credits(est)} (~${usd(creditUsd(est))})`;
}

async function generateVideo() {
  const s = scene(openId);
  const prompt = $("#edVideoPrompt").value.trim() || $("#edDesc").value.trim();
  if (!prompt) { toast("Describe the motion (or the scene) first", true); return; }
  $("#edVideoPrompt").value = s.video_prompt = prompt;
  const c = videoChoice();
  const est = videoEstimate(c.model, c.quality, c.duration, c.audio);
  const btn = $("#generateVideo"); btn.disabled = true;
  $("#videoEstimate").textContent = "sending to PixVerse…";
  try {
    const r = await api("POST", `${P()}/scenes/${s.id}/video`, { prompt, ...c });
    project.spent = r.spent;
    project.spent_by = project.spent_by || {};
    updateScene(r.scene);
    const n = project.scenes.findIndex((x) => x.id === s.id) + 1;
    const v = r.video;
    toast(`Scene ${n}: video started (${v.model}, ${v.duration} s, ${v.quality}) · charged ${credits(v.credits)}` +
          `${v.usd != null ? ` (~${usd(v.usd)})` : ""}${est != null && est !== v.credits ? `, table said ${credits(est)}` : ""}` +
          ` · video total ~${usd(r.spent)}. It usually takes a few minutes.`, false, 9000);
    refreshProject(); refreshBalance(); startPolling();
  } catch (e) {
    toast(e.message, true, 10000); render();
  }
}

// ---- keeping up with clips that are generating
let pollTimer = null;
const generatingAny = () => project && project.scenes.some((s) => (s.videos || []).some((v) => v.status === "generating" ||
  (v.redubs || []).some((r) => r.status === "generating")));
function startPolling() {
  if (pollTimer) return;
  pollTimer = setInterval(async () => {
    if (!generatingAny()) { clearInterval(pollTimer); pollTimer = null; refreshBalance(); return; }
    const before = new Map(project.scenes.flatMap((s) => (s.videos || []).flatMap((v) =>
      [[v.id, v.status], ...(v.redubs || []).map((r) => [r.id, r.status])])));
    await refreshProject();
    for (const s of project.scenes) for (const v of s.videos || []) {
      if (before.get(v.id) !== "generating" || v.status === "generating") continue;
      const n = project.scenes.indexOf(s) + 1;
      if (v.status === "done") toast(`Scene ${n}: video ready (${v.duration} s, ${credits(v.credits)}, ~${usd(v.usd)})`, false, 6000);
      else toast(`Scene ${n}: video failed. ${v.error || ""}`, true, 12000);
    }
    for (const s of project.scenes) for (const v of s.videos || []) for (const r of v.redubs || []) {
      if (before.get(r.id) !== "generating" || r.status === "generating") continue;
      const n = project.scenes.indexOf(s) + 1;
      if (r.status === "done") toast(`Scene ${n}: lip sync ready (${credits(r.credits)}, ~${usd(r.usd)}). It's now the version the clip plays.`, false, 7000);
      else toast(`Scene ${n}: lip sync failed. ${r.error || ""}`, true, 12000);
    }
  }, 5000);
}
async function refreshProject() {
  try {
    const p = await api("GET", P());
    if (p.slug !== project.slug) return;
    project = p; render();
  } catch {}
}
// ------------------------------------------------------------------ redub (ElevenLabs)
let voiceList = null;  // the account's voices, loaded when first needed
async function loadVoices() {
  if (!voiceList) voiceList = await api("GET", "/api/voices");
  return voiceList;
}

function renderRedub(s, clip) {
  const wrap = $("#redubWrap");
  wrap.hidden = !clip || !project.has_voice_key;
  if (wrap.hidden) return;
  const cast = (project.cast || []).filter((c) => c.voice_id);
  $("#redubNoCast").hidden = cast.length > 0;
  $("#redubForm").hidden = cast.length === 0;
  if (!cast.length) return;

  const ch = $("#rdCharacter"), keep = ch.value;
  ch.innerHTML = "";
  for (const c of cast) { const o = el("option", null, `${c.name} (${c.voice_name || "voice"})`); o.value = c.name; ch.append(o); }
  const want = keep && redub.sceneId === s.id ? keep : s.redub_character;
  ch.value = cast.some((c) => c.name === want) ? want : cast[0].name;

  // Speakers found by the last transcribed redub of this clip: offer them as the main speaker.
  const last = [...(clip.redubs || [])].reverse().find((r) => r.report?.speakers && Object.keys(r.report.speakers).length > 1);
  const sp = $("#rdSpeaker");
  redub.hasSpeakers = !!last;
  $("#rdSpeakerLabel").hidden = !last || !$("#rdTranscribe").checked;
  if (last) {
    const prev = sp.value; sp.innerHTML = "";
    for (const [id, d] of Object.entries(last.report.speakers)) {
      const o = el("option", null, `${id.replace("speaker_", "Speaker ")}: “${d.text.slice(0, 40)}${d.text.length > 40 ? "…" : ""}”`);
      o.value = id; sp.append(o);
    }
    sp.value = [...sp.options].some((o) => o.value === prev) ? prev : last.report.main_speaker;
  }

  if (redub.sceneId !== s.id || redub.clipId !== clip.id) {
    redub.sceneId = s.id; redub.clipId = clip.id; redub.transcribe = null;
  }
  updateRedubEstimate(s, clip);

  const btn = $("#redubBtn");
  btn.disabled = redub.busy;
  btn.textContent = redub.busy ? "Redubbing…" : (clip.redubs || []).length ? "Redub again" : "Redub this clip";

  const box = $("#redubVersions"); box.innerHTML = "";
  // each redub, followed by its lip-synced versions
  const all = clip.redubs || [];
  const ordered = all.filter((r) => r.kind !== "lipsync").flatMap((r) => [r, ...all.filter((x) => x.lipsync_of === r.id)]);
  ordered.push(...all.filter((r) => r.kind === "lipsync" && !all.some((x) => x.id === r.lipsync_of)));
  const rows = [{ id: "", label: "Original sound (PixVerse)" }, ...ordered.map((r) => ({ id: r.id, r }))];
  if (rows.length === 1) return;
  for (const row of rows) {
    const r = row.r;
    const div = el("div", "export-row" + ((clip.redub || "") === row.id ? " playing" : "") +
      (r?.kind === "lipsync" ? " lipsync" : "") + (r && !r.ref ? " pending" : ""));
    let label = row.label;
    if (r?.kind === "lipsync") {
      const n = (clip.redubs || []).findIndex((x) => x.id === r.lipsync_of) + 1;
      label = `↳ Lip-synced${n ? ` (redub ${n})` : ""} · ${when(r.created)} · PixVerse ${credits(r.credits)} (~${usd(r.usd)})` +
        (r.status === "generating" ? " · PixVerse is working…" : r.status === "failed" ? ` · failed: ${r.error || ""}` : "");
    } else if (r) {
      const n = (clip.redubs || []).filter((x) => x.kind !== "lipsync").indexOf(r) + 1;
      label = `Redub ${n} · ${r.character} · ${when(r.created)} · ${r.background === "remove" ? "old voice removed" : "old voice lowered"}` +
        ` · ${r.credits != null ? `${num(r.credits)} credits` : "credits ?"} (~${usd(r.usd)})`;
    }
    if (r?.status === "generating") div.append(el("span", "spinner"));
    div.append(el("span", "who", label));
    if (r && r.kind !== "lipsync" && r.ref) {
      const est = Math.ceil(Math.max((r.report?.seconds || clip.duration || 5) - 1e-6, 0.01)) * (vopts?.lipsync_credits_per_second || 4);
      const busyLip = (clip.redubs || []).some((x) => x.lipsync_of === r.id && x.status === "generating");
      const lipBtn = el("button", "link", busyLip ? "Lip syncing…" : "Lip sync");
      lipBtn.disabled = busyLip || !project.has_video_key;
      lipBtn.title = `PixVerse redraws the mouth to match this redub's new voice (about ${num(est)} credits, ~${usd(creditUsd(est))}). ` +
        "The result is a new version; this redub stays.";
      lipBtn.onclick = async (ev) => {
        ev.stopPropagation();
        if (!confirm(`Lip sync this redub with PixVerse? About ${num(est)} credits (~${usd(creditUsd(est))}). It takes a few minutes.`)) return;
        lipBtn.disabled = true; lipBtn.textContent = "Starting…";
        try {
          const res = await api("POST", `${P()}/scenes/${s.id}/videos/${clip.id}/redubs/${r.id}/lipsync`);
          project.spent = res.spent; updateScene(res.scene); startPolling();
          toast(`Lip sync started (${credits(res.redub.credits)}, ~${usd(res.redub.usd)}). It plays automatically when ready.`, false, 6000);
        } catch (e) { toast(e.message, true, 10000); render(); }
      };
      div.append(lipBtn);
    }
    if (r?.kind === "lipsync" && r.ref) {
      div.title = `PixVerse lip sync of redub ${(clip.redubs || []).findIndex((x) => x.id === r.lipsync_of) + 1}, ` +
        `${r.used_voice_only ? "driven by the new voice alone" : "driven by the redub's sound"}; sound: the redub's mix. ` +
        `${r.width && r.height ? `${r.width}×${r.height}. ` : ""}Took ${r.seconds} s.`;
    }
    if (r?.kind !== "lipsync" && r) {
      const rep = r.report || {};
      const said = rep.words_from === "prompt" ? `Words from the prompt: ${rep.lines.map((l) => `“${l}”`).join(" ")}`
        : `Transcript: ${rep.text || ""}` + (rep.main_speaker ? `\nMain speaker: ${rep.main_speaker}` : "");
      div.title = `${said}\nVoice: ${r.voice_name || r.voice_id}\nSteps: ${rep.steps?.join(", ")}` +
        `\nEstimated ${num(r.estimate?.credits)} credits; used ${r.credits != null ? num(r.credits) : "unknown"}\nTook ${r.seconds} s`;
      const del = el("button", "link danger", "Delete");
      del.onclick = async (ev) => {
        ev.stopPropagation();
        if (!confirm("Delete this redub? (The clip goes back to its original sound if it was using it.)")) return;
        try { updateScene(await api("DELETE", `${P()}/scenes/${s.id}/videos/${clip.id}/redubs?id=${encodeURIComponent(r.id)}`)); }
        catch (e) { toast(e.message, true); }
      };
      div.append(del);
    }
    if (r?.kind === "lipsync") {
      const del = el("button", "link danger", r.status === "generating" ? "Stop" : "Delete");
      del.title = r.status === "generating" ? "Stop watching (PixVerse still finishes and charges)" : "Delete this lip-synced version";
      del.onclick = async (ev) => {
        ev.stopPropagation();
        if (!confirm(r.status === "generating" ? "Stop watching this lip sync? PixVerse still finishes and charges for it."
                                                : "Delete this lip-synced version?")) return;
        try { updateScene(await api("DELETE", `${P()}/scenes/${s.id}/videos/${clip.id}/redubs?id=${encodeURIComponent(r.id)}`)); }
        catch (e) { toast(e.message, true); }
      };
      div.append(del);
    }
    div.onclick = async () => {
      if (r && !r.ref) return;
      try { updateScene(await api("PATCH", `${P()}/scenes/${s.id}/videos/${clip.id}/redub`, { id: row.id })); }
      catch (e) { toast(e.message, true); }
    };
    box.append(div);
  }
}

const redub = { sceneId: null, clipId: null, transcribe: null, busy: false, estKey: "" };
async function updateRedubEstimate(s, clip) {
  const t = redub.transcribe;
  const key = `${s.id}|${clip.id}|${t}|${s.description}|${s.video_prompt}`;
  if (key === redub.estKey) return;
  redub.estKey = key;
  try {
    const e = await api("GET", `${P()}/scenes/${s.id}/videos/${clip.id}/redub/estimate?transcribe=${t == null ? "" : t}`);
    if (redub.estKey !== key) return;
    $("#rdTranscribe").checked = e.transcribe;
    $("#rdSpeakerLabel").hidden = !redub.hasSpeakers || !e.transcribe;
    $("#rdTranscribeText").textContent = e.lines.length
      ? `Transcribe anyway (the prompt has ${e.lines.length} line${e.lines.length === 1 ? "" : "s"} of dialogue; transcribing also separates speakers)`
      : "Transcribe the clip (no quoted dialogue in the prompts)";
    $("#redubEstimate").textContent = `estimated ${num(e.credits)} ElevenLabs credits (~${usd(e.usd)} at list price) for ${e.seconds} s: ` +
      e.steps.map((x) => ({ transcribe: "transcribe", isolate: "isolate voice", voice_change: "change voice" })[x]).join(", ");
  } catch (err) { $("#redubEstimate").textContent = err.message; }
}

async function runRedub() {
  const s = scene(openId);
  const clip = (s.videos || []).find((v) => v.id === s.video && v.ref);
  if (!clip) return;
  const body = { character: $("#rdCharacter").value, background: $("#rdBackground").value,
                 transcribe: $("#rdTranscribe").checked };
  if (body.transcribe && !$("#rdSpeakerLabel").hidden && $("#rdSpeaker").value) body.main_speaker = $("#rdSpeaker").value;
  redub.busy = true; render();
  $("#redubEstimate").textContent = "isolating, re-voicing and mixing… (usually under a minute)";
  try {
    const r = await api("POST", `${P()}/scenes/${s.id}/videos/${clip.id}/redub`, body);
    project.spent = r.spent;
    redub.busy = false; redub.estKey = "";
    updateScene(r.scene);
    const rd = r.redub;
    toast(`Redubbed as ${rd.character} in ${rd.seconds} s · ${rd.credits != null ? `${num(rd.credits)} credits used` : "credits used unknown"}` +
          ` (estimated ${num(rd.estimate.credits)}) · ~${usd(rd.usd)} · video total ~${usd(r.spent)}`, false, 8000);
    refreshVoiceBalance();
  } catch (e) {
    redub.busy = false; redub.estKey = ""; render(); toast(e.message, true, 12000);
    refreshProject(); refreshVoiceBalance();
  }
}

async function refreshVoiceBalance() {
  const b = $("#voiceBalance");
  if (!project?.has_voice_key) { b.textContent = ""; return; }
  try {
    const r = await api("GET", "/api/voices/balance");
    b.textContent = `ElevenLabs: ${num(r.left)} credits left`;
    b.title = `ElevenLabs ${r.tier || ""} plan: ${num(r.used)} of ${num(r.limit)} credits used this period` +
              (r.resets ? `, resets ${new Date(r.resets * 1000).toLocaleDateString()}` : "") + " (click to refresh)";
  } catch (e) { b.textContent = "ElevenLabs: balance unavailable"; b.title = e.message; }
}

// ---- cast editor
async function openCast() {
  $("#castModal").hidden = false;
  $("#castStatus").textContent = "loading voices…";
  let voices = [];
  try { voices = await loadVoices(); $("#castStatus").textContent = `${voices.length} voices on your ElevenLabs account`; }
  catch (e) { $("#castStatus").textContent = e.message; }
  const rows = $("#castRows"); rows.innerHTML = "";
  for (const c of project.cast || []) rows.append(castRow(c, voices));
  if (!rows.children.length) rows.append(castRow({}, voices));
}
function castRow(c, voices) {
  const row = el("div", "cast-row");
  row.dataset.face = c.face || "";

  // Face photo: click or drop an image; uploaded right away, saved with the cast.
  const face = el("button", "face-slot"); face.type = "button"; face.title = "Face photo of this character (click or drop an image)";
  const file = el("input"); file.type = "file"; file.accept = "image/*"; file.hidden = true;
  const showFace = () => {
    face.innerHTML = "";
    if (row.dataset.face) {
      const img = el("img"); img.src = media(row.dataset.face); face.append(img);
      const x = el("button", "x", "✕"); x.title = "Remove the face photo";
      x.onclick = (e) => { e.stopPropagation(); row.dataset.face = ""; showFace(); };
      face.append(x);
    } else face.append(el("span", null, "+ face"));
  };
  const upload = async (f) => {
    if (!f || !f.type.startsWith("image/")) return;
    face.innerHTML = ""; face.append(el("span", "spinner"));
    try {
      const fd = new FormData(); fd.append("file", f);
      row.dataset.face = (await api("POST", `${P()}/cast/face`, fd)).ref;
      row.querySelector(".cast-name").classList.remove("invalid");
    } catch (e) { toast(e.message, true); }
    showFace();
  };
  face.onclick = () => file.click();
  file.onchange = () => { upload(file.files[0]); file.value = ""; };
  face.ondragover = (e) => { if (e.dataTransfer.types.includes("Files")) { e.preventDefault(); face.classList.add("over"); } };
  face.ondragleave = () => face.classList.remove("over");
  face.ondrop = (e) => { e.preventDefault(); e.stopPropagation(); face.classList.remove("over"); upload(e.dataTransfer.files[0]); };
  showFace();

  const name = el("input", "cast-name"); name.placeholder = "Character name (e.g. Patient)"; name.value = c.name || "";
  name.oninput = () => name.classList.remove("invalid");
  const sel = el("select", "cast-voice");
  const blank = el("option", null, voices.length ? "No voice (choose one to redub)" : "No voices available"); blank.value = ""; sel.append(blank);
  for (const v of voices) {
    const tags = Object.values(v.labels || {}).slice(0, 3).join(", ");
    const o = el("option", null, `${v.name}${tags ? ` (${tags})` : ""}`); o.value = v.voice_id; o.dataset.name = v.name;
    o.dataset.preview = v.preview_url || ""; sel.append(o);
  }
  if (c.voice_id && ![...sel.options].some((o) => o.value === c.voice_id)) {
    const o = el("option", null, c.voice_name || c.voice_id); o.value = c.voice_id; o.dataset.name = c.voice_name || ""; sel.append(o);
  }
  sel.value = c.voice_id || "";
  sel.onchange = () => { sel.classList.remove("invalid"); name.classList.remove("invalid"); };
  const play = el("button", "ghost icon", "▶"); play.title = "Hear this voice's sample";
  play.onclick = () => {
    const url = sel.selectedOptions[0]?.dataset.preview;
    if (!url) { toast("No sample for this voice"); return; }
    (castRow.audio ||= new Audio()).src = url; castRow.audio.play().catch(() => {});
  };
  const x = el("button", "ghost icon", "✕"); x.title = "Remove"; x.onclick = () => row.remove();
  row.append(face, file, name, sel, play, x);
  return row;
}
async function saveCast() {
  const status = $("#castStatus");
  status.classList.remove("error");
  const rows = [...$("#castRows").children].map((row) => {
    const name = row.querySelector(".cast-name"), sel = row.querySelector(".cast-voice");
    name.classList.remove("invalid"); sel.classList.remove("invalid");
    return { row, name, sel, c: { name: name.value.trim(), voice_id: sel.value,
             voice_name: sel.selectedOptions[0]?.dataset.name || "", face: row.dataset.face || "" } };
  }).filter((r) => r.c.name || r.c.voice_id || r.c.face);
  // Point at what's missing, so Save never seems to do nothing.
  const bad = rows.filter((r) => !r.c.name || (!r.c.voice_id && !r.c.face));
  if (bad.length) {
    const first = bad[0];
    for (const r of bad) {
      if (!r.c.name) r.name.classList.add("invalid");
      else { r.sel.classList.add("invalid"); }
    }
    (first.c.name ? first.sel : first.name).focus();
    status.textContent = !first.c.name ? "Give this character a name (e.g. Patient) before saving"
                                       : "Add a face photo, a voice, or both for this character";
    status.classList.add("error");
    return;
  }
  const cast = rows.map((r) => r.c);
  const names = cast.map((c) => c.name.toLowerCase());
  if (new Set(names).size !== names.length) {
    status.textContent = "Two characters have the same name"; status.classList.add("error"); return;
  }
  try {
    project.cast = await api("PUT", `${P()}/cast`, { cast });
    $("#castModal").hidden = true; render();
    toast(`Cast saved: ${cast.map((c) => c.name).join(", ") || "nobody"}`);
  } catch (e) { status.textContent = e.message; status.classList.add("error"); }
}

// ------------------------------------------------------------------ likeness (Gemini)
const facedCast = () => (project.cast || []).filter((c) => c.face);

function renderLikeness(s) {
  const cast = facedCast();
  const row = $("#likenessRow");
  row.hidden = cast.length === 0 || (!s.seed && !previousClip(s));
  if (row.hidden) return;
  const sel = $("#likenessChar"), keep = sel.value;
  sel.innerHTML = "";
  for (const c of cast) { const o = el("option", null, c.name); o.value = c.name; sel.append(o); }
  const want = likeness.sceneId === s.id && keep ? keep : s.likeness_character || keep;
  sel.value = cast.some((c) => c.name === want) ? want : cast[0].name;
  likeness.sceneId = s.id;
  const btn = $("#fixLikeness");
  btn.disabled = !s.seed || busy.has(s.id) || !project.has_key;
  btn.title = !project.has_key ? "No Gemini key" : !s.seed ? "Needs a seed image first"
    : "Gemini redraws this character's face in the seed image to match their Cast face photo, keeping everything else (one Gemini image, about $0.08)";
  $("#autoLikeness").checked = localStorage.getItem("autoLikeness") === "1";
  $("#autoLikeness").closest("label").hidden = !previousClip(s);
}
const likeness = { sceneId: null };

async function fixLikeness(id = openId, character = $("#likenessChar").value) {
  const s = scene(id);
  if (!s?.seed || !character) return;
  busy.set(id, Date.now()); render();
  try {
    const r = await api("POST", `${P()}/scenes/${id}/likeness`, { character });
    project.spent = r.spent;
    busy.delete(id);
    updateScene(r.scene);
    const n = project.scenes.findIndex((x) => x.id === id) + 1;
    toast(`Scene ${n}: ${character}'s likeness fixed in ${r.seconds} s · ~${usd(r.cost?.usd)} · video total ~${usd(r.spent)}. ` +
          "The previous seed is still in the takes.", false, 7000);
  } catch (e) { busy.delete(id); render(); toast(e.message, true, 10000); }
}

async function refreshBalance() {
  const b = $("#balance");
  if (!project?.has_video_key) { b.textContent = ""; return; }
  try {
    const r = await api("GET", "/api/video/balance");
    b.textContent = `PixVerse: ${num(r.credits)} credits (~${usd(r.usd)})`;
    b.title = `Remaining PixVerse credits: ${num(r.credit_monthly)} monthly + ${num(r.credit_package)} package (click to refresh)`;
  } catch (e) { b.textContent = "PixVerse: balance unavailable"; b.title = e.message; }
}

function updateScene(s) {
  const i = project.scenes.findIndex((x) => x.id === s.id);
  if (i >= 0) project.scenes[i] = s;
  render();
}

const saveScene = debounced(async (id, patch) => {
  try {
    const s = await api("PATCH", `${P()}/scenes/${id}`, patch);
    Object.assign(scene(id) || {}, { title: s.title, description: s.description, seed_prompt: s.seed_prompt, video_prompt: s.video_prompt });
    render();
  } catch (e) { toast(e.message, true); }
});

async function generate() {
  const s = scene(openId);
  const prompt = $("#edPrompt").value.trim() || $("#edDesc").value.trim();
  if (!prompt) { toast("Write a prompt (or a description) first", true); return; }
  $("#edPrompt").value = s.seed_prompt = prompt;
  try { await makeSeed(s.id, prompt); } catch { /* makeSeed showed the error */ }
}

// Makes one scene's seed image. quiet: no toasts (Make all seeds reports once at the end).
// Returns the cost in USD, or throws.
async function makeSeed(id, prompt, quiet = false) {
  busy.set(id, Date.now());
  render();
  const fd = new FormData(); fd.append("prompt", prompt);
  try {
    const r = await api("POST", `${P()}/scenes/${id}/seed`, fd);
    project.spent = r.spent;
    project.spent_by = project.spent_by || {};
    project.spent_by.gemini = (project.spent_by.gemini || 0) + (r.cost?.usd || 0);
    busy.delete(id);
    updateScene(r.scene);
    const n = project.scenes.findIndex((x) => x.id === id) + 1;
    const c = r.cost || {};
    const price = c.usd != null ? `~${usd(c.usd)}` : "no price on file";
    if (!quiet) toast(`Scene ${n}: seed image ready in ${r.seconds} s · ${price} ` +
          `(${num(c.input_tokens)} in, ${num(c.image_tokens)} image tokens out) · video total ~${usd(r.spent)}`, false, 7000);
    return c.usd || 0;
  } catch (e) {
    busy.delete(id); render();
    if (!quiet) toast(e.message, true, 10000);
    // A failed request can still be billed; pick up the server's updated total.
    try { project.spent = (await api("GET", P())).spent; render(); } catch {}
    throw e;
  }
}

async function uploadRefs(files, id = openId) {
  for (const f of files) {
    if (!f.type.startsWith("image/")) continue;
    const fd = new FormData(); fd.append("file", f);
    try { updateScene(await api("POST", `${P()}/scenes/${id}/refs`, fd)); } catch (e) { toast(e.message, true); }
  }
}

async function linkRef(id, ref) {
  const s = scene(id);
  if (!s || s.refs.includes(ref)) return;
  if (s.seed === ref) { toast("That's this scene's own seed image", true); return; }
  try { updateScene(await api("POST", `${P()}/scenes/${id}/refs/link`, { ref })); } catch (e) { toast(e.message, true); }
}

// The clip to continue from: the previous scene's chosen clip, else its newest finished one.
function previousClip(s) {
  const i = project.scenes.findIndex((x) => x.id === s.id);
  if (i < 1) return null;
  const prev = project.scenes[i - 1];
  const done = (prev.videos || []).filter((v) => v.ref);
  const clip = done.find((v) => v.id === prev.video) || done[done.length - 1];
  return clip ? { n: i, scene: prev, clip } : null;
}

async function fromLastFrame(use, sourceScene, video) {
  const id = openId;
  const btn = use === "seed" ? $("#seedFromLast") : $("#refFromLast");
  btn.disabled = true;
  try {
    const r = await api("POST", `${P()}/scenes/${id}/lastframe`,
                        { use, source_scene: sourceScene || null, video: video || null });
    updateScene(r.scene);
    toast(use === "seed" ? `Seed image set to the last frame of scene ${r.from_scene}'s clip`
                         : `Added the last frame of scene ${r.from_scene}'s clip as a reference`);
    btn.disabled = false;
    if (use === "seed" && $("#autoLikeness").checked && !$("#likenessRow").hidden && $("#likenessChar").value)
      await fixLikeness(id, $("#likenessChar").value);
    return;
  } catch (e) { toast(e.message, true); }
  btn.disabled = false;
}

function toggleProjectImages() {
  const box = $("#projectImages");
  if (!box.hidden) { box.hidden = true; return; }
  box.innerHTML = "";
  const s = scene(openId);
  let any = false;
  project.scenes.forEach((other, i) => {
    const imgs = [...new Set([other.seed, ...other.refs].filter(Boolean))];
    for (const ref of imgs) {
      if (s.refs.includes(ref) || ref === s.seed) continue;  // already used here
      any = true;
      const th = el("div", "thumb"); const img = el("img"); img.src = media(ref); img.draggable = false; th.append(img);
      dragRef(th, ref);
      th.append(el("span", null, `${i + 1}${ref === other.seed ? " seed" : " ref"}`));
      th.title = `Scene ${i + 1}: ${other.title || ""}`;
      th.onclick = async () => { await linkRef(s.id, ref); box.hidden = true; };
      box.append(th);
    }
  });
  // The last frame of any other scene's clips (extracted when picked).
  project.scenes.forEach((other, i) => {
    if (other.id === s.id) return;
    for (const v of (other.videos || []).filter((v) => v.ref)) {
      any = true;
      const th = el("div", "thumb");
      const vid = el("video"); vid.src = media(v.ref) + "#t=600"; vid.muted = true; vid.preload = "metadata"; th.append(vid);
      th.append(el("span", null, `${i + 1} clip end${v.id === other.video ? "" : " (alt)"}`));
      th.title = `Last frame of scene ${i + 1}'s clip (${v.duration} s, ${v.quality})`;
      th.onclick = async () => { box.hidden = true; await fromLastFrame("ref", other.id, v.id); };
      box.append(th);
    }
  });
  if (!any) box.append(el("span", "hint", "No other images in this video yet."));
  box.hidden = false;
}

function lightbox(src, caption, download) {
  const lb = $("#lightbox");
  lb.querySelector("img").src = src;
  lb.querySelector(".lb-caption").textContent = caption || "";
  const dl = lb.querySelector(".lb-download");
  dl.hidden = !download;
  if (download) dl.href = download;
  lb.hidden = false;
}
// A file name for a scene's image: <video>_scene02_<title>.png
function imageDownload(s, ref, what = "") {
  const n = String(project.scenes.indexOf(s) + 1).padStart(2, "0");
  const title = (s.title || "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "").slice(0, 40);
  const name = `${project.slug}_scene${n}${title ? `_${title}` : ""}${what}`;
  return `${media(ref)}?download=${encodeURIComponent(name)}`;
}

// ------------------------------------------------------------------ writing with Lumen
let draft = null;  // the draft on screen: {title, logline, style, characters, script, scenes}, each scene with .on
function openWrite() {
  const sel = $("#wrScenes");
  if (!sel.options.length) {
    sel.append(Object.assign(el("option", null, "Lumen chooses"), { value: 0 }));
    for (let n = 2; n <= 12; n++) sel.append(Object.assign(el("option", null, String(n)), { value: n }));
  }
  const sc = project.script;
  $("#wrTopic").value = sc?.topic || "";
  $("#wrNotes").value = sc?.notes || "";
  sel.value = sc?.scenes || 0;
  $("#wrSeconds").value = [5, 8, 10].includes(sc?.seconds) ? sc.seconds : 5;
  $("#wrModel").textContent = `· a script and scenes from a topic (${project.lumen_model}, about a cent a draft)`;
  $("#wrStatus").textContent = project.has_lumen_key ? "" : "No Lumen key: add storyBoard/lumen_key.txt";
  $("#wrGo").disabled = !project.has_lumen_key;
  showDraft(sc?.draft);
  $("#writeModal").hidden = false;
  if (!sc) $("#wrTopic").focus();
}
function closeWrite() { if (!$("#wrGo").dataset.busy) $("#writeModal").hidden = true; }
function showDraft(d) {
  draft = d ? { ...d, scenes: d.scenes.map((x) => ({ ...x, on: true })) } : null;
  $("#wrResult").hidden = !draft;
  if (!draft) return;
  $("#wrTitle").textContent = draft.title || "Draft";
  $("#wrLogline").textContent = draft.logline || "";
  $("#wrStyleLine").hidden = !draft.style;
  $("#wrStyle").textContent = draft.style;
  $("#wrUseStyle").checked = !!draft.style && !(project.style || "").trim();
  $("#wrScript").textContent = draft.script || "(no script text)";
  $("#wrRevise").value = "";
  const list = $("#wrScenesList"); list.innerHTML = "";
  draft.scenes.forEach((x, i) => {
    const row = el("div", "wr-scene");
    const numCell = el("label", "num");
    const on = Object.assign(el("input"), { type: "checkbox", checked: true, title: "Add this scene" });
    on.onchange = () => { x.on = on.checked; row.classList.toggle("off", !x.on); renderApply(); };
    numCell.append(on, document.createTextNode(`Scene ${i + 1}`));
    const f = el("div", "fields");
    const field = (key, tag, label, rows) => {
      const inp = el(tag, key === "title" ? "t" : null);
      if (rows) inp.rows = rows;
      inp.value = x[key];
      inp.oninput = () => (x[key] = inp.value);
      if (!label) return inp;
      const l = el("label", null, label); l.append(inp); return l;
    };
    const more = el("details");
    more.append(el("summary", null, "Seed and video prompts"),
      field("seed_prompt", "textarea", "Seed prompt (the first frame)", 4),
      field("video_prompt", "textarea", "Video prompt (what happens in the clip)", 3));
    f.append(field("title", "input"), field("description", "textarea", null, 2), more);
    row.append(numCell, f);
    list.append(row);
  });
  renderApply();
}
function renderApply() {
  const n = draft ? draft.scenes.filter((x) => x.on).length : 0;
  $("#wrApply").textContent = `Add ${n} scene${n === 1 ? "" : "s"} to the board`;
  $("#wrApply").disabled = !n;
}
async function writeScript(revise = "") {
  const topic = $("#wrTopic").value.trim();
  if (!topic) { toast("Give a topic first", true); $("#wrTopic").focus(); return; }
  const go = $("#wrGo"), rev = $("#wrReviseGo");
  go.dataset.busy = 1; go.disabled = rev.disabled = $("#wrApply").disabled = true;
  const t0 = Date.now();
  const tick = () => ($("#wrStatus").textContent = `Lumen is ${revise ? "revising" : "writing"}… ${Math.round((Date.now() - t0) / 1000)} s`);
  tick(); const timer = setInterval(tick, 1000);
  try {
    const r = await api("POST", `${P()}/write`, {
      topic, notes: $("#wrNotes").value, scenes: +$("#wrScenes").value, seconds: +$("#wrSeconds").value, revise });
    project.script = r.script; project.spent = r.spent;
    project.spent_by = project.spent_by || {};
    project.spent_by.lumen = (project.spent_by.lumen || 0) + (r.script.usage.usd || 0);
    showDraft(r.script.draft);
    const u = r.script.usage;
    $("#wrStatus").textContent = `${r.script.draft.scenes.length} scenes in ${r.script.seconds_taken} s · ` +
      `${num(u.input_tokens)} in, ${num(u.output_tokens)} out · ~${usd(u.usd)}`;
    render();
  } catch (e) {
    $("#wrStatus").textContent = ""; toast(e.message, true, 10000);
    try { project.spent = (await api("GET", P())).spent; render(); } catch {}
  } finally {
    clearInterval(timer); delete go.dataset.busy;
    go.disabled = rev.disabled = false; renderApply();
  }
}
async function applyDraft() {
  const scenes = draft.scenes.filter((x) => x.on).map(({ title, description, seed_prompt, video_prompt }) =>
    ({ title, description, seed_prompt, video_prompt }));
  const body = { scenes };
  if (draft.style && $("#wrUseStyle").checked) body.style = draft.style;
  try {
    const r = await api("POST", `${P()}/write/apply`, body);
    project = r.project;
    $("#projStyle").value = project.style || "";
    $("#writeModal").hidden = true;
    render();
    toast(`Added ${r.added.length} scene${r.added.length === 1 ? "" : "s"} with their seed and video prompts. ` +
          "Click “Make seeds” to draw their first frames, or open a scene to edit it first.", false, 9000);
  } catch (e) { toast(e.message, true); }
}

// ------------------------------------------------------------------ make all seeds
const seedsWanted = () => project.scenes.filter((s) => !s.seed && !busy.has(s.id) && (s.seed_prompt || "").trim());
function renderSeedsButton() {
  const b = $("#seedsAll"), n = seedsWanted().length;
  if (b.dataset.busy) return;
  b.hidden = !n || !project.has_key;
  b.textContent = `Make ${n} seed${n === 1 ? "" : "s"}`;
  b.title = `Draw the first frame of each scene that has a seed prompt but no seed image (Gemini, about ${usd(project.seed_usd)} each)`;
}
async function makeAllSeeds() {
  const todo = seedsWanted();
  if (!todo.length) return;
  const each = project.seed_usd;
  if (!confirm(`Make seed images for ${todo.length} scene${todo.length === 1 ? "" : "s"} with Gemini?\n\n` +
               `About ${usd(each)} each, so about ${usd(each * todo.length)} in all.`)) return;
  const b = $("#seedsAll");
  b.dataset.busy = 1; b.disabled = true;
  let done = 0, cost = 0; const failed = [];
  const show = () => { b.innerHTML = ""; b.append(el("span", "spinner"), document.createTextNode(` Seeds ${done}/${todo.length}`)); };
  show();
  const queue = [...todo];
  const worker = async () => {
    for (let s; (s = queue.shift());) {
      try { const c = await makeSeed(s.id, s.seed_prompt.trim(), true); cost += c; }
      catch (e) { failed.push(`scene ${project.scenes.findIndex((x) => x.id === s.id) + 1}: ${e.message}`); }
      done++; show();
    }
  };
  await Promise.all([worker(), worker(), worker()]);  // three at a time
  delete b.dataset.busy; b.disabled = false; renderSeedsButton();
  const ok = todo.length - failed.length;
  toast(`${ok} seed image${ok === 1 ? "" : "s"} made · ~${usd(cost)} · video total ~${usd(project.spent)}` +
        (failed.length ? `. Failed: ${failed.join("; ")}` : ""), failed.length > 0, failed.length ? 15000 : 7000);
}

// ------------------------------------------------------------------ wiring
$("#projectPick").onchange = (e) => openProject(e.target.value);
$("#newProject").onclick = newProject;
$("#deleteProject").onclick = deleteProject;
$("#stitch").onclick = stitchVideo;
$("#spent").onclick = showCosts;
$("#costsClose").onclick = closeCosts;
$("#costsModal").onclick = (e) => { if (e.target.id === "costsModal") closeCosts(); };
$("#castBtn").onclick = openCast;
$("#musicBtn").onclick = openMusic;
$("#writeBtn").onclick = openWrite;
$("#writeClose").onclick = closeWrite;
$("#writeModal").onclick = (e) => { if (e.target.id === "writeModal") closeWrite(); };
$("#wrGo").onclick = () => writeScript();
$("#wrReviseGo").onclick = () => {
  const r = $("#wrRevise").value.trim();
  if (!r) { toast("Say what to change first", true); $("#wrRevise").focus(); return; }
  writeScript(r);
};
$("#wrRevise").onkeydown = (e) => { if (e.key === "Enter") $("#wrReviseGo").click(); };
$("#wrApply").onclick = applyDraft;
$("#seedsAll").onclick = makeAllSeeds;
$("#musicClose").onclick = closeMusic;
$("#musicModal").onclick = (e) => { if (e.target.id === "musicModal") closeMusic(); };
$("#musicPick").onclick = () => $("#musicFile").click();
$("#musicFile").onchange = (e) => { uploadMusic(e.target.files[0]); e.target.value = ""; };
$("#musicRemove").onclick = async () => {
  if (!confirm(`Remove ${project.music.name}? (The file is moved to the project's trash folder; stitched videos keep their music.)`)) return;
  try { await api("DELETE", `${P()}/music`); delete project.music; } catch (e) { toast(e.message, true); }
  renderMusic();
};
{
  const drop = $("#musicDrop");
  drop.ondragover = (e) => { if (e.dataTransfer.types.includes("Files")) { e.preventDefault(); drop.classList.add("over"); } };
  drop.ondragleave = () => drop.classList.remove("over");
  drop.ondrop = (e) => { e.preventDefault(); e.stopPropagation(); drop.classList.remove("over"); uploadMusic(e.dataTransfer.files[0]); };
}
$("#musicEnabled").onchange = (e) => saveMusic({ enabled: e.target.checked });
$("#musicVolume").oninput = (e) => ($("#musicVolumeLabel").textContent = `${e.target.value}%`);
$("#musicVolume").onchange = (e) => saveMusic({ volume: Number(e.target.value) / 100 });
$("#musicDuck").onchange = (e) => saveMusic({ duck: e.target.checked });
$("#musicLoop").onchange = (e) => saveMusic({ loop: e.target.checked });
$("#musicStart").onchange = (e) => saveMusic({ start: Number(e.target.value) || 0 });
$("#musicFadeIn").onchange = (e) => saveMusic({ fade_in: Number(e.target.value) || 0 });
$("#musicFadeOut").onchange = (e) => saveMusic({ fade_out: Number(e.target.value) || 0 });
$("#musicPlayer").onplay = () => { const m = project.music; if (m?.start && $("#musicPlayer").currentTime < m.start) $("#musicPlayer").currentTime = m.start; };
$("#redubOpenCast").onclick = openCast;
$("#castAdd").onclick = async () => $("#castRows").append(castRow({}, voiceList || []));
$("#castSave").onclick = saveCast;
$("#castClose").onclick = () => ($("#castModal").hidden = true);
$("#castModal").onclick = (e) => { if (e.target.id === "castModal") $("#castModal").hidden = true; };
$("#redubBtn").onclick = runRedub;
$("#fixLikeness").onclick = () => fixLikeness();
$("#autoLikeness").onchange = (e) => localStorage.setItem("autoLikeness", e.target.checked ? "1" : "0");
$("#rdTranscribe").onchange = (e) => { redub.transcribe = e.target.checked; const s = scene(openId);
  const c = s && (s.videos || []).find((v) => v.id === s.video && v.ref); if (c) updateRedubEstimate(s, c); };
$("#voiceBalance").onclick = refreshVoiceBalance;
$("#transition").onchange = stitchChoice;
$("#fadeLength").onchange = stitchChoice;
$("#matchFirst").onchange = stitchChoice;
loadStitchChoice();
$("#showExports").onclick = () => showExports();
$("#exportsClose").onclick = closeExports;
$("#exportsModal").onclick = (e) => { if (e.target.id === "exportsModal") closeExports(); };
$("#firstProject").onclick = newProject;
$("#projTitle").oninput = (e) => saveProject({ title: e.target.value });
$("#projStyle").oninput = (e) => saveProject({ style: e.target.value });
$("#projAspect").onchange = (e) => saveProject({ aspect: e.target.value });

$("#edClose").onclick = closeEditor;
$("#edTitle").oninput = (e) => saveScene(openId, { title: e.target.value });
$("#edDesc").oninput = (e) => saveScene(openId, { description: e.target.value });
$("#edPrompt").oninput = (e) => saveScene(openId, { seed_prompt: e.target.value });
$("#useDesc").onclick = () => { $("#edPrompt").value = $("#edDesc").value; saveScene(openId, { seed_prompt: $("#edDesc").value }); };
$("#generate").onclick = generate;
$("#generateVideo").onclick = generateVideo;
$("#edVideoPrompt").oninput = (e) => saveScene(openId, { video_prompt: e.target.value });
$("#useDescVideo").onclick = () => { $("#edVideoPrompt").value = $("#edDesc").value; saveScene(openId, { video_prompt: $("#edDesc").value }); };
$("#vModel").onchange = () => { fillDurations(); updateEstimate(); };
for (const id of ["#vDuration", "#vQuality", "#vAudio"]) $(id).onchange = updateEstimate;
$("#balance").onclick = refreshBalance;
$("#addUpload").onclick = () => $("#fileInput").click();
$("#fileInput").onchange = (e) => { uploadRefs([...e.target.files]); e.target.value = ""; };
$("#addFromProject").onclick = toggleProjectImages;
$("#seedFromLast").onclick = () => fromLastFrame("seed");
$("#refFromLast").onclick = () => fromLastFrame("ref");
$("#addAfter").onclick = () => addScene(openId);
$("#deleteScene").onclick = async () => {
  const s = scene(openId);
  if (!confirm(`Delete scene ${project.scenes.indexOf(s) + 1}${s.title ? ` "${s.title}"` : ""}? (Its files go to the project's trash folder.)`)) return;
  await api("DELETE", `${P()}/scenes/${s.id}`);
  project.scenes = project.scenes.filter((x) => x.id !== s.id);
  closeEditor(); render();
};

// The whole editor panel is a drop zone for the open scene's reference images.
const editor = $("#editor"), refBox = $("#edRefs");
editor.addEventListener("dragover", (e) => {
  if (!openId || !isImageDrag(e)) return;
  e.preventDefault(); e.dataTransfer.dropEffect = "copy";
  editor.classList.add("drop-target"); refBox.classList.add("over");
});
editor.addEventListener("dragleave", (e) => {
  if (!editor.contains(e.relatedTarget)) { editor.classList.remove("drop-target"); refBox.classList.remove("over"); }
});
editor.addEventListener("drop", (e) => {
  if (!openId) return;
  e.preventDefault();
  editor.classList.remove("drop-target"); refBox.classList.remove("over");
  dropImages(e, openId);
});
// A file dropped anywhere else would make the browser open it and leave the board: ignore it.
window.addEventListener("dragover", (e) => { if (e.dataTransfer.types.includes("Files")) e.preventDefault(); });
window.addEventListener("drop", (e) => { if (e.dataTransfer.types.includes("Files")) e.preventDefault(); });
document.addEventListener("paste", (e) => {
  if (!openId) return;
  const files = [...e.clipboardData.files].filter((f) => f.type.startsWith("image/"));
  if (files.length) { e.preventDefault(); uploadRefs(files); }
});
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (!$("#lightbox").hidden) $("#lightbox").hidden = true;
  else if (!$("#exportsModal").hidden) closeExports();
  else if (!$("#castModal").hidden) $("#castModal").hidden = true;
  else if (!$("#musicModal").hidden) closeMusic();
  else if (!$("#writeModal").hidden) closeWrite();
  else if (!$("#costsModal").hidden) closeCosts();
  else if (openId) closeEditor();
});
$("#lightbox").onclick = () => ($("#lightbox").hidden = true);
$("#lightbox .lb-download").onclick = (e) => e.stopPropagation();

api("GET", "/api/video/options").then((o) => { vopts = o; fillVideoOptions(); }).catch(() => {})
  .finally(() => loadProjects().catch((e) => toast(e.message, true)));
// Tells the server this page is open (./run.sh --app stops the server when the window closes).
try { new EventSource("/api/app/live"); } catch (e) { /* not needed outside app mode */ }
