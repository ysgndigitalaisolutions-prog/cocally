'use client';

import { useEffect, useMemo, useState } from 'react';

/**
 * A campaign's schedule and its no-agent rule (24 Nov): start and end, weekly
 * calling hours in one timezone (IST by default), and whether the AI keeps
 * calling when no agent is Available. The legal hours of the customer's
 * country still apply on top, per lead.
 */

export interface ScheduleWindow {
  weekday: number;
  start: string;
  end: string;
}

export interface ScheduleFields {
  schedule?: ScheduleWindow[];
  scheduleTimezone?: string;
  startsAt?: string | null;
  endsAt?: string | null;
  whenNoAgent?: 'PAUSE' | 'CALL_AND_BOOK';
}

const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

const ZONES: { tz: string; label: string }[] = [
  { tz: 'Asia/Kolkata', label: 'India (IST)' },
  { tz: 'Australia/Melbourne', label: 'Melbourne' },
  { tz: 'Australia/Sydney', label: 'Sydney' },
  { tz: 'Australia/Brisbane', label: 'Brisbane' },
  { tz: 'Australia/Adelaide', label: 'Adelaide' },
  { tz: 'Australia/Perth', label: 'Perth' },
  { tz: 'Europe/London', label: 'London' },
  { tz: 'America/New_York', label: 'New York' },
];

function zoneLabel(tz: string): string {
  return ZONES.find((z) => z.tz === tz)?.label ?? (tz.split('/').pop() ?? tz).replace(/_/g, ' ');
}

/** Wall-clock parts of `date` in `tz`. */
function partsIn(date: Date, tz: string) {
  const p = Object.fromEntries(
    new Intl.DateTimeFormat('en-GB', {
      timeZone: tz,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      weekday: 'short',
      hourCycle: 'h23',
    })
      .formatToParts(date)
      .map((x) => [x.type, x.value]),
  );
  return p as Record<string, string>;
}

/** "YYYY-MM-DDTHH:mm" read as wall-clock time in `tz` -> the instant. */
function zonedToDate(local: string, tz: string): Date | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/.exec(local);
  if (!m) return null;
  const want = Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5]);
  let guess = want;
  for (let i = 0; i < 2; i += 1) {
    const p = partsIn(new Date(guess), tz);
    const seen = Date.UTC(+p.year, +p.month - 1, +p.day, +p.hour, +p.minute);
    guess += want - seen;
  }
  return new Date(guess);
}

/** The instant as "YYYY-MM-DDTHH:mm" in `tz`, for a datetime-local input. */
function dateToZoned(iso: string | null | undefined, tz: string): string {
  if (!iso) return '';
  const p = partsIn(new Date(iso), tz);
  return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}`;
}

function time12(hhmm: string): string {
  const [h, m] = hhmm.split(':').map(Number);
  const hr = ((h + 11) % 12) + 1;
  return `${hr}:${String(m).padStart(2, '0')} ${h < 12 ? 'am' : 'pm'}`;
}

/** A weekly "HH:mm" on `weekday` in `fromTz`, as "h:mm am" in `toTz` (next such day). */
function convertTime(weekday: number, hhmm: string, fromTz: string, toTz: string): string {
  const now = new Date();
  const todayIso = ((now.getUTCDay() + 6) % 7) + 1;
  const ahead = (weekday - todayIso + 7) % 7;
  const d = new Date(now.getTime() + ahead * 86_400_000);
  const p = partsIn(d, fromTz);
  const at = zonedToDate(`${p.year}-${p.month}-${p.day}T${hhmm}`, fromTz);
  if (!at) return '';
  const q = partsIn(at, toTz);
  const sameDay = q.weekday === DAYS[weekday - 1];
  return `${time12(`${q.hour}:${q.minute}`)}${sameDay ? '' : ` ${q.weekday}`}`;
}

type DayRow = { on: boolean; start: string; end: string };

function rowsFrom(schedule: ScheduleWindow[] | undefined): DayRow[] {
  return DAYS.map((_, i) => {
    const w = (schedule ?? []).find((s) => s.weekday === i + 1);
    return w ? { on: true, start: w.start, end: w.end } : { on: false, start: '06:00', end: '14:30' };
  });
}

export default function CampaignSchedule({
  campaign,
  customerTimezone,
  onSave,
}: {
  campaign: ScheduleFields & { status: string; transferMaxWaitSeconds?: number };
  /** The leads' own timezone, to show the hours as the customer hears them. */
  customerTimezone: string | null;
  onSave: (patch: Record<string, unknown>) => Promise<void>;
}) {
  const tz = campaign.scheduleTimezone || 'Asia/Kolkata';
  const [zone, setZone] = useState(tz);
  const [rows, setRows] = useState<DayRow[]>(() => rowsFrom(campaign.schedule));
  const [starts, setStarts] = useState(dateToZoned(campaign.startsAt, tz));
  const [ends, setEnds] = useState(dateToZoned(campaign.endsAt, tz));
  const [busy, setBusy] = useState(false);

  // Fresh values from the server (after a save or the page's 10 s refresh).
  const key = JSON.stringify([campaign.schedule, campaign.scheduleTimezone, campaign.startsAt, campaign.endsAt]);
  useEffect(() => {
    setZone(tz);
    setRows(rowsFrom(campaign.schedule));
    setStarts(dateToZoned(campaign.startsAt, tz));
    setEnds(dateToZoned(campaign.endsAt, tz));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);

  const draft = useMemo(() => {
    const schedule = rows.flatMap((r, i) => (r.on ? [{ weekday: i + 1, start: r.start, end: r.end }] : []));
    const startsAt = starts ? zonedToDate(starts, zone)?.toISOString() ?? null : null;
    const endsAt = ends ? zonedToDate(ends, zone)?.toISOString() ?? null : null;
    return { schedule, scheduleTimezone: zone, startsAt, endsAt };
  }, [rows, starts, ends, zone]);

  const saved = JSON.stringify({
    schedule: campaign.schedule ?? [],
    scheduleTimezone: tz,
    startsAt: campaign.startsAt ? new Date(campaign.startsAt).toISOString() : null,
    endsAt: campaign.endsAt ? new Date(campaign.endsAt).toISOString() : null,
  });
  const dirty = JSON.stringify(draft) !== saved;
  const badRow = rows.findIndex((r) => r.on && r.end <= r.start);

  function setRow(i: number, patch: Partial<DayRow>) {
    setRows((rs) => rs.map((r, j) => (j === i ? { ...r, ...patch } : r)));
  }

  function weekdaysPreset() {
    setRows(DAYS.map((_, i) => ({ on: i < 5, start: '06:00', end: '14:30' })));
    setZone('Asia/Kolkata');
  }

  async function save() {
    setBusy(true);
    try {
      await onSave(draft);
    } finally {
      setBusy(false);
    }
  }

  const noAgent = campaign.whenNoAgent ?? 'PAUSE';
  const showCustomer = customerTimezone && customerTimezone !== zone;

  return (
    <div className="grid gap-6 lg:grid-cols-2">
      <section className="card space-y-4 p-6">
        <div>
          <h2 className="font-semibold">Schedule</h2>
          <p className="mt-1 text-xs" style={{ color: 'var(--text-dim)' }}>
            Press Activate once; the campaign then calls only between its start and end, inside its weekly hours. The
            customer&apos;s legal calling hours always apply as well.
          </p>
        </div>

        <div>
          <label className="mb-1 block text-sm">Times are in</label>
          <select className="input" value={zone} onChange={(e) => setZone(e.target.value)}>
            {ZONES.map((z) => (
              <option key={z.tz} value={z.tz}>
                {z.label}
              </option>
            ))}
            {!ZONES.some((z) => z.tz === zone) && <option value={zone}>{zoneLabel(zone)}</option>}
          </select>
        </div>

        <div className="grid grid-cols-2 gap-3">
          <div>
            <label className="mb-1 block text-sm">Starts</label>
            <input className="input" type="datetime-local" value={starts} onChange={(e) => setStarts(e.target.value)} />
            <p className="mt-1 text-xs" style={{ color: 'var(--text-dim)' }}>
              {starts ? '' : 'Empty: as soon as it is activated'}
            </p>
          </div>
          <div>
            <label className="mb-1 block text-sm">Ends</label>
            <input className="input" type="datetime-local" value={ends} onChange={(e) => setEnds(e.target.value)} />
            <p className="mt-1 text-xs" style={{ color: 'var(--text-dim)' }}>
              {ends ? 'Pauses itself at this time' : 'Empty: runs until paused'}
            </p>
          </div>
        </div>

        <div>
          <div className="mb-2 flex items-center justify-between">
            <span className="text-sm">Weekly calling hours</span>
            <button className="btn btn-ghost text-xs" onClick={weekdaysPreset} type="button">
              Mon–Fri 6:00 am–2:30 pm IST
            </button>
          </div>
          <div className="space-y-1.5">
            {rows.map((r, i) => (
              <div key={DAYS[i]} className="flex flex-wrap items-center gap-2 text-sm">
                <label className="flex w-16 items-center gap-1.5">
                  <input type="checkbox" checked={r.on} onChange={(e) => setRow(i, { on: e.target.checked })} />
                  {DAYS[i]}
                </label>
                {r.on ? (
                  <>
                    <input className="input w-28 py-1" type="time" value={r.start} onChange={(e) => setRow(i, { start: e.target.value })} />
                    <span style={{ color: 'var(--text-dim)' }}>to</span>
                    <input className="input w-28 py-1" type="time" value={r.end} onChange={(e) => setRow(i, { end: e.target.value })} />
                    {showCustomer && r.end > r.start && (
                      <span className="text-xs" style={{ color: 'var(--text-dim)' }}>
                        = {convertTime(i + 1, r.start, zone, customerTimezone)}–{convertTime(i + 1, r.end, zone, customerTimezone)}{' '}
                        {zoneLabel(customerTimezone)}
                      </span>
                    )}
                  </>
                ) : (
                  <span className="text-xs" style={{ color: 'var(--text-dim)' }}>
                    no calls
                  </span>
                )}
              </div>
            ))}
          </div>
          <p className="mt-2 text-xs" style={{ color: 'var(--text-dim)' }}>
            {rows.some((r) => r.on) ? '' : 'No days ticked: it calls any time the legal hours allow.'}
          </p>
          {badRow >= 0 && (
            <p className="text-xs" style={{ color: 'var(--bad)' }}>
              {DAYS[badRow]}: the end must be after the start (a window can&apos;t run past midnight).
            </p>
          )}
        </div>

        {dirty && (
          <button className="btn btn-primary text-sm" disabled={busy || badRow >= 0} onClick={save}>
            {busy ? 'Saving…' : 'Save schedule'}
          </button>
        )}
      </section>

      <section className="card space-y-4 p-6">
        <div>
          <h2 className="font-semibold">When no agent is available</h2>
          <p className="mt-1 text-xs" style={{ color: 'var(--text-dim)' }}>
            When an agent is Available, a qualified customer is transferred to them. This decides what happens when
            nobody is.
          </p>
        </div>
        <ChoiceRow
          checked={noAgent === 'PAUSE'}
          title="Pause calling until an agent is Available"
          detail="Only live transfers. The AI stops dialling while nobody is Available and starts again when someone is."
          onPick={() => onSave({ whenNoAgent: 'PAUSE' })}
        />
        <ChoiceRow
          checked={noAgent === 'CALL_AND_BOOK'}
          title="Keep calling and book callbacks"
          detail={`The AI keeps calling. A qualified customer goes to an agent when one is Available; when nobody is (or nobody picks up within ${campaign.transferMaxWaitSeconds ?? 40} s), Emma asks when suits and a callback for your team appears on the Callbacks page.`}
          onPick={() => onSave({ whenNoAgent: 'CALL_AND_BOOK' })}
        />
      </section>
    </div>
  );
}

function ChoiceRow({ checked, title, detail, onPick }: { checked: boolean; title: string; detail: string; onPick: () => void }) {
  return (
    <label
      className="flex cursor-pointer gap-3 rounded-lg p-3"
      style={{ border: `1px solid ${checked ? 'var(--accent)' : 'var(--border, var(--surface-2))'}` }}
    >
      <input type="radio" checked={checked} onChange={() => !checked && onPick()} className="mt-1" />
      <span>
        <span className="block text-sm font-medium">{title}</span>
        <span className="block text-xs" style={{ color: 'var(--text-dim)' }}>
          {detail}
        </span>
      </span>
    </label>
  );
}
