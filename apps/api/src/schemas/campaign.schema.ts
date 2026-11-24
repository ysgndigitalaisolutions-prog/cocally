import { Prop, Schema, SchemaFactory } from '@nestjs/mongoose';
import {
  ROUTING_STRATEGIES,
  TRANSCRIPTION_MODES,
  VOICEMAIL_POLICIES,
  type PredictiveDialingConfig,
  type RoutingStrategy,
  type ScoringConfig,
  type TranscriptionMode,
  type VoicemailPolicy,
} from '@cocally/shared';
import { HydratedDocument, Types } from 'mongoose';

/** One retry rule of the outcome-driven retry matrix per LEAD-04. */
export interface RetryRule {
  outcome: string;
  delayMinutes: number;
  shiftTimeBand: boolean;
  maxAttempts: number;
}

/**
 * Shared with `CampaignsService`'s read paths: `.lean()` queries return the
 * raw stored document with NO schema defaults applied, so a campaign created
 * before this field existed comes back with `predictiveDialing: undefined`
 * — not the default object. Exported so both the schema default and the
 * backfill-on-read use the exact same values instead of two copies drifting.
 */
export const DEFAULT_PREDICTIVE_DIALING: PredictiveDialingConfig = {
  enabled: false,
  method: 'ADAPT_HARD_LIMIT',
  ratio: 1.2,
  minRatio: 1.0,
  maxRatio: 4.0,
  maxAbandonRatePercent: 3,
  abandonTimeoutSeconds: 2,
};

@Schema({ timestamps: true })
export class Campaign {
  @Prop({ type: Types.ObjectId, ref: 'Tenant', required: true, index: true })
  tenantId: Types.ObjectId;

  @Prop({ type: Types.ObjectId, ref: 'Client', required: true, index: true })
  clientId: Types.ObjectId;

  @Prop({ required: true })
  name: string;

  /** Country pack code per CP-03, e.g. "AU". */
  @Prop({ required: true })
  countryPackCode: string;

  @Prop({ type: String, enum: ['DRAFT', 'ACTIVE', 'PAUSED', 'COMPLETED'], default: 'DRAFT' })
  status: 'DRAFT' | 'ACTIVE' | 'PAUSED' | 'COMPLETED';

  /** Published flow version driving the AI leg. */
  @Prop({ type: Types.ObjectId, ref: 'FlowVersion' })
  activeFlowVersionId?: Types.ObjectId;

  /** A/B split per FLOW-06: version id → percentage (must total 100 with active). */
  @Prop({ type: [Object], default: [] })
  abSplits: Array<{ flowVersionId: string; percent: number }>;

  /** Daily dial budget and pacing per ADM-03. */
  @Prop({ default: 1000 })
  dailyDialBudget: number;

  /**
   * Hard cap on concurrent AI calls for this campaign per TEL-08. 3 (was 10)
   * since 29 Oct: one 2-vCPU worker VM carries about 5-8 conversations, and
   * the AI joins while the phone rings, so ringing dials use it too.
   */
  @Prop({ default: 3 })
  maxConcurrentCalls: number;

  /**
   * Seconds between this campaign's dials, a random wait in [min, max]: the
   * next dial, and the dial after a line frees up (23 Nov). max 0 = no spacing.
   */
  @Prop({ type: Object, default: { min: 3, max: 5 } })
  dialGapSeconds: { min: number; max: number };

  /** Availability-aware pacing per XFER-03: max concurrent dials per free agent. */
  @Prop({ default: 3 })
  dialsPerAvailableAgent: number;

  /**
   * Ratio/adaptive dialing for a human-agent floor (ViciDial-style
   * predictive/auto-dial), separate from the AI-fronted auto-dialer above.
   * `ratio` is read AND written by PredictiveDialerService — it is the live
   * auto-adjusted dial level, not just a static setting.
   */
  @Prop({ type: Object, default: DEFAULT_PREDICTIVE_DIALING })
  predictiveDialing: PredictiveDialingConfig;

  /** Behaviour when no closer is free: AI books instead of transferring. */
  @Prop({ type: String, enum: ['BOOK', 'HOLD', 'AI_CLOSE'], default: 'BOOK' })
  noAgentFallback: 'BOOK' | 'HOLD' | 'AI_CLOSE';

  @Prop({ type: String, enum: VOICEMAIL_POLICIES, default: 'SILENT_HANGUP' })
  voicemailPolicy: VoicemailPolicy;

  /** Prompt asset played/generated for voicemail drops. */
  @Prop({ type: Types.ObjectId, ref: 'PromptAsset' })
  voicemailDropAssetId?: Types.ObjectId;

  /** IVR navigation per TEL-06. */
  @Prop({ type: Object, default: { enabled: false, digits: '1', maxMenuDepth: 3 } })
  ivrPolicy: { enabled: boolean; digits: string; maxMenuDepth: number };

  /** CLI pool per TEL-07: refs into CliNumber collection. */
  @Prop({ type: [Types.ObjectId], ref: 'CliNumber', default: [] })
  cliPool: Types.ObjectId[];

  @Prop({ type: Object, default: { geoMatch: true, rotation: 'ROUND_ROBIN' } })
  cliRules: { geoMatch: boolean; rotation: 'ROUND_ROBIN' | 'RANDOM' | 'HEALTH_WEIGHTED' };

  /** Outcome-driven retry matrix per LEAD-04. */
  @Prop({ type: [Object], default: [] })
  retryMatrix: RetryRule[];

  /** Cross-campaign frequency cap per LEAD-05: max 1 contact per N days. */
  @Prop({ default: 14 })
  frequencyCapDays: number;

  /** Scoring configuration per AI-05. */
  @Prop({ type: Object, required: true })
  scoring: ScoringConfig;

  /** Objection rebuttal library per AI-04: objection label → rebuttal guidance. */
  @Prop({ type: [Object], default: [] })
  rebuttals: Array<{ objection: string; rebuttal: string }>;

  /** AI self-identification toggle per AI-07 (legal default ON per pack). */
  @Prop({ default: true })
  aiSelfIdentification: boolean;

  @Prop({ type: String, enum: TRANSCRIPTION_MODES, default: 'SUMMARY' })
  transcriptionMode: TranscriptionMode;

  /** TTS whisper in the agent's ear before bridge per XFER-05. */
  @Prop({ default: false })
  whisperEnabled: boolean;

  @Prop({ type: String, enum: ROUTING_STRATEGIES, default: 'LONGEST_IDLE' })
  routingStrategy: RoutingStrategy;

  @Prop({ default: 13 })
  transferAcceptWindowSeconds: number;

  /**
   * The longest a customer waits for any agent, all offers together (23 Nov:
   * 40 s). After it, a person-callback is booked instead of more holding.
   */
  @Prop({ default: 40 })
  transferMaxWaitSeconds: number;

  /**
   * Campaign-level weekly calling hours (ISO weekday 1-7, "HH:mm"), read in
   * `scheduleTimezone`. Enforced by the dialer since 24 Nov, inside the pack's
   * legal hours. Empty = any time the campaign is on.
   */
  @Prop({ type: [Object], default: [] })
  schedule: Array<{ weekday: number; start: string; end: string }>;

  /** Timezone the weekly hours, start and end are set in (the call centre's: IST). */
  @Prop({ default: 'Asia/Kolkata' })
  scheduleTimezone: string;

  /** An ACTIVE campaign does not dial before this (24 Nov). */
  @Prop({ type: Date, default: null })
  startsAt?: Date | null;

  /** At this moment the dialer stops and pauses the campaign (24 Nov). */
  @Prop({ type: Date, default: null })
  endsAt?: Date | null;

  /**
   * When no agent is AVAILABLE (24 Nov): PAUSE holds dialing until one is (the
   * old behaviour); CALL_AND_BOOK keeps the AI calling, transfers go to an
   * agent when one is free, and otherwise a person's callback is booked.
   */
  @Prop({ type: String, enum: ['PAUSE', 'CALL_AND_BOOK'], default: 'PAUSE' })
  whenNoAgent: 'PAUSE' | 'CALL_AND_BOOK';

  /** STT keyword boosting per PAL-07. */
  @Prop({ type: [String], default: [] })
  sttKeywords: string[];

  /**
   * Retailers this client cannot serve (a regional monopoly, e.g. Synergy in
   * WA). A customer naming one is closed with `outOfAreaLine`, never
   * transferred. Matched by the worker on every customer turn.
   */
  @Prop({ type: [String], default: [] })
  outOfAreaRetailers: string[];

  @Prop({ default: '' })
  outOfAreaLine: string;

  /** Said once to a phone's call-screening assistant ("record your name and reason for calling"). Empty = no reply. */
  @Prop({ default: '' })
  screeningLine: string;

  /** Summary template per PAL-11. */
  @Prop({
    default:
      'Lead {{name}} in {{location}}. Score {{score}}. Facts: {{facts}}. Objection: {{objection}}. Opener: {{opener}}',
  })
  summaryTemplate: string;
}

export type CampaignDocument = HydratedDocument<Campaign>;
export const CampaignSchema = SchemaFactory.createForClass(Campaign);
CampaignSchema.index({ tenantId: 1, status: 1 });
