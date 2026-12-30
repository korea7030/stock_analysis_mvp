const DAY = 86400000;
const iso = (ms) => new Date(ms).toISOString().slice(0, 10);

function calendarWeek(now) {
  // Match get_logical_today(): the tool rolls forward on Sunday at 09:00 KST.
  const local = new Date(now + 9 * 3600000);
  const weekday = local.getUTCDay();
  const offset = weekday === 0 && local.getUTCHours() >= 9 ? 1 : -((weekday + 6) % 7);
  return Array.from({ length: 7 }, (_, i) => iso(local.getTime() + (offset + i) * DAY));
}

function unavailable(code) {
  return Response.json({ code }, { status: 503, headers: { "Cache-Control": "no-store" } });
}

const calendarWorker = {
  async fetch(request, env) {
    const { pathname, searchParams } = new URL(request.url);
    if (pathname !== "/api/calendar") return env.ASSETS.fetch(request);
    if (request.method !== "GET") return new Response(null, { status: 405, headers: { Allow: "GET" } });
    const level = searchParams.get("importance") ?? "all";
    if (searchParams.get("kind") !== "economic" || searchParams.get("weeks") !== "1" ||
        !["all", "high", "medium", "low"].includes(level)) {
      return Response.json({ code: "invalid_query" }, { status: 400 });
    }

    const week = calendarWeek(Date.now());
    try {
      const object = await env.CALENDAR_BUCKET.get(`calendar/${week[0]}/economic.json`);
      if (!object) return unavailable("calendar_pending");
      const data = await object.json();
      if (data.kind !== "economic" || data.week_start !== week[0] ||
          !Array.isArray(data.items) || !Array.isArray(data.failed_dates) ||
          data.failed_dates.some(day => !week.includes(day)) ||
          data.items.some(row => row.kind !== "economic" || !week.includes(row.event_date) ||
            typeof row.event !== "string" || !row.event.trim())) {
        return unavailable("invalid_snapshot");
      }

      const headers = new Headers({ "Cache-Control": "private, max-age=30" });
      if (data.failed_dates.length) {
        headers.set("X-Economic-Failed-Dates", data.failed_dates.join(","));
        headers.set("Cache-Control", "no-store");
      }
      const items = data.items.filter(row => level === "all" || row.importance === level);
      items.sort((a, b) => a.event_date.localeCompare(b.event_date) ||
        (a.release_time || "99:99").localeCompare(b.release_time || "99:99"));
      return Response.json(items, { headers });
    } catch {
      return unavailable("calendar_unavailable");
    }
  },
};

export default calendarWorker;
