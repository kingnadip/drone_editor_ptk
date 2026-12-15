import { uid } from './model.js';

const FORMAT = 'drone-video-compiler-template';
const VERSION = 1;
const clone = value => JSON.parse(JSON.stringify(value));

/** Export the complete editable composition (timing, tracks, keyframes, transitions,
 * effects, shapes and text) while keeping source media out of the template package. */
export function buildTemplate(project) {
  if (!project || !Array.isArray(project.clips) || !Array.isArray(project.tracks)) {
    throw new Error('Proyek belum siap untuk diekspor sebagai template.');
  }
  const media = project.media || [];
  const usedIds = [...new Set(project.clips.map(c => c.media_id).filter(Boolean))];
  const usedMedia = usedIds.map(id => media.find(m => m.id === id)).filter(Boolean);
  const slots = new Map(usedMedia.map((m, i) => [m.id, { slot: i, kind: m.kind, name: m.name || `Media ${i + 1}` }]));
  const clips = project.clips.map(clip => {
    const copy = clone(clip);
    if (copy.media_id) {
      const source = slots.get(copy.media_id);
      if (!source) throw new Error(`Media ${copy.media_id} tidak ditemukan saat membuat template.`);
      copy.media_slot = source.slot;
      copy.media_kind = source.kind;
      delete copy.media_id;
    }
    return copy;
  });
  return {
    format: FORMAT, version: VERSION, exported_at: new Date().toISOString(),
    name: `${project.name || 'Video'} · Template`,
    settings: clone(project.settings || {}), export: clone(project.export || {}),
    tracks: clone(project.tracks), clips,
    media_slots: [...slots.values()],
    notes: 'Media sumber tidak disertakan. Saat impor, pilih media pada Media Bin sesuai urutan slot.'
  };
}

export function applyTemplate(project, template) {
  if (!template || template.format !== FORMAT || template.version !== VERSION) {
    throw new Error('Format/versi template tidak didukung.');
  }
  if (!Array.isArray(template.tracks) || !Array.isArray(template.clips) || !Array.isArray(template.media_slots)) {
    throw new Error('Template tidak lengkap: tracks, clips, atau media_slots tidak tersedia.');
  }
  const media = project.media || [];
  const missing = template.media_slots.filter((slot, i) => {
    const candidate = media[slot.slot ?? i];
    return !candidate || (slot.kind && candidate.kind !== slot.kind);
  });
  if (missing.length) {
    const detail = missing.map(x => `${x.name || `slot ${x.slot + 1}`} (${x.kind || 'media'})`).join(', ');
    throw new Error(`Media untuk template belum tersedia/urutannya tidak cocok: ${detail}. Impor media terlebih dahulu ke Media Bin dengan urutan slot yang sama.`);
  }
  const trackMap = new Map();
  const tracks = template.tracks.map((track, index) => {
    const compatible = project.tracks.find(t => t.kind === track.kind && ![...trackMap.values()].includes(t.id));
    const id = compatible?.id || uid('tr');
    trackMap.set(track.id, id);
    return { ...clone(track), id };
  });
  const clips = template.clips.map(source => {
    const clip = clone(source);
    clip.id = uid('c');
    if (!trackMap.has(clip.track)) throw new Error(`Track ${clip.track} tidak ditemukan dalam template.`);
    clip.track = trackMap.get(clip.track);
    if (clip.media_slot !== undefined) {
      const item = media[clip.media_slot];
      if (!item) throw new Error(`Slot media ${clip.media_slot + 1} tidak tersedia.`);
      clip.media_id = item.id;
      delete clip.media_slot;
      delete clip.media_kind;
    }
    return clip;
  });
  const settings = { ...project.settings, ...clone(template.settings || {}) };
  delete settings.daily_snapshot;
  delete settings.continuity;
  return { ...project, name: project.name, settings, export: { ...project.export, ...clone(template.export || {}) }, tracks, clips };
}

export function downloadTemplate(project) {
  const data = buildTemplate(project);
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = `${String(data.name).replace(/[\\/:*?"<>|]+/g, '_')}.dvctemplate.json`;
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1500);
  return data;
}
