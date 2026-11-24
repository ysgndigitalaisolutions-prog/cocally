import { DateTime } from 'luxon';

/**
 * A campaign's own schedule (24 Nov, Nithin): an optional start and end, and
 * the weekly hours it may call, in one timezone the owner picks (IST by
 * default: the call centre plans its shifts in India). It only narrows the
 * country pack's legal hours, which the dialer still checks per lead.
 *
 * No start, no end and no weekly hours = call whenever the campaign is on.
 */
export interface ScheduleWindow {
  /** ISO weekday: 1 = Monday ... 7 = Sunday. */
  weekday: number;
  /** "HH:mm", 24-hour. */
  start: string;
  /** "HH:mm", after start (a window does not cross midnight). */
  end: string;
}

export interface CampaignScheduleInput {
  startsAt?: Date | string | null;
  endsAt?: Date | string | null;
  schedule?: ScheduleWindow[] | null;
  scheduleTimezone?: string | null;
}

export const DEFAULT_SCHEDULE_TIMEZONE = 'Asia/Kolkata';

export type ScheduleGate =
  | { open: true }
  | { open: false; reason: 'NOT_STARTED' | 'CAMPAIGN_ENDED' | 'OUTSIDE_SCHEDULE'; resumesAt: Date | null; timezone: string };

function toDate(v: Date | string | null | undefined): Date | null {
  if (!v) return null;
  const d = v instanceof Date ? v : new Date(v);
  return Number.isNaN(d.getTime()) ? null : d;
}

function minutes(hhmm: string): number {
  const [h, m] = hhmm.split(':').map(Number);
  return (h ?? 0) * 60 + (m ?? 0);
}

export function zoneOf(c: CampaignScheduleInput): string {
  const tz = c.scheduleTimezone?.trim();
  return tz && DateTime.local().setZone(tz).isValid ? tz : DEFAULT_SCHEDULE_TIMEZONE;
}

function windowsOf(c: CampaignScheduleInput): ScheduleWindow[] {
  return (c.schedule ?? []).filter((w) => w && w.weekday >= 1 && w.weekday <= 7 && minutes(w.end) > minutes(w.start));
}

/** Inside one of the weekly windows at `at` (always true with no windows). */
export function inWeeklyHours(c: CampaignScheduleInput, at: Date): boolean {
  const windows = windowsOf(c);
  if (windows.length === 0) return true;
  const local = DateTime.fromJSDate(at).setZone(zoneOf(c));
  const now = local.hour * 60 + local.minute;
  return windows.some((w) => w.weekday === local.weekday && now >= minutes(w.start) && now < minutes(w.end));
}

/** The first moment at or after `from` inside the weekly hours, within 8 days; null if none. */
export function nextWeeklyOpen(c: CampaignScheduleInput, from: Date): Date | null {
  if (inWeeklyHours(c, from)) return from;
  const windows = windowsOf(c);
  if (windows.length === 0) return from;
  const start = DateTime.fromJSDate(from).setZone(zoneOf(c));
  for (let day = 0; day <= 8; day += 1) {
    const d = start.plus({ days: day }).startOf('day');
    const opens = windows
      .filter((w) => w.weekday === d.weekday)
      .map((w) => d.plus({ minutes: minutes(w.start) }))
      .filter((t) => t.toMillis() > from.getTime())
      .sort((a, b) => a.toMillis() - b.toMillis());
    if (opens[0]) return opens[0].toJSDate();
  }
  return null;
}

/** May this campaign dial at `now` by its own schedule? If not, why, and when it may. */
export function scheduleGate(c: CampaignScheduleInput, now: Date = new Date()): ScheduleGate {
  const timezone = zoneOf(c);
  const startsAt = toDate(c.startsAt);
  const endsAt = toDate(c.endsAt);
  if (endsAt && now.getTime() >= endsAt.getTime()) {
    return { open: false, reason: 'CAMPAIGN_ENDED', resumesAt: null, timezone };
  }
  if (startsAt && now.getTime() < startsAt.getTime()) {
    const at = nextWeeklyOpen(c, startsAt);
    return { open: false, reason: 'NOT_STARTED', resumesAt: at && (!endsAt || at < endsAt) ? at : null, timezone };
  }
  if (!inWeeklyHours(c, now)) {
    const at = nextWeeklyOpen(c, now);
    return { open: false, reason: 'OUTSIDE_SCHEDULE', resumesAt: at && (!endsAt || at < endsAt) ? at : null, timezone };
  }
  return { open: true };
}
