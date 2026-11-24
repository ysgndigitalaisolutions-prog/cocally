'use client';

import Link from 'next/link';
import { useParams } from 'next/navigation';
import { useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { leadStateReason } from '@/lib/lead-state';
import { DialerStatusCard } from '@/components/DialerStatus';
import { PredictiveDialerStatusCard } from '@/components/PredictiveDialerStatus';
import CampaignInsights from '@/components/CampaignInsights';
import CampaignCallerIds from '@/components/CampaignCallerIds';
import CampaignTeamAssignment from '@/components/CampaignTeamAssignment';
import LeadImport from '@/components/LeadImport';
import CampaignSchedule, { ScheduleFields } from '@/components/CampaignSchedule';

interface TeamMember {
  id: string;
  name: string;
  presence: string;
}

const DOT: Record<string, string> = {
  AVAILABLE: 'var(--good)',
  RESERVED: 'var(--accent)',
  ON_CALL: 'var(--accent)',
  WRAP_UP: 'var(--accent-dim)',
  BREAK: 'var(--text-dim)',
  OFFLINE: 'var(--bad)',
};

interface Campaign extends ScheduleFields {
  _id: string;
  name: string;
  status: string;
  countryPackCode: string;
  dailyDialBudget: number;
  maxConcurrentCalls: number;
  dialGapSeconds?: { min: number; max: number };
  dialsPerAvailableAgent: number;
  cliPool?: string[];
  voicemailPolicy: string;
  transcriptionMode: string;
  whisperEnabled: boolean;
  routingStrategy: string;
  transferAcceptWindowSeconds: number;
  transferMaxWaitSeconds?: number;
  frequencyCapDays: number;
  aiSelfIdentification: boolean;
  activeFlowVersionId?: string;
  predictiveDialing: {
    enabled: boolean;
    method: 'FIXED_RATIO' | 'ADAPT_HARD_LIMIT';
    ratio: number;
    minRatio: number;
    maxRatio: number;
    maxAbandonRatePercent: number;
    abandonTimeoutSeconds: number;
  };
}

interface Lead {
  _id: string;
  phone: string;
  firstName?: string;
  state_: string;
  stateReason?: string;
  timezone?: string;
  timeline?: { kind: string; detail?: string }[];
}

export default function CampaignDetailPage() {
  const params = useParams<{ id: string }>();
  const [campaign, setCampaign] = useState<Campaign | null>(null);
  const [leads, setLeads] = useState<Lead[]>([]);
  const [team, setTeam] = useState<TeamMember[]>([]);
  const [liveChannels, setLiveChannels] = useState(0);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [scripts, setScripts] = useState<{ id: string; label: string }[]>([]);
  const [showImport, setShowImport] = useState(false);

  async function load() {
    const [campaignRes, leadsRes, teamRes, channelsRes] = await Promise.all([
      api.get(`/campaigns/${params.id}`),
      api.get(`/leads/campaign/${params.id}`),
      api.get('/workspace/team').catch(() => ({ data: [] })),
      api.get('/ops/channels').catch(() => ({ data: { liveChannels: 0 } })),
    ]);
    setCampaign(campaignRes.data);
    setLeads(leadsRes.data);
    setTeam(teamRes.data);
    setLiveChannels(channelsRes.data.liveChannels ?? 0);
  }

  // Published flow versions this campaign can run (the AI script).
  useEffect(() => {
    api
      .get<{ name: string; versions: { _id: string; version: number; state: string }[] }[]>('/flows')
      .then(({ data }) =>
        setScripts(
          data.flatMap((f) =>
            f.versions
              .filter((v) => v.state === 'PUBLISHED')
              .sort((a, b) => b.version - a.version)
              .map((v) => ({ id: v._id, label: `${f.name} · v${v.version}` })),
          ),
        ),
      )
      .catch(() => undefined);
  }, []);

  useEffect(() => {
    load().catch(() => undefined);
    const timer = setInterval(() => load().catch(() => undefined), 10_000);
    return () => clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [params.id]);

  function reasonOf(err: unknown, fallback: string): string {
    const detail = (err as { response?: { data?: { message?: unknown } } }).response?.data?.message;
    if (typeof detail === 'string') return detail;
    if (Array.isArray(detail)) return detail.join('; ');
    return fallback;
  }

  async function setStatus(status: string) {
    setError('');
    try {
      await api.post(`/campaigns/${params.id}/status`, { status });
    } catch (err) {
      setError(reasonOf(err, `Could not set the campaign ${status.toLowerCase()}.`));
    }
    await load();
  }

  async function save(patch: Record<string, unknown>) {
    setError('');
    try {
      await api.patch(`/campaigns/${params.id}`, patch);
    } catch (err) {
      setError(reasonOf(err, 'Could not save.'));
      return;
    }
    setMessage('Saved.');
    await load();
    setTimeout(() => setMessage(''), 2000);
  }

  // `predictiveDialing` is replaced whole on PATCH (not deep-merged server-side),
  // so every edit here must resend the full current config with one field changed.
  async function savePredictive(patch: Partial<Campaign['predictiveDialing']>) {
    if (!campaign) return;
    await save({ predictiveDialing: { ...campaign.predictiveDialing, ...patch } });
  }

  async function devDial(leadId: string) {
    await api.post('/calls/dev-dial', { campaignId: params.id, leadId });
    setMessage('Simulated call started — watch the Workspace floor feed.');
    setTimeout(() => setMessage(''), 4000);
  }

  async function resetLead(leadId: string, name: string) {
    if (!window.confirm(`Reset ${name} for a fresh test call? State goes back to FRESH; attempts, score and captured answers are cleared and pending callbacks cancelled. Call history is kept.`)) return;
    try {
      await api.post(`/leads/${leadId}/reset`);
      setMessage(`${name} reset — ready for a fresh call.`);
      await load();
    } catch (err) {
      const detail = (err as { response?: { data?: { message?: string } } }).response?.data;
      setMessage(typeof detail?.message === 'string' ? detail.message : 'Could not reset the lead.');
    }
    setTimeout(() => setMessage(''), 4000);
  }

  if (!campaign) return <p style={{ color: 'var(--text-dim)' }}>Loading…</p>;

  const availableCount = team.filter((m) => m.presence === 'AVAILABLE').length;
  // The leads' most common timezone, to show the calling hours as customers hear them.
  const tzCounts = new Map<string, number>();
  for (const l of leads) if (l.timezone) tzCounts.set(l.timezone, (tzCounts.get(l.timezone) ?? 0) + 1);
  const customerTimezone = [...tzCounts.entries()].sort((a, b) => b[1] - a[1])[0]?.[0] ?? null;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold">{campaign.name}</h1>
          <p className="text-sm" style={{ color: 'var(--text-dim)' }}>
            {campaign.countryPackCode} pack · {leads.length} leads ·{' '}
            <span style={{ color: availableCount > 0 ? 'var(--good)' : 'var(--bad)' }}>
              {availableCount} agent{availableCount === 1 ? '' : 's'} available
            </span>{' '}
            · {liveChannels} live call{liveChannels === 1 ? '' : 's'}
          </p>
          <div className="mt-2">
            <DialerStatusCard campaignId={String(params.id)} />
          </div>
        </div>
        <div className="flex items-center gap-2">
          <span
            className="rounded-full px-3 py-1 text-sm font-bold"
            style={{
              background: campaign.status === 'ACTIVE' ? 'var(--good)' : 'var(--surface-2)',
              color: campaign.status === 'ACTIVE' ? '#0b1220' : 'var(--text-dim)',
            }}
          >
            {campaign.status}
          </span>
          {campaign.status === 'ACTIVE' ? (
            <button className="btn btn-ghost text-sm" onClick={() => setStatus('PAUSED')}>
              Pause campaign
            </button>
          ) : (
            <button className="btn btn-primary text-sm" onClick={() => setStatus('ACTIVE')}>
              Activate
            </button>
          )}
          <button className="btn btn-ghost text-sm" onClick={() => setShowImport((v) => !v)}>
            {showImport ? 'Close import' : '+ Import leads'}
          </button>
          <Link href="/leads" className="btn btn-ghost text-sm">
            Manage leads →
          </Link>
        </div>
      </div>
      {showImport && (
        <LeadImport campaignId={String(params.id)} campaignName={campaign.name} onImported={() => void load()} />
      )}
      {message && <p style={{ color: 'var(--good)' }}>{message}</p>}
      {error && <p style={{ color: 'var(--bad)' }}>{error}</p>}

      <div className="card flex flex-wrap items-center gap-3 px-4 py-3">
        <span className="text-xs font-semibold uppercase tracking-wide" style={{ color: 'var(--text-dim)' }}>
          AI script
        </span>
        <select
          className="input max-w-md"
          value={campaign.activeFlowVersionId ?? ''}
          onChange={(e) => save({ activeFlowVersionId: e.target.value || null })}
        >
          <option value="">{scripts.length ? 'None (human-only campaign)' : 'No published flows yet'}</option>
          {scripts.map((s) => (
            <option key={s.id} value={s.id}>
              {s.label}
            </option>
          ))}
          {campaign.activeFlowVersionId && !scripts.some((s) => s.id === campaign.activeFlowVersionId) && (
            <option value={campaign.activeFlowVersionId}>Current version (not in list)</option>
          )}
        </select>
        {!scripts.length && (
          <Link href="/flows" className="text-sm" style={{ color: 'var(--accent)' }}>
            Create and publish a flow →
          </Link>
        )}
      </div>

      {/* Live team strip: who can take a transfer right now */}
      <div className="card flex flex-wrap items-center gap-4 px-4 py-3">
        <span className="text-xs font-semibold uppercase tracking-wide" style={{ color: 'var(--text-dim)' }}>
          Team
        </span>
        {team.length === 0 && (
          <span className="text-sm" style={{ color: 'var(--text-dim)' }}>
            no agents yet
          </span>
        )}
        {team.map((member) => (
          <span key={member.id} className="flex items-center gap-1.5 text-sm">
            <span className="inline-flex h-2.5 w-2.5 rounded-full" style={{ background: DOT[member.presence] ?? 'var(--text-dim)' }} />
            {member.name}
            <span className="text-xs" style={{ color: 'var(--text-dim)' }}>
              {member.presence.toLowerCase().replace('_', '-')}
            </span>
          </span>
        ))}
      </div>

      <CampaignInsights campaignId={String(params.id)} />

      <CampaignTeamAssignment campaignId={String(params.id)} onChanged={load} />

      <CampaignSchedule
        campaign={campaign}
        customerTimezone={customerTimezone}
        onSave={(patch) => save(patch)}
      />

      <CampaignCallerIds
        campaignId={String(params.id)}
        countryPackCode={campaign.countryPackCode}
        maxConcurrentCalls={campaign.maxConcurrentCalls}
        dialGapSeconds={campaign.dialGapSeconds ?? { min: 3, max: 5 }}
      />

      <div className="grid gap-6 lg:grid-cols-2">
        <section className="card space-y-4 p-6">
          <h2 className="font-semibold">Pacing &amp; policy (ADM-03)</h2>
          <Field
            label="Daily dial limit"
            value={campaign.dailyDialBudget}
            onSave={(v) => save({ dailyDialBudget: Number(v) })}
          />
          <Field
            label="Max concurrent calls"
            value={campaign.maxConcurrentCalls}
            onSave={(v) => save({ maxConcurrentCalls: Number(v) })}
          />
          <Field
            label="Seconds between dials, from"
            value={campaign.dialGapSeconds?.min ?? 3}
            onSave={(v) => save({ dialGapSeconds: { min: Number(v), max: Math.max(Number(v), campaign.dialGapSeconds?.max ?? 5) } })}
          />
          <Field
            label="Seconds between dials, up to"
            value={campaign.dialGapSeconds?.max ?? 5}
            onSave={(v) => save({ dialGapSeconds: { min: Math.min(Number(v), campaign.dialGapSeconds?.min ?? 3), max: Number(v) } })}
          />
          <Field
            label="Dials per available agent"
            value={campaign.dialsPerAvailableAgent}
            onSave={(v) => save({ dialsPerAvailableAgent: Number(v) })}
          />
          <Field
            label="Seconds a transfer may wait before booking a callback"
            value={campaign.transferMaxWaitSeconds ?? 40}
            onSave={(v) => save({ transferMaxWaitSeconds: Number(v) })}
          />
          <Field
            label="Frequency cap (days)"
            value={campaign.frequencyCapDays}
            onSave={(v) => save({ frequencyCapDays: Number(v) })}
          />
          <SelectField
            label="Voicemail policy (TEL-05)"
            value={campaign.voicemailPolicy}
            options={['SILENT_HANGUP', 'PRERECORDED_DROP', 'AI_DROP']}
            onSave={(v) => save({ voicemailPolicy: v })}
          />
          <SelectField
            label="Transcription display (PAL-10)"
            value={campaign.transcriptionMode}
            options={['LIVE', 'SUMMARY', 'BOTH']}
            onSave={(v) => save({ transcriptionMode: v })}
          />
          <SelectField
            label="Routing strategy (XFER-01)"
            value={campaign.routingStrategy}
            options={['LONGEST_IDLE', 'ROUND_ROBIN', 'LEAST_TALK_TIME', 'SKILL_PRIORITY', 'STICKY']}
            onSave={(v) => save({ routingStrategy: v })}
          />
        </section>

        <section className="card space-y-4 p-6">
          <div>
            <h2 className="font-semibold">Predictive dialing (human-agent floor)</h2>
            <p className="mt-1 text-xs" style={{ color: 'var(--text-dim)' }}>
              Ratio/adaptive dialing for a floor of human agents — ViciDial-style, no AI leg. Mutually
              exclusive with the AI auto-dialer above: enabling this pauses AI dialing for this campaign.
            </p>
          </div>

          <label className="flex items-center gap-2 text-sm">
            <input
              type="checkbox"
              checked={campaign.predictiveDialing.enabled}
              onChange={(e) => savePredictive({ enabled: e.target.checked })}
            />
            Enabled
          </label>

          {campaign.predictiveDialing.enabled && (
            <>
              <PredictiveDialerStatusCard campaignId={String(params.id)} />

              <SelectField
                label="Method"
                value={campaign.predictiveDialing.method}
                options={['ADAPT_HARD_LIMIT', 'FIXED_RATIO']}
                onSave={(v) => savePredictive({ method: v as 'FIXED_RATIO' | 'ADAPT_HARD_LIMIT' })}
              />
              {campaign.predictiveDialing.method === 'FIXED_RATIO' && (
                <Field
                  label="Ratio (lines per logged-in agent)"
                  value={campaign.predictiveDialing.ratio}
                  onSave={(v) => savePredictive({ ratio: Number(v) })}
                />
              )}
              <div className="grid grid-cols-2 gap-3">
                <Field
                  label="Min ratio"
                  value={campaign.predictiveDialing.minRatio}
                  onSave={(v) => savePredictive({ minRatio: Number(v) })}
                />
                <Field
                  label="Max ratio"
                  value={campaign.predictiveDialing.maxRatio}
                  onSave={(v) => savePredictive({ maxRatio: Number(v) })}
                />
              </div>
              <Field
                label="Max abandon rate % (legal cap)"
                value={campaign.predictiveDialing.maxAbandonRatePercent}
                onSave={(v) => savePredictive({ maxAbandonRatePercent: Number(v) })}
              />
            </>
          )}
        </section>

        <section className="card p-6">
          <h2 className="mb-3 font-semibold">Leads · AI dial</h2>
          <p className="mb-3 text-xs" style={{ color: 'var(--text-dim)' }}>
            Places one AI-fronted call to a lead right now, outside the dialer&apos;s pacing (a real phone call when
            telephony is live, a simulation otherwise). Have a closer AVAILABLE first to receive the warm transfer.
            The Manual dial page is different: it connects a human agent directly, with no AI.
          </p>
          <ul className="space-y-2 text-sm">
            {leads.map((lead) => (
              <li key={lead._id} className="flex items-center justify-between">
                <span>
                  {lead.firstName ?? 'Lead'} · <span className="font-mono text-xs">{lead.phone}</span> ·{' '}
                  <span style={{ color: 'var(--text-dim)' }}>{lead.state_}</span>
                  {STOPPED_STATES.includes(lead.state_) && leadStateReason(lead) && (
                    <span className="block text-xs" style={{ color: 'var(--text-dim)' }}>
                      {leadStateReason(lead)}
                    </span>
                  )}
                </span>
                <span className="flex shrink-0 gap-2">
                  <button className="btn btn-ghost text-xs" onClick={() => resetLead(lead._id, lead.firstName ?? 'Lead')} title="Back to FRESH with no attempts, score or captured answers, for a fresh test call">
                    Reset
                  </button>
                  <button className="btn btn-ghost text-xs" onClick={() => devDial(lead._id)} title="Places one AI-fronted call to this lead now (real phone call when telephony is SIP)">
                    AI dial now
                  </button>
                </span>
              </li>
            ))}
          </ul>
        </section>
      </div>
    </div>
  );
}

/** States the dialer won't call again on its own — the ones where "why" matters. */
const STOPPED_STATES = ['EXHAUSTED', 'DNC', 'NURTURE'];

function Field({ label, value, onSave }: { label: string; value: number; onSave: (v: string) => void }) {
  const [draft, setDraft] = useState(String(value));
  useEffect(() => setDraft(String(value)), [value]);
  return (
    <div className="flex items-end gap-2">
      <div className="flex-1">
        <label className="mb-1 block text-sm">{label}</label>
        <input className="input" type="number" value={draft} onChange={(e) => setDraft(e.target.value)} />
      </div>
      {draft !== String(value) && (
        <button className="btn btn-primary text-xs" onClick={() => onSave(draft)}>
          Save
        </button>
      )}
    </div>
  );
}

function SelectField({
  label,
  value,
  options,
  onSave,
}: {
  label: string;
  value: string;
  options: string[];
  onSave: (v: string) => void;
}) {
  return (
    <div>
      <label className="mb-1 block text-sm">{label}</label>
      <select className="input" value={value} onChange={(e) => onSave(e.target.value)}>
        {options.map((option) => (
          <option key={option} value={option}>
            {option.replace(/_/g, ' ')}
          </option>
        ))}
      </select>
    </div>
  );
}
