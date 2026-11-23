'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import { api } from '@/lib/api';
import { useAppStore } from '@/lib/store';

interface CallbackRow {
  id: string;
  leadId: string;
  leadName: string;
  phone: string;
  suburb: string | null;
  region: string | null;
  timezone: string | null;
  score: number | null;
  answers: Record<string, string> | null;
  campaignId: string;
  dueAt: string;
  overdue: boolean;
  status: 'PENDING' | 'DONE' | 'CANCELLED';
  handler: 'AI' | 'HUMAN';
  notes: string | null;
  lastCall: { id: string; at: string; outcome: string | null } | null;
}

interface Campaign {
  _id: string;
  name: string;
}

interface DialResponse {
  callId: string;
  leadName: string;
  phone: string;
  cli: string | null;
  livekitUrl: string;
  livekitToken: string;
}

type Range = 'overdue' | 'today' | 'tomorrow' | 'week' | 'upcoming' | 'custom';
const RANGES: Array<[Range, string]> = [
  ['overdue', 'Overdue'],
  ['today', 'Today'],
  ['tomorrow', 'Tomorrow'],
  ['week', 'Next 7 days'],
  ['upcoming', 'All upcoming'],
  ['custom', 'Pick dates'],
];

const ANSWER_LABEL: Record<string, string> = {
  accountHolder: 'Bill payer',
  fuel: 'Fuel',
  bill: 'Bill',
  retailer: 'Retailer',
};

function startOfDay(d: Date): Date {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate());
}

function addDays(d: Date, n: number): Date {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate() + n);
}

/** yyyy-mm-dd in the viewer's timezone, for <input type="date">. */
function isoDate(d: Date): string {
  return new Date(d.getTime() - d.getTimezoneOffset() * 60_000).toISOString().slice(0, 10);
}

function windowFor(range: Range, from: string, to: string): { from?: string; to?: string } {
  const today = startOfDay(new Date());
  switch (range) {
    case 'overdue':
      return { to: new Date().toISOString() };
    case 'today':
      return { from: today.toISOString(), to: addDays(today, 1).toISOString() };
    case 'tomorrow':
      return { from: addDays(today, 1).toISOString(), to: addDays(today, 2).toISOString() };
    case 'week':
      return { from: today.toISOString(), to: addDays(today, 7).toISOString() };
    case 'upcoming':
      // Everything in the chosen status, whatever the date (overdue included).
      return {};
    case 'custom':
      return {
        from: from ? new Date(`${from}T00:00:00`).toISOString() : undefined,
        to: to ? addDays(new Date(`${to}T00:00:00`), 1).toISOString() : undefined,
      };
  }
}

function fmt(iso: string, timeZone?: string | null): string {
  try {
    return new Date(iso).toLocaleString('en-IN', {
      weekday: 'short',
      day: 'numeric',
      month: 'short',
      hour: 'numeric',
      minute: '2-digit',
      ...(timeZone ? { timeZone } : {}),
    });
  } catch {
    return new Date(iso).toLocaleString();
  }
}

function relative(iso: string): string {
  const mins = Math.round((new Date(iso).getTime() - Date.now()) / 60_000);
  const abs = Math.abs(mins);
  const text = abs < 60 ? `${abs} min` : abs < 48 * 60 ? `${Math.round(abs / 60)} h` : `${Math.round(abs / 1440)} days`;
  return mins < 0 ? `${text} overdue` : `in ${text}`;
}

/**
 * The callback book (23 Nov): customers a person owes a call, mostly transfers
 * no agent picked up in time. Filter by date, call from here, then mark done.
 */
export default function CallbacksPage() {
  const { activeCall, setActiveCall } = useAppStore();
  const [range, setRange] = useState<Range>('today');
  const [from, setFrom] = useState(isoDate(new Date()));
  const [to, setTo] = useState(isoDate(addDays(new Date(), 7)));
  const [status, setStatus] = useState('PENDING');
  const [handler, setHandler] = useState('HUMAN');
  const [campaignId, setCampaignId] = useState('');
  const [campaigns, setCampaigns] = useState<Campaign[]>([]);
  const [rows, setRows] = useState<CallbackRow[] | null>(null);
  const [overdueCount, setOverdueCount] = useState(0);
  const [busy, setBusy] = useState('');
  const [message, setMessage] = useState('');
  const [editing, setEditing] = useState<{ id: string; when: string } | null>(null);

  useEffect(() => {
    api.get<Campaign[]>('/campaigns').then((r) => setCampaigns(r.data)).catch(() => undefined);
  }, []);

  const load = useCallback(async () => {
    const win = windowFor(range, from, to);
    const params = { status, handler, ...(campaignId ? { campaignId } : {}), ...win };
    const [list, overdue] = await Promise.all([
      api.get<CallbackRow[]>('/leads/callbacks', { params }),
      api.get<CallbackRow[]>('/leads/callbacks', { params: { status: 'PENDING', handler, to: new Date().toISOString() } }),
    ]);
    setRows(list.data);
    setOverdueCount(overdue.data.length);
  }, [range, from, to, status, handler, campaignId]);

  useEffect(() => {
    setRows(null);
    load().catch(() => setMessage('Could not load callbacks.'));
  }, [load]);

  const campaignName = useMemo(() => new Map(campaigns.map((c) => [c._id, c.name])), [campaigns]);

  async function call(row: CallbackRow) {
    if (activeCall) {
      setMessage('Finish your current call first.');
      return;
    }
    setBusy(row.id);
    setMessage('');
    try {
      const { data } = await api.post<DialResponse>(`/manual-dial/leads/${row.leadId}/dial`);
      setActiveCall({
        callId: data.callId,
        source: 'manual',
        leadName: data.leadName,
        phone: data.phone,
        cli: data.cli,
        livekitUrl: data.livekitUrl,
        livekitToken: data.livekitToken,
      });
      setMessage(`Calling ${row.leadName}. Mark the callback done when you have spoken to them.`);
    } catch (err) {
      const detail = (err as { response?: { data?: { message?: string } } }).response?.data;
      setMessage(typeof detail?.message === 'string' ? detail.message : 'Could not place the call.');
    } finally {
      setBusy('');
    }
  }

  async function update(row: CallbackRow, change: { status?: 'DONE' | 'CANCELLED'; handler?: 'AI'; dueAt?: string }, done: string) {
    setBusy(row.id);
    setMessage('');
    try {
      await api.patch(`/leads/callbacks/${row.id}`, change);
      setMessage(done);
      setEditing(null);
      await load();
    } catch (err) {
      const detail = (err as { response?: { data?: { message?: string } } }).response?.data;
      setMessage(typeof detail?.message === 'string' ? detail.message : 'Could not update the callback.');
    } finally {
      setBusy('');
    }
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-baseline justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold">Callbacks</h1>
          <p className="text-sm" style={{ color: 'var(--text-dim)' }}>
            Customers waiting for a call from your team, such as a transfer no agent picked up in time. Call them from
            here, then mark the callback done.
          </p>
        </div>
        {overdueCount > 0 && (
          <button className="text-sm font-semibold" style={{ color: 'var(--bad)' }} onClick={() => setRange('overdue')}>
            {overdueCount} overdue
          </button>
        )}
      </div>

      <section className="card space-y-3 p-4">
        <div className="flex flex-wrap gap-2" role="group" aria-label="When">
          {RANGES.map(([key, label]) => (
            <button
              key={key}
              className={`btn text-xs ${range === key ? 'btn-primary' : 'btn-ghost'}`}
              aria-pressed={range === key}
              onClick={() => setRange(key)}
            >
              {label}
            </button>
          ))}
        </div>
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
          {range === 'custom' && (
            <>
              <div>
                <label className="mb-1 block text-sm">From</label>
                <input type="date" className="input" value={from} onChange={(e) => setFrom(e.target.value)} />
              </div>
              <div>
                <label className="mb-1 block text-sm">To</label>
                <input type="date" className="input" value={to} onChange={(e) => setTo(e.target.value)} />
              </div>
            </>
          )}
          <div>
            <label className="mb-1 block text-sm">Status</label>
            <select className="input" value={status} onChange={(e) => setStatus(e.target.value)}>
              <option value="PENDING">To call</option>
              <option value="DONE">Done</option>
              <option value="CANCELLED">Cancelled</option>
              <option value="ALL">All</option>
            </select>
          </div>
          <div>
            <label className="mb-1 block text-sm">Who calls</label>
            <select className="input" value={handler} onChange={(e) => setHandler(e.target.value)}>
              <option value="HUMAN">Your team</option>
              <option value="AI">The AI</option>
              <option value="ALL">Both</option>
            </select>
          </div>
          <div>
            <label className="mb-1 block text-sm">Campaign</label>
            <select className="input" value={campaignId} onChange={(e) => setCampaignId(e.target.value)}>
              <option value="">All campaigns</option>
              {campaigns.map((c) => (
                <option key={c._id} value={c._id}>
                  {c.name}
                </option>
              ))}
            </select>
          </div>
        </div>
      </section>

      {message && <p className="text-sm">{message}</p>}

      <section className="card overflow-x-auto p-0">
        {rows === null ? (
          <p className="p-4 text-sm" style={{ color: 'var(--text-dim)' }}>Loading…</p>
        ) : rows.length === 0 ? (
          <p className="p-4 text-sm" style={{ color: 'var(--text-dim)' }}>No callbacks for this filter.</p>
        ) : (
          <table className="w-full min-w-[900px] text-sm">
            <thead>
              <tr className="text-left text-xs uppercase tracking-wide" style={{ color: 'var(--text-dim)' }}>
                <th className="p-3">Due</th>
                <th className="p-3">Customer</th>
                <th className="p-3">Why</th>
                <th className="p-3">Last call</th>
                <th className="p-3 text-right">Action</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr
                  key={row.id}
                  className="border-t align-top"
                  style={{ borderColor: 'var(--border)', borderLeft: `3px solid ${row.overdue ? 'var(--bad)' : row.status === 'PENDING' ? 'var(--accent)' : 'transparent'}` }}
                >
                  <td className="whitespace-nowrap p-3">
                    <p className="font-medium">{fmt(row.dueAt)}</p>
                    {row.timezone && (
                      <p className="text-xs" style={{ color: 'var(--text-dim)' }}>
                        Their time: {fmt(row.dueAt, row.timezone)}
                      </p>
                    )}
                    {row.status === 'PENDING' ? (
                      <p className="text-xs font-semibold" style={{ color: row.overdue ? 'var(--bad)' : 'var(--text-dim)' }}>
                        {relative(row.dueAt)}
                      </p>
                    ) : (
                      <p className="text-xs" style={{ color: 'var(--text-dim)' }}>{row.status === 'DONE' ? 'Done' : 'Cancelled'}</p>
                    )}
                  </td>
                  <td className="p-3">
                    <p className="font-medium">{row.leadName}</p>
                    <p className="font-mono text-xs">{row.phone}</p>
                    <p className="text-xs" style={{ color: 'var(--text-dim)' }}>
                      {[row.suburb, row.region].filter(Boolean).join(', ')}
                      {campaignName.get(row.campaignId) ? ` · ${campaignName.get(row.campaignId)}` : ''}
                    </p>
                  </td>
                  <td className="max-w-md p-3">
                    {row.answers && Object.keys(row.answers).length > 0 && (
                      <div className="mb-1 flex flex-wrap gap-1">
                        {Object.entries(row.answers).map(([k, v]) => (
                          <span key={k} className="rounded px-1.5 py-0.5 text-xs" style={{ background: 'var(--surface-2)' }}>
                            {ANSWER_LABEL[k] ?? k}: {v}
                          </span>
                        ))}
                      </div>
                    )}
                    <p className="text-xs" style={{ color: 'var(--text-dim)' }}>{row.notes ?? '—'}</p>
                  </td>
                  <td className="whitespace-nowrap p-3 text-xs" style={{ color: 'var(--text-dim)' }}>
                    {row.lastCall ? (
                      <>
                        <p>{fmt(row.lastCall.at)}</p>
                        <p>{(row.lastCall.outcome ?? '').replace(/_/g, ' ').toLowerCase()}</p>
                      </>
                    ) : (
                      '—'
                    )}
                  </td>
                  <td className="p-3">
                    {row.status === 'PENDING' && (
                      <div className="flex flex-col items-end gap-1.5">
                        <button className="btn btn-primary text-xs" disabled={!!busy || !!activeCall} onClick={() => call(row)}>
                          ☎ Call
                        </button>
                        <div className="flex gap-1.5">
                          <button className="btn btn-ghost text-xs" disabled={!!busy} onClick={() => update(row, { status: 'DONE' }, 'Marked done.')}>
                            Done
                          </button>
                          <button
                            className="btn btn-ghost text-xs"
                            disabled={!!busy}
                            onClick={() => setEditing({ id: row.id, when: isoLocal(new Date(Math.max(Date.now(), new Date(row.dueAt).getTime()) + 3600_000)) })}
                          >
                            Reschedule
                          </button>
                        </div>
                        {row.handler === 'HUMAN' && (
                          <button
                            className="text-xs hover:underline"
                            style={{ color: 'var(--text-dim)' }}
                            disabled={!!busy}
                            onClick={() => update(row, { handler: 'AI' }, 'Handed to the AI: it will call them at the due time.')}
                          >
                            Let the AI call instead
                          </button>
                        )}
                        {editing?.id === row.id && (
                          <div className="flex items-center gap-1.5">
                            <input
                              type="datetime-local"
                              className="input text-xs"
                              value={editing.when}
                              onChange={(e) => setEditing({ id: row.id, when: e.target.value })}
                            />
                            <button
                              className="btn btn-primary text-xs"
                              disabled={!!busy || !editing.when}
                              onClick={() => update(row, { dueAt: new Date(editing.when).toISOString() }, 'Rescheduled.')}
                            >
                              Save
                            </button>
                          </div>
                        )}
                      </div>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
      <p className="text-xs" style={{ color: 'var(--text-dim)' }}>
        Times are in your timezone; &quot;Their time&quot; is the customer&apos;s. Customers waiting for your team are not
        called by the AI until the callback is done, cancelled or handed to it.
      </p>
    </div>
  );
}

/** yyyy-mm-ddThh:mm in the viewer's timezone, for <input type="datetime-local">. */
function isoLocal(d: Date): string {
  return new Date(d.getTime() - d.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
}
