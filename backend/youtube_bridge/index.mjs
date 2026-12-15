import { Innertube, UniversalCache } from 'youtubei.js';

const input = JSON.parse(await readStdin());
const HARD_CAP = 50000; // safety ceiling, not the old 100-result UI cap
const wanted = Number(input.max_scan || 0);
const stopAt = wanted > 0 ? Math.min(wanted, HARD_CAP) : HARD_CAP;

function readStdin() {
  return new Promise((resolve, reject) => {
    let data = '';
    process.stdin.setEncoding('utf8');
    process.stdin.on('data', chunk => { data += chunk; if (data.length > 2_000_000) reject(new Error('Input JSON too large')); });
    process.stdin.on('end', () => resolve(data));
    process.stdin.on('error', reject);
  });
}

function textOf(value) {
  if (value == null) return '';
  if (typeof value === 'string' || typeof value === 'number') return String(value);
  if (typeof value.text === 'string') return value.text;
  try { return value.toString(); } catch { return ''; }
}

function deepFindChannelId(value, depth = 0, seen = new Set()) {
  if (!value || depth > 8) return '';
  if (typeof value === 'string') return /^UC[A-Za-z0-9_-]{22}$/.test(value) ? value : '';
  if (typeof value !== 'object' || seen.has(value)) return '';
  seen.add(value);
  if (Array.isArray(value)) {
    for (const item of value) { const hit = deepFindChannelId(item, depth + 1, seen); if (hit) return hit; }
    return '';
  }
  for (const [key, item] of Object.entries(value)) {
    if (key === 'browseId' && typeof item === 'string' && /^UC[A-Za-z0-9_-]{22}$/.test(item)) return item;
    const hit = deepFindChannelId(item, depth + 1, seen); if (hit) return hit;
  }
  return '';
}

function toVideo(item, fallbackChannel = '') {
  const id = String(item?.id || item?.video_id || item?.videoId || '').trim();
  if (!/^[A-Za-z0-9_-]{11}$/.test(id)) return null;
  const author = item?.author;
  const title = textOf(item?.title) || '(judul tidak tersedia)';
  const channelTitle = textOf(author?.name || author || item?.channel?.name || fallbackChannel);
  const channelId = String(author?.id || item?.channel_id || item?.channel?.id || '');
  const duration = item?.duration?.seconds ?? item?.duration_seconds ?? item?.duration ?? null;
  const liveNow = Boolean(item?.is_live || item?.live_now);
  const upcoming = Boolean(item?.is_upcoming);
  const published = item?.published_at || item?.publishedAt || item?.timestamp || null;
  const publishedText = textOf(item?.published || item?.published_text || '');
  const thumb = item?.thumbnails?.[0]?.url || item?.thumbnail?.[0]?.url || '';
  return {
    id, video_id: id, title, description: textOf(item?.description), channel: channelTitle,
    uploader: channelTitle, channel_title: channelTitle, channel_id: channelId,
    channel_url: channelId.startsWith('UC') ? `https://www.youtube.com/channel/${channelId}` : '',
    published_at: typeof published === 'string' ? published : null,
    timestamp: typeof published === 'number' ? published : null,
    published_text: publishedText,
    duration: Number.isFinite(Number(duration)) ? Number(duration) : null,
    duration_seconds: Number.isFinite(Number(duration)) ? Number(duration) : null,
    is_live: liveNow, is_live_now: liveNow, is_upcoming: upcoming, is_live_archive: false,
    live_status: liveNow ? 'is_live' : upcoming ? 'is_upcoming' : 'not_live',
    url: `https://www.youtube.com/watch?v=${id}`, watch_url: `https://www.youtube.com/watch?v=${id}`,
    thumbnail: String(thumb || ''), thumbnail_url: String(thumb || '')
  };
}

function channelRootUrl(raw) {
  const url = new URL(String(raw || ''));
  const tabs = new Set(['videos','streams','live','shorts','playlists','featured','about','community']);
  const parts = url.pathname.split('/').filter(Boolean);
  if (parts.length && tabs.has(parts.at(-1).toLowerCase())) parts.pop();
  url.pathname = '/' + parts.join('/');
  url.search = ''; url.hash = '';
  return url.toString();
}

async function resolveChannel(_yt, url, explicitId) {
  if (explicitId && /^UC[A-Za-z0-9_-]{22}$/.test(explicitId)) return explicitId;
  const match = String(url || '').match(/\/channel\/(UC[A-Za-z0-9_-]{22})/);
  if (match) return match[1];
  // Avoid the unstable internal navigation resolver on anonymous sessions.
  // Resolve the public channel page instead; this does not use cookies or auth.
  const rootUrl = channelRootUrl(url);
  const response = await fetch(rootUrl, {
    headers: {
      'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36',
      'accept-language': 'id-ID,id;q=0.9,en;q=0.8'
    },
    signal: AbortSignal.timeout(12000)
  });
  if (!response.ok) throw new Error(`Halaman channel publik HTTP ${response.status}; resolve_url internal tidak dipakai.`);
  const html = (await response.text()).slice(0, 4_000_000);
  const patterns = [
    /"externalId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"/,
    /"channelId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"/,
    /"browseId"\s*:\s*"(UC[A-Za-z0-9_-]{22})"/,
    /channel_id=(UC[A-Za-z0-9_-]{22})/
  ];
  for (const pattern of patterns) {
    const found = html.match(pattern);
    if (found) return found[1];
  }
  throw new Error('ID channel tidak ditemukan pada halaman publik. Coba URL /channel/UC... atau periksa apakah channel dapat diakses publik.');
}

async function collect(feed, channelTitle = '', maxItems = stopAt, startIndex = 1) {
  const items = [];
  const seen = new Set();
  const warnings = [];
  const offset = Math.max(0, Number(startIndex || 1) - 1);
  let skipped = 0;
  let pageEntriesSeen = 0;
  let pages = 0;
  while (feed && pages < 2000 && items.length < maxItems) {
    pages += 1;
    const rows = Array.from(feed.videos || []);
    for (const row of rows) {
      if (skipped < offset) { skipped += 1; continue; }
      pageEntriesSeen += 1;
      const item = toVideo(row, channelTitle);
      if (item && !seen.has(item.video_id)) { seen.add(item.video_id); items.push(item); }
      if (items.length >= maxItems) break;
    }
    if (!feed.has_continuation || items.length >= maxItems) break;
    try {
      feed = await feed.getContinuation();
    } catch (error) {
      // Keep already retrieved pages. A transient continuation error must not
      // discard useful metadata from the first page and trigger a full retry.
      warnings.push(`Continuation berhenti setelah ${pages} halaman: ${String(error?.message || error).slice(0, 300)}`);
      break;
    }
    if (pages % 6 === 0) await new Promise(resolve => setTimeout(resolve, 350));
  }
  const reachedEnd = !feed?.has_continuation;
  return { items, pages, warnings, reached_end: reachedEnd,
    page_entries_seen: pageEntriesSeen,
    next_start_index: Math.max(1, Number(startIndex || 1)) + pageEntriesSeen,
    page_has_more: !reachedEnd,
    pagination_supported: true,
    safety_cap_reached: items.length >= HARD_CAP };
}

try {
  const yt = await Innertube.create({
    lang: 'id', location: 'ID', generate_session_locally: true,
    enable_session_cache: true, retrieve_player: false, fast_fail: false,
    cache: new UniversalCache(true)
  });
  const scope = String(input.scope || 'auto');
  let feed = null;
  let channelTitle = '';
  if (scope === 'search') {
    const query = String(input.query || '').trim();
    const nodes = Array.isArray(input.node_keywords) ? input.node_keywords.map(String).map(x => x.trim()).filter(Boolean) : [];
    const offset = nodes.length ? Math.max(0, Number(input.node_keyword_offset || 0)) % nodes.length : 0;
    const queries = query ? [query] : [];
    const selectedNodes = nodes.length
      ? Array.from({ length: Math.min(20, nodes.length) }, (_, i) => nodes[(offset + i) % nodes.length])
      : [];
    for (const nodeName of selectedNodes) {
      queries.push(`drone ${nodeName}`, `live ${nodeName}`);
    }
    if (!queries.length) queries.push('drone aerial');
    const merged = new Map();
    let pages = 0;
    const perQueryBudget = Math.max(1, Math.min(5000, Math.floor(stopAt / Math.max(1, queries.length))));
    for (let index = 0; index < queries.length && merged.size < stopAt; index += 1) {
      const searchFeed = await yt.search(queries[index], { type: 'video' });
      const batch = await collect(searchFeed, '', Math.min(perQueryBudget, stopAt - merged.size), input.start_index || 1);
      pages += batch.pages;
      for (const item of batch.items) if (!merged.has(item.video_id)) merged.set(item.video_id, item);
      if (index + 1 < queries.length) await new Promise(resolve => setTimeout(resolve, 650));
    }
    const items = Array.from(merged.values()).slice(0, stopAt);
    console.log(JSON.stringify({ engine: 'youtubei.js/InnerTube', items, channel_title: '', pages,
      warnings: [], reached_end: items.length < stopAt, pagination_supported: true,
      page_start_index: Math.max(1, Number(input.start_index || 1)),
      page_entries_seen: items.length,
      next_start_index: Math.max(1, Number(input.start_index || 1)) + items.length,
      page_has_more: items.length >= stopAt,
      safety_cap_reached: items.length >= HARD_CAP }));
    process.exit(0);
  } else if (scope === 'playlist') {
    const playlistId = String(input.token || new URL(input.source_url).searchParams.get('list') || '');
    if (!playlistId) throw new Error('Playlist ID tidak ditemukan.');
    feed = await yt.getPlaylist(playlistId);
    channelTitle = textOf(feed?.author?.name || feed?.author || '');
  } else if (scope === 'channel' || scope === 'streams') {
    const channelId = await resolveChannel(yt, input.source_url, input.channel_id);
    let channel = await yt.getChannel(channelId);
    channelTitle = textOf(channel.title);
    feed = scope === 'streams' ? await channel.getLiveStreams() : await channel.getVideos();
  } else if (scope === 'video') {
    const videoId = String(input.token || '');
    const info = await yt.getBasicInfo(videoId);
    const item = toVideo(info.basic_info || info);
    console.log(JSON.stringify({ engine: 'youtubei.js/InnerTube', items: item ? [item] : [], channel_title: '', pages: 1, reached_end: true }));
    process.exit(0);
  } else {
    throw new Error(`Jenis sumber tidak didukung oleh fallback InnerTube: ${scope}`);
  }
  const result = await collect(feed, channelTitle, stopAt, input.start_index || 1);
  for (const item of result.items) {
    if (scope === 'streams' && !item.is_live_now && !item.is_upcoming) {
      item.is_live_archive = true;
      item.live_status = 'was_live';
    }
  }
  console.log(JSON.stringify({ engine: 'youtubei.js/InnerTube', channel_title: channelTitle, ...result }));
} catch (error) {
  console.log(JSON.stringify({ error: String(error?.message || error).slice(0, 1000) }));
  process.exitCode = 1;
}
