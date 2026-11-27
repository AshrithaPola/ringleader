/** Business hours and holidays from deployment.yaml, applied in the clinic's own timezone. */
import type { Deployment } from "./generated/deployment.js";

type BusinessHours = Deployment["business_hours"];
const WEEKDAYS = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"] as const;

interface LocalTime {
  date: string; // YYYY-MM-DD in the clinic's zone
  weekday: (typeof WEEKDAYS)[number];
  minutes: number; // since local midnight
  offset: string; // e.g. -05:00
  wall: string; // YYYY-MM-DDTHH:MM:SS
}

const formatters = new Map<string, Intl.DateTimeFormat>();

export function localTime(at: Date, timeZone: string): LocalTime {
  let f = formatters.get(timeZone);
  if (!f) {
    f = new Intl.DateTimeFormat("en-US", {
      timeZone,
      hourCycle: "h23",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      weekday: "short",
      timeZoneName: "longOffset",
    });
    formatters.set(timeZone, f);
  }
  const p = Object.fromEntries(f.formatToParts(at).map((x) => [x.type, x.value]));
  const date = `${p.year}-${p.month}-${p.day}`;
  const offset = p.timeZoneName === "GMT" ? "+00:00" : String(p.timeZoneName).slice(3);
  return {
    date,
    weekday: String(p.weekday).toLowerCase().slice(0, 3) as LocalTime["weekday"],
    minutes: Number(p.hour) * 60 + Number(p.minute),
    offset,
    wall: `${date}T${p.hour}:${p.minute}:${p.second}`,
  };
}

/** ISO 8601 in the clinic's zone, e.g. 2030-03-05T14:30:00-05:00: what a person would say. */
export function isoInZone(at: Date, timeZone: string): string {
  const t = localTime(at, timeZone);
  return t.wall + t.offset;
}

const toMinutes = (hhmm: string) => Number(hhmm.slice(0, 2)) * 60 + Number(hhmm.slice(3, 5));

/** True if [start, end) lies inside one opening range of a non-holiday day. */
export function withinBusinessHours(start: Date, end: Date, hours: BusinessHours): boolean {
  const s = localTime(start, hours.timezone);
  const e = localTime(end, hours.timezone);
  if (s.date !== e.date && !(e.minutes === 0 && end.getTime() - start.getTime() <= 86_400_000)) {
    return false; // spans midnight
  }
  if ((hours.holidays ?? []).includes(s.date)) return false;
  const endMinutes = s.date === e.date ? e.minutes : 24 * 60;
  const ranges = hours.weekly[s.weekday] ?? [];
  return ranges.some(
    (r) => toMinutes(r.open) <= s.minutes && endMinutes <= toMinutes(r.close),
  );
}
