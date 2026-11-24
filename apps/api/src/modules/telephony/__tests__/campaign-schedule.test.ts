import { describe, expect, it } from 'vitest';
import { inWeeklyHours, nextWeeklyOpen, scheduleGate } from '../campaign-schedule';

// Mon-Fri 06:00-14:30 IST (= 11:30 am - 8 pm Melbourne in summer).
const weekdays = [1, 2, 3, 4, 5].map((weekday) => ({ weekday, start: '06:00', end: '14:30' }));
const ist = { schedule: weekdays, scheduleTimezone: 'Asia/Kolkata' };

// 2026-11-24 is a Tuesday. 05:00 IST = 23:30 UTC the day before.
const at = (isoUtc: string) => new Date(isoUtc);

describe('campaign schedule', () => {
  it('no schedule at all is always open', () => {
    expect(scheduleGate({}, at('2026-11-22T03:00:00Z'))).toEqual({ open: true });
  });

  it('inside the weekly hours is open', () => {
    // Tue 10:00 IST
    expect(scheduleGate(ist, at('2026-11-24T04:30:00Z'))).toEqual({ open: true });
  });

  it('before the shift waits for 06:00 IST the same day', () => {
    // Tue 05:00 IST
    const g = scheduleGate(ist, at('2026-11-23T23:30:00Z'));
    expect(g).toMatchObject({ open: false, reason: 'OUTSIDE_SCHEDULE' });
    expect(g.open === false && g.resumesAt?.toISOString()).toBe('2026-11-24T00:30:00.000Z');
  });

  it('the end time is exclusive and Friday evening waits for Monday', () => {
    // Fri 27 Nov 14:30 IST
    const g = scheduleGate(ist, at('2026-11-27T09:00:00Z'));
    expect(g).toMatchObject({ open: false, reason: 'OUTSIDE_SCHEDULE' });
    // Mon 30 Nov 06:00 IST
    expect(g.open === false && g.resumesAt?.toISOString()).toBe('2026-11-30T00:30:00.000Z');
  });

  it('not started yet resumes at the first window after the start', () => {
    // Starts Sat 28 Nov: first window is Mon 30 Nov 06:00 IST.
    const g = scheduleGate({ ...ist, startsAt: '2026-11-28T00:00:00Z' }, at('2026-11-24T04:30:00Z'));
    expect(g).toMatchObject({ open: false, reason: 'NOT_STARTED' });
    expect(g.open === false && g.resumesAt?.toISOString()).toBe('2026-11-30T00:30:00.000Z');
  });

  it('a start inside a window resumes at the start itself', () => {
    const g = scheduleGate({ ...ist, startsAt: '2026-11-25T03:00:00Z' }, at('2026-11-24T04:30:00Z'));
    expect(g.open === false && g.resumesAt?.toISOString()).toBe('2026-11-25T03:00:00.000Z');
  });

  it('past the end is ended, with no resume', () => {
    expect(scheduleGate({ ...ist, endsAt: '2026-11-24T00:00:00Z' }, at('2026-11-24T04:30:00Z'))).toMatchObject({
      open: false,
      reason: 'CAMPAIGN_ENDED',
      resumesAt: null,
    });
  });

  it('no resume time when the next window is after the end', () => {
    // Fri evening, ends Sat: no window left.
    const g = scheduleGate({ ...ist, endsAt: '2026-11-28T12:00:00Z' }, at('2026-11-27T10:00:00Z'));
    expect(g).toMatchObject({ open: false, reason: 'OUTSIDE_SCHEDULE', resumesAt: null });
  });

  it('weekly hours are read in the chosen timezone', () => {
    const melb = { schedule: weekdays, scheduleTimezone: 'Australia/Melbourne' };
    // Tue 10:00 Melbourne (AEDT, UTC+11) = Mon 23:00 UTC
    expect(inWeeklyHours(melb, at('2026-11-23T23:00:00Z'))).toBe(true);
    expect(inWeeklyHours(ist, at('2026-11-23T23:00:00Z'))).toBe(false);
  });

  it('a bad timezone falls back to IST and broken windows are ignored', () => {
    const odd = { schedule: [{ weekday: 2, start: '15:00', end: '09:00' }], scheduleTimezone: 'Mars/Base' };
    expect(inWeeklyHours(odd, at('2026-11-24T04:30:00Z'))).toBe(true);
    expect(nextWeeklyOpen(odd, at('2026-11-24T04:30:00Z'))?.toISOString()).toBe('2026-11-24T04:30:00.000Z');
  });
});
