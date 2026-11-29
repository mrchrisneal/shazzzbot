// Pure helpers for the top bar: the activity line's words (live, the stage comes from previewactivity.py; in the
// demo, from the mirrored schedule) and how playback moves through the sample profiles.
export function names(files) {
  return files.map((f) => f.replace(/\.png$/, "").replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase()));
}

export function activityText(a) {
  const which = a.of > 1 ? " " + a.n + " of " + a.of : "";
  const list = (a.targets || []).join(", ");
  switch (a.stage) {
    case "render": return list ? "Rendering image: " + list + "..." : "Rendering embeds...";
    case "upload": return list ? "Uploading image: " + list + "..." : "Uploading images...";
    case "edit": return "Editing message" + which + "...";
    case "send": return "Sending message" + which + "...";
    default: return "Working...";
  }
}

// One playback move. Cycling walks the profiles; otherwise the profile stays and its variety step moves.
export function advance(pos, delta, count, cycling) {
  if (cycling) return { index: (pos.index + delta + count) % count, step: 0 };
  return { index: pos.index, step: Math.max(0, pos.step + delta) };
}

export function profileLabel(name, step) {
  return step ? name + " #" + (step + 1) : name;
}

export function frameIndex(index, step, steps) {
  if (!Number.isInteger(steps) || steps < 1) throw new Error("Demo steps are invalid");
  return index * steps + Math.min(Math.max(0, step), steps - 1);
}

export function profileSteps(frames, snapshots) {
  const steps = snapshots.steps;
  const names = snapshots.names;
  if (!Number.isInteger(steps) || steps < 3 || !Array.isArray(names) || !names.length
    || frames && (frames.steps !== steps || JSON.stringify(frames.names) !== JSON.stringify(names))
    || !["helper", "nohelper"].every((key) => snapshots.sets[key]?.length === steps * names.length
      && (!frames || frames.sets[key]?.frames?.length === steps * names.length)))
    throw new Error("Demo profiles are invalid; reload the editor");
  return steps;
}

export function chooseProfile(index) {
  return { index, step: 0, cycling: false, useLive: false };
}

export function storedFrame(frames, snapshots, index, step, steps, upload = true, cached = new Map()) {
  const at = frameIndex(index, step, steps);
  const frame = structuredClone(frames[at]);
  if (!upload) for (const messages of Object.values(frame)) for (const item of messages.flat()) {
    if (cached.has(item.name)) delete item.file;
  }
  return { frame, timing: structuredClone(snapshots[at].timing) };
}

export function usePrebuilt({ live, text, baseline, step, steps, prebuilt = true }) {
  return prebuilt && !live && text === baseline && step < steps;
}

export function playbackDeadlines(messages) {
  const first = (values) => Math.min(Infinity, ...values.filter(Number.isFinite));
  const uploads = messages.flatMap((message) => message.images.slice(0, 1));
  return { nextEdit: first([...messages.map((message) => message.edit_at), ...uploads]), nextImage: first(uploads) };
}

export async function presentProfile(options) {
  const stored = usePrebuilt(options);
  await options.feed(options.live ? 0 : Math.max(0, options.step - options.steps + 1));
  if (!options.current()) return;
  options.prepared();
  if (stored) options.show();
  else await options.render();
}
